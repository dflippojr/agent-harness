"""What one host call takes of a workspace's refs, logs, packed-refs, index and settings, and what all calls take
together: a number of names, of bytes on the disk and of bytes in memory. All of it is given back."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import gc
import os
import shutil
import subprocess
import sys
import weakref
from pathlib import Path

import pytest
from host_git import needs_host_git
from test_checkpoints import two_edits
from test_phase3 import finished, project_cfg
from test_workspace_objects import SID, prepared, repository, sh  # noqa: F401

from harness import changes, checkpoints, projects
from harness.manager import HarnessError, Manager

pytestmark = needs_host_git
KB = 1024
BLOCK = 4 * KB
HOLE = 64 << 20


@pytest.fixture(autouse=True)
def given_back(tmp_path, monkeypatch):
    """Each test's copies are in a folder of its own, and nothing is left there or counted afterwards."""
    monkeypatch.setattr(projects, "TEMP_ROOT", tmp_path / "copies")
    yield
    monkeypatch.undo()
    assert not list((tmp_path / "copies").glob("*")) and not list(tmp_path.glob("*/harness-*"))
    for shares in ("_STATE_NAMES_HELD", "_STATE_BYTES_HELD", "_STATE_TEXT_HELD", "_BYTES"):
        assert getattr(projects, shares).in_all() == 0, shares


def low(monkeypatch, **limits: int) -> None:
    for name, limit in limits.items():
        monkeypatch.setattr(projects, f"_STATE_{name.upper()}", limit)


def head(ws: Path) -> str:
    return projects.git(ws, "rev-parse", "HEAD", read_only=True).out.strip()


def refused(ws: Path, words: str, status: int = 409) -> None:
    """With `check=False` too: no caller takes it for git's own answer."""
    for check in (True, False):
        with pytest.raises(projects.ObjectsLimit, match=words) as error:
            projects.git(ws, "rev-parse", "HEAD", read_only=True, check=check)
        assert error.value.status == status and str(ws) not in str(error.value)


def copied(monkeypatch) -> list[int]:
    """The bytes that each file of the state had when its copy was made."""
    real, sizes = projects._StateDir.write, []

    def write(self, name, source):
        real(self, name, source)
        sizes.append(os.stat(self._at(name), dir_fd=self.fd).st_size)
    monkeypatch.setattr(projects._StateDir, "write", write)
    return sizes


# ---------------------------------------------------------------- one call

def one_file_with_many_names(git: Path) -> None:
    (git / "logs" / "many").mkdir()
    first = git / "logs" / "many" / "0"
    first.write_bytes(b"x" * 50 * KB)
    for number in range(1, 20):
        os.link(first, first.with_name(str(number)))


def a_long_log(git: Path) -> None:
    (git / "logs" / "HEAD").write_bytes(b"x" * 900 * KB)


def a_log_with_a_hole(git: Path) -> None:
    with (git / "logs" / "HEAD").open("ab") as file:
        file.truncate(HOLE)


@pytest.mark.parametrize("make", [one_file_with_many_names, a_long_log, a_log_with_a_hole])
def test_the_bytes_of_a_call_have_a_limit(tmp_path, monkeypatch, make):
    case = prepared(tmp_path / "case")
    low(monkeypatch, bytes=600 * KB)
    head(case.ws)
    sizes = copied(monkeypatch)
    make(case.ws / ".git")
    refused(case.ws, "more than 0 MB of refs, logs and index.*git reflog expire --expire=now HEAD")
    assert sum(sizes) < 2 * 600 * KB        # two calls


def many_logs(git: Path) -> None:
    (git / "logs" / "many").mkdir()
    for number in range(200):
        (git / "logs" / "many" / str(number)).touch()


def many_refs(git: Path) -> None:
    commit = sh(git.parent, "rev-parse", "HEAD")
    for number in range(200):
        (git / "refs" / "heads" / f"b{number}").write_text(f"{commit}\n")


def many_folders(git: Path) -> None:
    for number in range(200):
        (git / "refs" / "heads" / f"b{number}").mkdir()


@pytest.mark.parametrize("make", [many_logs, many_refs, many_folders])
def test_the_names_of_a_call_have_a_limit(tmp_path, monkeypatch, make):
    case = prepared(tmp_path / "case")
    low(monkeypatch, names=100)
    head(case.ws)
    make(case.ws / ".git")
    refused(case.ws, "more than 100 branches, tags and logs.*git pack-refs --all")


@pytest.mark.parametrize("name", ["refs/heads/other", "refs/heads/index", "HEAD", "ORIG_HEAD"])
@pytest.mark.parametrize("hole", [False, True])
def test_a_ref_is_small(tmp_path, name, hole):
    case = prepared(tmp_path / "case")
    with (case.ws / ".git" / name).open("wb") as file:
        file.truncate(HOLE) if hole else file.write(b"a" * 9 * KB)
    helps = "put it right with `git symbolic-ref`" if name == "HEAD" else "git writes no such file, so put it right or delete"
    refused(case.ws, f"'?{name.rpartition('/')[2]}'? is larger than 8 KB; {helps}")


@pytest.mark.parametrize("name, words", [
    ("packed-refs", "more than 0 MB of memory.*delete branches"), ("FETCH_HEAD", "FETCH_HEAD is larger than 300 KB; delete it"),
    ("index", "index is larger than 300 KB; it has more files"), ("shallow", "shallow is larger than 8 MB; run `git fetch --unshallow`"),
    ("config", "config is larger than 1 MB; delete branches")])
@pytest.mark.parametrize("hole", [False, True])
def test_the_other_files_have_a_limit(tmp_path, monkeypatch, name, words, hole):
    case = prepared(tmp_path / "case")
    low(monkeypatch, text=300 * KB, index=300 * KB)
    head(case.ws)
    sizes = copied(monkeypatch)
    with (case.ws / ".git" / name).open("ab") as file:
        file.truncate(HOLE) if hole else file.write(b"#" * (9 << 20))
    refused(case.ws, words)
    assert sum(sizes) < 300 * KB


def test_the_text_of_all_refs_has_a_limit_together(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    low(monkeypatch, text=60 * KB)
    head(case.ws)
    for number in range(10):
        (case.ws / ".git" / "refs" / "heads" / f"b{number}").write_bytes(b"a" * 7 * KB)
    refused(case.ws, "more than 0 MB of memory")


def test_packed_refs_of_short_lines(tmp_path):
    """A line that git writes has a commit id, so the file's size says how many there can be."""
    case = prepared(tmp_path / "case")
    (case.ws / ".git" / "packed-refs").write_bytes(b"a refs/b\n" * 50_000)
    with pytest.raises(projects.GitError, match="packed-refs has lines that git doesn't write"):
        head(case.ws)


def upstreams(git: Path, count: int) -> None:
    with (git / "config").open("a") as file:
        file.writelines(f'[branch "team/branch-{n:05d}"]\n\tremote = origin\n\tmerge = refs/heads/team/branch-{n:05d}\n'
                        for n in range(count))


def test_the_settings_for_branches_have_a_limit(tmp_path):
    case = prepared(tmp_path / "case")
    count = 7000 if sys.platform == "linux" else 3000
    upstreams(case.ws / ".git", count)
    last = f"branch.team/branch-{count - 1:05d}.remote"
    assert projects.git(case.ws, "config", last, read_only=True).out.strip() == "origin"
    upstreams(case.ws / ".git", 11_000 - count)
    refused(case.ws, "settings for remotes and branches are too large.*git branch -D")


def test_a_workspace_with_very_many_branches_says_so_in_the_clean_up(tmp_path):
    case = prepared(tmp_path / "case")
    (case.ws / "new").unlink()
    upstreams(case.ws / ".git", 11_000)
    assert 900 * KB < (case.ws / ".git" / "config").stat().st_size < 1024 * KB
    assert "git branch -D" in projects.reason_to_keep(case.project, case.ws, SID, case.branch, case.base)


@pytest.mark.parametrize(("name", "helps"), [
    ("packed-refs", "delete branches and tags that it doesn't need$"), ("HEAD", "git symbolic-ref"),
    ("FETCH_HEAD", "delete it"), ("config", "git branch -D"), ("index", "more files")])
def test_a_file_that_is_too_large_to_read_says_what_helps(tmp_path, monkeypatch, name, helps):
    """Without a copy, too. What the workspace needs isn't to be deleted."""
    case = prepared(tmp_path / "case")
    with (case.ws / ".git" / name).open("ab") as file:
        file.truncate(2048 * KB)
    low(monkeypatch, text=300 * KB, index=300 * KB)
    with pytest.raises(projects.StateLimit, match=helps) as error:
        projects.read_state_file(case.ws / ".git", name)
    assert ("delete it" in str(error.value)) == (name == "FETCH_HEAD")


def test_a_branch_of_many_parts(tmp_path):
    case = prepared(tmp_path / "case")
    sh(case.ws, "branch", "/".join("d" * 60))
    assert head(case.ws)
    sh(case.ws, "branch", "/".join("e" * 70))
    refused(case.ws, "nested more than 64 deep; delete them or give them shorter names")


def test_one_setting_has_a_limit(tmp_path):
    case = prepared(tmp_path / "case")
    sh(case.ws, "config", "--file", ".git/config", "remote.other.fetch", f"+refs/heads/{'x' * 120_000}:refs/x")
    refused(case.ws, "settings for remotes and branches are too large")


@pytest.mark.parametrize("where", ["refs/heads", "logs/refs", "packed-refs"])
def test_folders_of_refs_have_a_depth(tmp_path, where):
    case = prepared(tmp_path / "case")
    git, commit = case.ws / ".git", head(case.ws)
    if where == "packed-refs":
        with (git / where).open("a") as file:
            file.write(f"{commit} refs/heads/{'d/' * 100}x\n")
    else:
        (git / where / "/".join("d" * 100)).mkdir(parents=True)
    refused(case.ws, "nested more than 64 deep")


def test_a_log_that_grows_is_copied_as_far_as_it_was(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    log = case.ws / ".git" / "logs" / "HEAD"
    before, real, reads = log.stat().st_size, os.read, []

    def read(fd, count):
        if os.path.realpath(f"/proc/self/fd/{fd}") == str(log) and len(reads) < 50:
            reads.append(count)
            with log.open("ab") as file:
                file.write(b"more\n" * 100)
        return real(fd, count)
    sizes = copied(monkeypatch)
    monkeypatch.setattr(os, "read", read)
    head(case.ws)
    assert before in sizes and len(reads) < 5


# ---------------------------------------------------------------- several calls and repositories

@pytest.mark.parametrize(("limits", "helps"), [
    ({"names_in_all": 2400}, "branches, tags and logs to read at once; run `git pack-refs --all` in each of them"),
    ({"bytes_in_all": 2400 * BLOCK}, "refs, logs and index to read at once; shorten"),
    ({"text_in_all": 150 * KB}, "refs to read at once; delete branches and tags")])
def test_repositories_that_are_read_together_have_the_room_of_one_session(tmp_path, monkeypatch, limits, helps):
    """Each has the limit of one call, and all of them no more than one session gets of the room for all calls."""
    inner = [repository(tmp_path / "ws" / f"r{number}", {"f": "1\n"}) for number in range(4)]
    for repo in inner:
        many_logs(repo / ".git")
        (repo / ".git" / "FETCH_HEAD").write_bytes(b"x" * 15 * KB)
    low(monkeypatch, names=300, bytes=300 * BLOCK, text=20 * KB)
    with projects.shared_reads():
        for repo in inner:
            head(repo)
    low(monkeypatch, **limits)
    with pytest.raises(projects.StateLimit, match=f"^the repositories in the workspace have together too many {helps}") as e, \
            projects.shared_reads():
        for repo in inner:
            head(repo)
    assert e.value.status == 409 and e.value.shown == str(e.value)


def with_submodules(tmp_path: Path, monkeypatch) -> tuple[Path, list[Path]]:
    """A workspace with three submodules of 200 branches, each below the limit, and the submodules' git folders."""
    source = repository(tmp_path / "source", {"f": "1\n"})
    ws = repository(tmp_path / "ws", {"f": "1\n"})
    for name in ("one", "lib/two", "three"):
        sh(ws, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), name)
    sh(ws, "commit", "-q", "-m", "submodules")
    inner = [ws / ".git" / "modules" / name for name in ("one", "lib/two", "three")]
    for git in inner:
        many_refs_in(git, 200, sh(source, "rev-parse", "HEAD"))
    (ws / "lib" / "two" / "f").write_text("2\n")
    low(monkeypatch, names=300)
    return ws, inner


def many_refs_in(git: Path, count: int, commit: str) -> None:
    for number in range(count):
        (git / "refs" / "heads" / f"b{number}").write_text(f"{commit}\n")


def test_changes_in_many_submodules_are_shown(tmp_path, monkeypatch):
    ws, _ = with_submodules(tmp_path, monkeypatch)
    (entry,) = changes.repo_diffs(ws, strict=True)
    assert "lib/two/f" in [file["path"] for file in entry["files"]] and "submodules_unavailable" not in entry


def test_an_error_names_the_repository_that_is_over_a_limit(tmp_path, monkeypatch):
    ws, (_, two, _) = with_submodules(tmp_path, monkeypatch)
    many_refs_in(two, 400, sh(ws, "-C", "one", "rev-parse", "HEAD"))
    (entry,) = changes.repo_diffs(ws)
    assert entry["unread"] == ["lib/two"]
    with pytest.raises(projects.StateLimit) as e:
        changes.repo_diffs(ws, strict=True)
    assert e.value.shown == ("the repository 'lib/two' in the workspace has more than 300 branches, tags and logs; run "
                             "`git pack-refs --all` in it, and delete branches that it doesn't need")
    sh(ws / "lib" / "two", "pack-refs", "--all")
    assert "unread" not in changes.repo_diffs(ws, strict=True)[0]


def in_all() -> list[int]:
    return [shares.in_all() for shares in (projects._STATE_NAMES_HELD, projects._STATE_BYTES_HELD, projects._STATE_TEXT_HELD)]


def test_repositories_that_are_refused_take_no_room_from_the_next_one(tmp_path, monkeypatch):
    ws, (one, two, _) = with_submodules(tmp_path, monkeypatch)
    for git in (one, two):
        with (git / "logs" / "HEAD").open("ab") as file:
            file.truncate(400 * BLOCK)
    low(monkeypatch, bytes=400 * BLOCK, names_in_all=1300)      # a session gets 325 names, and each of them has over 200
    with projects.shared_reads():
        for name in ("one", "lib/two"):
            with pytest.raises(projects.StateLimit, match=f"^the repository '{name}' in the workspace has more than .* MB of refs"):
                projects.git(ws / name, "rev-parse", "HEAD", read_only=True, within=ws)
            assert in_all() == [0, 0, 0]
        assert projects.git(ws / "three", "rev-parse", "HEAD", read_only=True, within=ws).out.strip()
        assert min(in_all()) > 0
    assert in_all() == [0, 0, 0]


@pytest.mark.parametrize("way", ["a limit", "an error of the system", "a cancel", "a copy made again", "after the copy"])
def test_a_repository_that_fails_gives_back_what_it_took_once(tmp_path, monkeypatch, way):
    """When its copies are deleted, and nothing of what the others in the block have."""
    ws, (_, two, _) = with_submodules(tmp_path, monkeypatch)
    copies, held, kind = tmp_path / "copies", [], projects.GitError
    real_copy, real_give = projects._copy_state_once, projects._Taken.give_state_back

    def give(self, before):
        real_give(self, before)
        held.append((in_all(), len(list(copies.glob("harness-git-*")))))

    def copy(src, dst):
        real_copy(src, dst)
        if way == "an error of the system":
            raise PermissionError(13, "Permission denied")
        if way == "a cancel":
            raise KeyboardInterrupt
        if way == "a copy made again":
            (two / "HEAD").write_text(f"ref: refs/heads/none{len(held)}\n")
    with projects.shared_reads():
        assert projects.git(ws / "one", "rev-parse", "HEAD", read_only=True, within=ws).out.strip()
        before = in_all()
        with monkeypatch.context() as patch:
            patch.setattr(projects._Taken, "give_state_back", give)
            patch.setattr(projects, "_copy_state_once", copy)
            if way == "a limit":
                low(patch, names=150)
            elif way == "a cancel":
                kind = KeyboardInterrupt
            elif way == "after the copy":
                patch.setattr(projects, "_workspace_objects", lambda *_args: 1 / 0)
                kind = ZeroDivisionError
            with pytest.raises(kind):
                projects.git(ws / "lib/two", "rev-parse", "HEAD", read_only=True, within=ws)
        assert in_all() == before and min(before) > 0
        assert held[-1] == (before, 1)      # the folder of the first one is the only one left
        assert len(held) == (projects._COPY_TRIES if way == "a copy made again" else 1)
    assert in_all() == [0, 0, 0]


def copies_made(monkeypatch) -> list[str]:
    """The git folder of each copy of git state."""
    real, made = projects._copy_state_once, []

    def copy(src, dst):
        made.append(src.path.as_posix())
        real(src, dst)
    monkeypatch.setattr(projects, "_copy_state_once", copy)
    return made


def linked_objects(git: Path) -> None:
    (git / "objects" / "ab").mkdir(exist_ok=True)
    (git / "objects" / "ab" / ("c" * 38)).symlink_to(git / "HEAD")


def a_large_index(git: Path) -> None:
    with (git / "index").open("ab") as file:
        file.truncate(HOLE)


def with_places(tmp_path: Path, folders: int, places: int, spoil) -> tuple[Path, list[str]]:
    """A workspace with submodules at so many places, whose `.git` files name so many git folders of 200 branches."""
    source = repository(tmp_path / "source", {"f": "1\n"})
    ws = repository(tmp_path / "ws", {"f": "1\n"})
    commit = sh(source, "rev-parse", "HEAD")
    for number in range(folders):
        git = ws / ".git" / "modules" / f"m{number}"
        shutil.copytree(source / ".git", git)
        many_refs_in(git, 200, commit)
        spoil(git)
    names = [f"s{number:02}" for number in range(places)]
    for number, name in enumerate(names):
        (ws / name).mkdir()
        (ws / name / ".git").write_text(f"gitdir: ../.git/modules/m{number % folders}\n")
        sh(ws, "update-index", "--add", "--cacheinfo", f"160000,{commit},{name}")
    sh(ws, "commit", "-q", "-m", "submodules")
    (ws / "f").write_text("2\n")
    return ws, names


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("spoil", [a_large_index, linked_objects])
@pytest.mark.parametrize("folders", [1, 12])
def test_submodules_that_are_refused_have_a_limit_together(tmp_path, monkeypatch, folders, spoil, strict):
    ws, names = with_places(tmp_path, folders, 12, spoil)
    low(monkeypatch, names=250, index=HOLE - 1)
    made = copies_made(monkeypatch)
    if strict and spoil is a_large_index:       # the first of them ends it
        with pytest.raises(projects.StateLimit, match="^the repository 's00' in the workspace: its git file index is"):
            changes.repo_diffs(ws, strict=True)
    else:
        (entry,) = changes.repo_diffs(ws, strict=strict)
        assert entry["unread"] == names and "+2" in entry["diff"]      # each is named, and the rest is shown
        assert strict <= (entry.get("submodules_unavailable") == names)
    assert len(made) <= 1 + 3       # the workspace's own, and more than two limits


def test_repositories_that_are_refused_have_a_limit_together(tmp_path, monkeypatch):
    """In the folders of one workspace; an ordinary one is read after two of them."""
    ws = tmp_path / "ws"
    for number in range(12):
        repo = repository(ws / f"r{number:02}", {"f": "1\n"})
        (repo / "f").write_text("2\n")
        if number != 2:
            many_refs_in(repo / ".git", 200, sh(repo, "rev-parse", "HEAD"))
            linked_objects(repo / ".git")
    low(monkeypatch, names=250)
    made = copies_made(monkeypatch)
    entries = changes.repo_diffs(ws)
    assert [entry["path"] for entry in entries if entry.get("unread") != ["."]] == ["r02"] and len(entries) == 12
    assert "+2" in entries[2]["diff"]
    assert len(made) == len(set(made)) == 1 + 3     # none of them twice
    with pytest.raises(projects.Refusal, match="symlinked or special git state"):
        changes.repo_diffs(ws, strict=True)


def test_a_refusal_stays_for_the_block_unless_there_was_no_room(tmp_path, monkeypatch):
    ws, _ = with_submodules(tmp_path, monkeypatch)
    many_refs_in(ws / ".git" / "modules" / "one", 400, sh(ws, "rev-parse", "HEAD"))
    made = copies_made(monkeypatch)
    with projects.shared_reads():
        texts = []
        for _ in range(2):
            with pytest.raises(projects.StateLimit, match="more than 300 branches") as e:
                projects.git(ws / "one", "rev-parse", "HEAD", read_only=True, within=ws)
            texts.append((str(e.value), e.value.shown, e.value.status))
        assert len(made) == 1 and texts[0] == texts[1]
        with monkeypatch.context() as patch:
            low(patch, names_in_all=100)
            with pytest.raises(projects.StateLimit, match="try again") as e:
                projects.git(ws / "three", "rev-parse", "HEAD", read_only=True, within=ws)
            assert e.value.status == 503
        assert projects.git(ws / "three", "rev-parse", "HEAD", read_only=True, within=ws).out.strip()


@pytest.mark.parametrize("spoil", [a_large_index, linked_objects])
def test_what_was_read_of_a_refused_repository_leaves_the_memory(tmp_path, monkeypatch, spoil):
    """When its count is given back, not when the garbage collector runs."""
    ws, (one, _, _) = with_submodules(tmp_path, monkeypatch)
    spoil(one)
    low(monkeypatch, index=HOLE - 1)
    real, read = projects._RefState.read, []

    def reading(*args):
        state = real(*args)
        read.append(weakref.ref(state))
        return state
    monkeypatch.setattr(projects._RefState, "read", reading)
    gc.collect()
    gc.disable()
    try:
        with projects.shared_reads():
            for _ in range(2):
                try:
                    projects.git(ws / "one", "rev-parse", "HEAD", read_only=True, within=ws)
                except projects.GitError as e:
                    refused_for = str(e)
                assert refused_for and [state() for state in read] == [None]
    finally:
        gc.enable()


@pytest.mark.parametrize("kind", ["NAMES", "BYTES", "TEXT"])
def test_an_interrupt_while_room_is_given_back_gives_none_twice(tmp_path, monkeypatch, kind):
    """What a refused repository had. The end of the block gives the rest."""
    ws, _ = with_submodules(tmp_path, monkeypatch)
    shares = getattr(projects, f"_STATE_{kind}_HELD")
    real, stopped = shares.give, []

    def give(whose, count):
        real(whose, count)
        if not stopped:
            stopped.append(count)
            raise KeyboardInterrupt
    monkeypatch.setattr(shares, "give", give)
    linked_objects(ws / ".git" / "modules" / "one")
    with pytest.raises(KeyboardInterrupt), projects.shared_reads():
        projects.git(ws / "one", "rev-parse", "HEAD", read_only=True, within=ws)
    assert stopped[0] > 0 and in_all() == [0, 0, 0]


def test_a_repository_that_is_read_inside_an_open_one_keeps_its_count(tmp_path, monkeypatch):
    """As for a linked worktree (`_reads_of_a_worktree`), whose private folder ends before the block does."""
    ws, _ = with_submodules(tmp_path, monkeypatch)
    with projects.shared_reads():
        shared = projects._SHARED_READS.get()
        with projects.isolated_git_dir(ws, projects._isolate_env(), read_only=True):
            outer = in_all()
            projects.git(ws / "one", "rev-parse", "HEAD", read_only=True, within=ws)
            both = in_all()
            assert all(more > less > 0 for more, less in zip(both, outer, strict=True))
        assert in_all() == both and len(shared.dirs) == 1
    assert in_all() == [0, 0, 0]


@pytest.mark.parametrize(("limits", "says", "status"), [
    ({"names_in_all": 1700}, "the repositories in the workspace have together too many", 409),
    ({"names_anyway": 0}, "could not read the workspace's refs and logs now: too little", 503)])
def test_an_error_that_is_not_about_one_repository_stays_as_it_is(tmp_path, monkeypatch, limits, says, status):
    ws, _ = with_submodules(tmp_path, monkeypatch)
    low(monkeypatch, **limits)
    if status == 503:
        nearly_full(monkeypatch, "names")
    with pytest.raises(projects.StateLimit) as e, projects.shared_reads():
        for name in ("one", "lib/two", "three"):
            projects.git(ws / name, "rev-parse", "HEAD", read_only=True, within=ws)
    assert e.value.shown.startswith(says) and e.value.status == status and e.value.__cause__ is not e.value


@pytest.mark.parametrize(("error", "says"), [
    (projects._too_large("index", 256 << 20), "the repository 'a/b' in the workspace: its git file index is larger than 256 MB; "),
    (projects._too_deep(), "the repository 'a/b' in the workspace has branches, tags or logs in folders"),
    (projects.StateLimit("the repositories in the workspace have"), "the repositories in the workspace have")])
def test_how_an_error_names_a_repository(error, says):
    assert error.at("a/b").shown.startswith(says)
    long = error.at("x\n" * 500 + "https://user:secret@example.com/")
    assert "\n" not in long.shown and len(long.shown) < 500 and "secret" not in long.shown


@pytest.mark.parametrize("limits", [{"names_in_all": 1100}, {"bytes_in_all": 1100 * BLOCK}, {"text_in_all": 80 * KB}])
def test_calls_at_the_same_time_have_a_limit_together(tmp_path, monkeypatch, limits):
    one, two = prepared(tmp_path / "one"), prepared(tmp_path / "two")
    for case in (one, two):
        many_logs(case.ws / ".git")
        (case.ws / ".git" / "FETCH_HEAD").write_bytes(b"x" * 15 * KB)
    low(monkeypatch, **limits)
    with projects.shared_reads():
        head(one.ws)
        contextvars.Context().run(refused_now, two.ws)
    head(two.ws)


def refused_now(ws: Path) -> None:
    refused(ws, "could not read the workspace's refs and logs now: other calls.*try again", 503)


def nearly_full(monkeypatch, what: str) -> None:
    real = os.fstatvfs

    def full(fd):
        disk = list(real(fd))
        disk[4 if what == "bytes" else 7] = 3       # the blocks, or the files, that are free
        return os.statvfs_result(disk)
    monkeypatch.setattr(os, "fstatvfs", full)


@pytest.mark.parametrize("what", ["names", "bytes"])
def test_the_disk_of_the_copies_keeps_room(tmp_path, monkeypatch, what):
    case = prepared(tmp_path / "case")
    many_logs(case.ws / ".git")
    nearly_full(monkeypatch, what)
    low(monkeypatch, names_anyway=100, bytes_anyway=100 * BLOCK)
    refused(case.ws, "too little of the disk is free; try again", 503)


@pytest.mark.parametrize("what", ["names", "bytes"])
def test_an_ordinary_workspace_can_be_checked_on_a_disk_that_is_nearly_full(tmp_path, monkeypatch, what):
    """So that the clean-up can make room."""
    case = prepared(tmp_path / "case")
    (case.ws / "new").unlink()
    many_refs(case.ws / ".git")
    nearly_full(monkeypatch, what)
    head(case.ws)
    assert projects.reason_to_keep(case.project, case.ws, SID, case.branch, case.base) == ""


@pytest.mark.parametrize("way", ["an error of git", "an error", "a cancel", "a link", "a limit", "HEAD changes",
                                 "git takes too long", "the time to read is over"])
def test_everything_is_given_back(tmp_path, monkeypatch, way):
    """The fixture looks after each case."""
    case = prepared(tmp_path / "case")
    git = case.ws / ".git"
    if way == "an error of git":
        assert projects.git(case.ws, "rev-parse", "nothing", check=False, read_only=True).code != 0
    elif way in ("an error", "a cancel"):
        kind = ValueError if way == "an error" else KeyboardInterrupt
        with pytest.raises(kind), projects.isolated_git_dir(case.ws, projects._isolate_env()):
            assert projects._STATE_NAMES_HELD.in_all() > 0
            raise kind
    elif way == "a link":
        (git / "refs" / "heads" / "z").symlink_to(git / "HEAD")
        with pytest.raises(projects.GitError, match="symlinked"):
            head(case.ws)
    elif way == "git takes too long":
        with pytest.raises(subprocess.TimeoutExpired):
            projects.git(case.ws, "rev-parse", "HEAD", read_only=True, timeout=1e-6)
    elif way == "the time to read is over":
        real_count = projects._Taken.count_state

        def count(self, kind, *args):
            real_count(self, kind, *args)
            if kind == "text":
                projects._READ_UNTIL.set(0.0)
                projects.time_to_read(1)
        monkeypatch.setattr(projects._Taken, "count_state", count)
        with pytest.raises(projects.FilesLimit, match="took too long"), projects.reading_time():
            head(case.ws)
    elif way == "a limit":
        low(monkeypatch, names=5)
        refused(case.ws, "more than 5")
    else:
        real, turns = projects._copy_state_once, []

        def copy(src, dst):
            real(src, dst)
            turns.append(projects._STATE_NAMES_HELD.in_all())
            (git / "HEAD").write_text(f"ref: refs/heads/{case.branch if len(turns) % 2 == 0 else 'main'}\n")
        monkeypatch.setattr(projects, "_copy_state_once", copy)
        head(case.ws)
        assert len(turns) > 1 and len(set(turns)) == 1      # another try takes the place of the one before


# ---------------------------------------------------------------- without a copy

def test_reads_into_memory_have_a_limit(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    git = case.ws / ".git"
    low(monkeypatch, index=300 * KB, text=300 * KB)
    for name in ("HEAD", "index", "packed-refs", "config", "refs/heads/other"):
        kept = (git / name).read_bytes() if (git / name).exists() else None
        with (git / name).open("ab") as file:
            file.truncate(HOLE)
        with pytest.raises(projects.ObjectsLimit, match="larger than"):
            projects.read_state_file(git, name)
        (git / name).unlink()
        if kept is not None:
            (git / name).write_bytes(kept)
    assert checkpoints.git_state(case.ws, case.branch)["index"] == (git / "index").read_bytes()


def test_a_long_log_is_added_to_without_reading_it(tmp_path, monkeypatch):
    """One that another name leads to is replaced by a longer copy."""
    case = prepared(tmp_path / "case")
    log = case.ws / ".git" / "logs" / "HEAD"
    with log.open("ab") as file:
        file.write(b"x" * 500 * KB + b"\n")
    os.link(log, tmp_path / "other name")
    before, mode = log.read_bytes(), log.stat().st_mode

    def refuse(*_args, **_options):
        raise AssertionError("read as a whole")
    monkeypatch.setattr(projects._StateDir, "read_bytes", refuse)
    with projects._StateDir.open(log.parent) as logs:
        logs.append("HEAD", b"one line\n")
    monkeypatch.undo()
    assert log.read_bytes() == before + b"one line\n" and log.stat().st_mode == mode
    assert (tmp_path / "other name").read_bytes() == before


# ---------------------------------------------------------------- what real repositories need

def test_large_repositories_are_below_the_limits():
    assert projects._STATE_NAMES >= 2 * 20_000                  # that many branches in files of their own, with logs
    assert projects._STATE_BYTES >= 40_000 * BLOCK + (200 << 20)        # and logs of a million lines
    assert projects._STATE_TEXT >= 300_000 * 100                # that many packed refs
    assert projects._STATE_INDEX >= 2_000_000 * 112             # that many files
    for name in ("NAMES", "BYTES", "TEXT"):         # what one session can get
        assert getattr(projects, f"_STATE_{name}_IN_ALL") >= 4 * getattr(projects, f"_STATE_{name}")


def test_the_advice_helps(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    commit = sh(case.ws, "rev-parse", "HEAD")
    sh(case.ws, "config", "core.logAllRefUpdates", "false")
    for number in range(150):
        sh(case.ws, "update-ref", f"refs/heads/b{number}", commit)
    low(monkeypatch, names=100)
    refused(case.ws, "git pack-refs --all")
    sh(case.ws, "pack-refs", "--all")
    assert head(case.ws) == commit
    log = case.ws / ".git" / "logs" / "HEAD"
    log.write_bytes(log.read_bytes().splitlines(keepends=True)[-1] * 5000)
    low(monkeypatch, bytes=500 * KB)
    refused(case.ws, "git reflog expire --expire=now HEAD")
    (case.ws / "f").write_text("put aside")
    sh(case.ws, "stash")
    sh(case.ws, "reflog", "expire", "--expire=now", "HEAD")
    assert head(case.ws) == commit and sh(case.ws, "stash", "list")


def test_a_workspace_over_a_limit_says_so_until_the_agent_makes_room(tmp_path, monkeypatch):
    """In the view, the scan, a merge and the clean-up. The next run starts all the same, so the agent can do it."""
    source = repository(tmp_path / "source", {"f": "1\n"})

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        many_refs(ws / ".git")
        low(monkeypatch, names=150)
        for read in (lambda: m.changes(sid), lambda: m.review(sid, "merge")):
            with pytest.raises((HarnessError, projects.GitError), match="git pack-refs"):
                await read()
        assert "git pack-refs" in m.maintenance.unsaved_work(m.db.sessions.get_session(sid))
        m.db.sessions.patch_run(sid, origin_refreshed=False)
        await m.runner._prepare_repo(m.db.sessions.get_session(sid))
        said = [event["data"]["message"] for event in m.db.sessions.events(sid) if event["type"] == "error"]
        assert [text for text in said if "could not refresh origin" in text and "git pack-refs" in text], said
        sh(ws, "pack-refs", "--all")
        assert (await m.changes(sid))["repos"]
        await m.stop()
    asyncio.run(body())


def test_an_index_that_no_call_would_read_is_not_written(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    before = (case.ws / ".git" / "index").read_bytes()
    for number in range(100):
        (case.ws / f"file{number}").write_text("x")
    low(monkeypatch, index=5 * KB)
    with pytest.raises(projects.StateLimit, match="index is larger than 5 KB"):
        projects.git(case.ws, "add", "-A")
    assert (case.ws / ".git" / "index").read_bytes() == before


def test_the_refs_and_the_number_of_worktrees_have_a_limit(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    (case.ws / "new").unlink()
    for number in range(3):
        sh(case.ws, "worktree", "add", "-q", "--detach", str(tmp_path / f"t{number}"))
    monkeypatch.setattr(projects, "WORK_REPOSITORIES", 2)
    keep = functools.partial(projects.reason_to_keep, case.project, case.ws, SID, case.branch, case.base)
    assert "git worktree remove" in (reason := keep()) and "`git worktree prune` for those whose folder is gone" in reason
    monkeypatch.undo()
    monkeypatch.setattr(projects, "TEMP_ROOT", tmp_path / "copies")
    own = case.ws / ".git" / "worktrees" / "t0" / "refs" / "worktree"
    own.mkdir(parents=True)
    for number in range(10):
        (own / str(number)).write_bytes(b"a" * 7 * KB)
    low(monkeypatch, text=60 * KB)
    assert "refs and reflogs of its worktrees" in keep()


def test_many_branches_and_long_logs(tmp_path):
    """Reading, a commit and a new branch, with the limits as they are."""
    case = prepared(tmp_path / "case")
    commit, log = sh(case.ws, "rev-parse", "HEAD"), case.ws / ".git" / "logs" / "HEAD"
    for team in range(10):
        (case.ws / ".git" / "refs" / "heads" / f"team{team}").mkdir()
        for number in range(200):
            (case.ws / ".git" / "refs" / "heads" / f"team{team}" / f"b{number}").write_text(f"{commit}\n")
    log.write_bytes(log.read_bytes().splitlines(keepends=True)[-1] * 20_000)
    size = log.stat().st_size
    projects.snapshot(case.ws, "work")
    projects.git(case.ws, "update-ref", "refs/heads/one-more", "HEAD")
    assert len(sh(case.ws, "branch", "--list").splitlines()) >= 2002 and log.stat().st_size > size
    assert sh(case.ws, "rev-parse", "one-more") == sh(case.ws, "rev-parse", "HEAD") != commit
