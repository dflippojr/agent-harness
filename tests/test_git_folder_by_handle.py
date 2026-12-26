"""What the host's git writes into a workspace's git folder lands inside it, also when the index, the objects folder or
a folder in it becomes a link while the call runs; and what the agent's git does to the index meanwhile stays."""

from __future__ import annotations

import errno
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git

from harness import clone, projects
from harness.config import Project
from harness.fileops import dir_size

pytestmark = needs_host_git
IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):   # the same commit ids in every run, but for a date given
        monkeypatch.setenv(key, os.environ.get(key, "@1700000000 +0000"))


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


def prepared(root: Path) -> SimpleNamespace:
    """A workspace one commit behind its source, with a new file and a staged one, and a folder outside it."""
    root.mkdir()
    source, ws, outside = root / "source", root / "ws", root / "outside"
    source.mkdir()
    sh(source, "init", "-q", "-b", "main")
    (source / "f").write_text("1\n", encoding="utf-8")
    sh(source, "add", "-A")
    sh(source, "commit", "-q", "-m", "one")
    project = Project(name="p", repo=str(source))
    projects.prepare(project, ws, "s1")
    (source / "f").write_text("2\n", encoding="utf-8")
    sh(source, "commit", "-q", "-a", "-m", "two")
    for name in ("new", "staged"):
        (ws / name).write_text(f"{name}\n", encoding="utf-8")
    sh(ws, "add", "staged")
    for name in ("objects/info", "objects/pack", "objects/ab"):
        (outside / name).mkdir(parents=True)
    (outside / "index").write_bytes((source / ".git" / "index").read_bytes())
    return SimpleNamespace(root=root, project=project, source=source, ws=ws, outside=outside,
                           head=sh(ws, "rev-parse", "HEAD"))


CALLS = {
    "snapshot": lambda case: projects.snapshot(case.ws, "work"),
    "refresh": lambda case: projects.refresh_origin(case.project, case.ws),
    "member refresh": lambda case: clone.isolated_refresh_origin(case.ws, case.source, case.root),
    "reset": lambda case: projects.git(case.ws, "reset", "-q", "HEAD"),
    "add": lambda case: projects.git(case.ws, "add", "-A"),
    "hash-object": lambda case: projects.git(case.ws, "hash-object", "-w", "--stdin", input_="an object\n"),
    "read": lambda case: projects.git(case.ws, "status", "--porcelain", read_only=True),
}


def swap(case, place: str) -> None:
    """Put a link to the same place outside at `place` in the git folder, or at each folder for new objects."""
    git = case.ws / ".git"
    if place != "objects/*":
        os.rename(git / place, case.root / "held")
        (git / place).symlink_to(case.outside / place)
        return
    for number in range(256):
        folder = git / "objects" / f"{number:02x}"
        if folder.exists():
            os.rename(folder, case.root / f"held-{number}")
        folder.symlink_to(case.outside / "objects" / "ab")


def outside_now(case) -> dict[str, bytes | None]:
    return {path.relative_to(case.outside).as_posix(): path.read_bytes() if path.is_file() else None
            for path in case.outside.rglob("*")}


class Steps:
    """Counts the steps that start git, or create or rename something in the workspace by a folder handle; calls `act`
    before number `at`. The path up to such a step is opened before it, so what it lands in is settled then."""

    def __init__(self, monkeypatch, ws: Path, at: int, act):
        self.count, self.at, self.act, self.ws = 0, at, act, str(ws)
        for name in ("open", "mkdir", "replace", "rename"):
            monkeypatch.setattr(os, name, self.counted(getattr(os, name), self.changes_the_workspace))
        monkeypatch.setattr(projects, "_run", self.counted(projects._run))
        monkeypatch.setattr(clone, "_run_clone", self.counted(clone._run_clone))

    def changes_the_workspace(self, args, kwargs) -> bool:
        folder = kwargs.get("dst_dir_fd", kwargs.get("dir_fd"))
        if folder is None or isinstance(args[1] if len(args) > 1 else 0, int) and "dir_fd" in kwargs \
                and len(args) > 1 and not args[1] & os.O_CREAT:
            return False
        return os.readlink(f"/proc/self/fd/{folder}").startswith(self.ws)

    def counted(self, real, counts=lambda args, kwargs: True):
        def step(*args, **kwargs):
            if counts(args, kwargs):
                self.count += 1
                if self.count == self.at:
                    self.act()
            return real(*args, **kwargs)
        return step


@pytest.mark.parametrize("place", ["index", "objects", "objects/pack", "objects/*"])
@pytest.mark.parametrize("call", CALLS)
def test_a_link_put_into_the_git_folder_at_any_step_changes_nothing_outside(tmp_path, call, place):
    whole = prepared(tmp_path / "whole")
    with pytest.MonkeyPatch.context() as patch:
        counted = Steps(patch, whole.ws, 0, None)
        CALLS[call](whole)
    for at in range(1, counted.count + 1):
        case = prepared(tmp_path / str(at))
        before = outside_now(case)
        with pytest.MonkeyPatch.context() as patch:
            Steps(patch, case.ws, at, lambda case=case: swap(case, place))
            try:
                CALLS[call](case)
            except projects.GitError:
                pass
        assert outside_now(case) == before, f"step {at} of {counted.count}"


# ---------------------------------------------------------------- the agent's git works in the same repository

def before_command(monkeypatch, command: str, act, times: int = 1) -> list:
    """Call `act` before each of the first `times` git calls of the host with `command` in them."""
    real, done = projects._run, []

    def run(args, **kwargs):
        if command in args and len(done) < times:
            done.append(args)
            act()
        return real(args, **kwargs)
    monkeypatch.setattr(projects, "_run", run)
    return done


@pytest.mark.parametrize("command", ["update-index", "write-tree", "commit-tree", "update-ref"])
def test_a_save_starts_again_when_the_agents_git_writes_the_index(tmp_path, monkeypatch, command):
    case = prepared(tmp_path / "case")

    def agent() -> None:
        (case.ws / "of the agent").write_text("1\n", encoding="utf-8")
        sh(case.ws, "add", "of the agent")
    done = before_command(monkeypatch, command, agent)
    assert projects.snapshot(case.ws, "work") is True and done
    assert sh(case.ws, "ls-tree", "--name-only", "HEAD").splitlines() == ["f", "new", "of the agent", "staged"]
    assert sh(case.ws, "rev-list", "--count", f"{case.head}..HEAD") == "1"
    assert sh(case.ws, "status", "--porcelain") == ""


def test_an_index_that_changes_every_time_ends_the_save_and_stays(tmp_path, monkeypatch):
    case, number = prepared(tmp_path / "case"), iter(range(9))

    def agent() -> None:
        (case.ws / f"n{next(number)}").write_text("1\n", encoding="utf-8")
        sh(case.ws, "add", "-A")
    done = before_command(monkeypatch, "write-tree", agent, times=9)
    with pytest.raises(projects.GitError, match="index changed"):
        projects.snapshot(case.ws, "work")
    assert len(done) == 3 and sh(case.ws, "rev-parse", "HEAD") == case.head
    assert sh(case.ws, "diff", "--cached", "--name-only").splitlines() == ["n0", "n1", "n2", "new", "staged"]


def test_a_locked_index_ends_the_save_and_changes_nothing(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
    lock, index = case.ws / ".git" / "index.lock", (case.ws / ".git" / "index").read_bytes()
    lock.write_text("the agent's\n", encoding="utf-8")
    with pytest.raises(projects.GitError, match="index is locked"):
        projects.snapshot(case.ws, "work")
    assert lock.read_text(encoding="utf-8") == "the agent's\n"
    assert (case.ws / ".git" / "index").read_bytes() == index and sh(case.ws, "rev-parse", "HEAD") == case.head


def test_a_file_that_changes_after_it_was_stored_still_shows(tmp_path, monkeypatch):
    """The index keeps the time git wrote it: a file of the same size that changed since then is looked at again."""
    case = prepared(tmp_path / "case")
    before_command(monkeypatch, "commit-tree", lambda: (case.ws / "new").write_text("NEW\n", encoding="utf-8"))
    assert projects.snapshot(case.ws, "work") is True
    assert sh(case.ws, "show", "HEAD:new") == "new"
    assert sh(case.ws, "status", "--porcelain") == "M new"


# ---------------------------------------------------------------- what a call leaves behind

@pytest.mark.parametrize("other_disk", [False, True])
def test_the_objects_of_a_call_are_in_the_workspace_and_nowhere_else(tmp_path, monkeypatch, other_disk):
    case, real = prepared(tmp_path / "case"), os.replace
    if other_disk:
        def replace(old, new, src_dir_fd=None, dst_dir_fd=None):
            if "harness-files-" in os.readlink(f"/proc/self/fd/{src_dir_fd}"):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(old, new, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        monkeypatch.setattr(os, "replace", replace)
    assert projects.snapshot(case.ws, "work") is True
    assert projects.refresh_origin(case.project, case.ws) == ""
    assert sh(case.ws, "show", "HEAD:new") == "new" and sh(case.ws, "show", "origin/main:f") == "2"
    assert sh(case.ws, "fsck", "--strict", "--connectivity-only") == ""
    assert not (case.ws / ".git" / "objects" / "info" / "alternates").exists()
    assert {path.name for path in case.root.iterdir()} == {"source", "ws", "outside"}


def test_a_fetch_over_quota_leaves_no_object_in_the_workspace(tmp_path):
    case = prepared(tmp_path / "case")
    (case.source / "large").write_bytes(os.urandom(2 << 20))
    sh(case.source, "add", "-A")
    sh(case.source, "commit", "-q", "-m", "large")
    before = sorted((case.ws / ".git" / "objects").rglob("*"))
    error = clone.isolated_refresh_origin(case.ws, case.source, case.root, max_bytes=dir_size(case.ws) + (1 << 20))
    assert "quota" in error and sorted((case.ws / ".git" / "objects").rglob("*")) == before


def test_no_setting_is_read_through_a_link_in_place_of_the_config(tmp_path):
    case = prepared(tmp_path / "case")
    (case.outside / "config").write_text("[user]\n\tname = somebody else\n", encoding="utf-8")
    (case.ws / ".git" / "config").unlink()
    (case.ws / ".git" / "config").symlink_to(case.outside / "config")
    with pytest.raises(projects.GitError, match="config"):
        projects.git(case.ws, "rev-parse", "HEAD")


@needs_host_git
@pytest.mark.parametrize("name", ["x\n", "#x", '"x', 'x"', "x\\ny", "\tx ", "x:y", "\u00e4", "\udcff"])
def test_a_nested_repository_reads_its_own_objects_whatever_its_path_holds(tmp_path, name):
    """Git reads the path of the workspace's objects from a file with one path a line."""
    root = tmp_path / "root"
    ws, outside = root / "ws", root / "outside"
    for repo, text in ((ws, "ws\n"), (outside, "kept outside the workspace\n"), (ws / f"{name}{outside}", "mine\n")):
        repo.mkdir(parents=True)
        sh(repo, "init", "-q", "-b", "main")
        (repo / "s").write_text(text, encoding="utf-8")
        sh(repo, "add", "-A")
        sh(repo, "commit", "-q", "-m", "one")
    inner = ws / f"{name}{outside}"
    assert projects.git(inner, "show", "HEAD:s", within=ws, read_only=True).out == "mine\n"
    (inner / ".git" / "refs" / "heads" / "main").write_text(sh(outside, "rev-parse", "HEAD") + "\n", encoding="utf-8")
    shown = projects.git(inner, "show", "HEAD:s", within=ws, check=False, read_only=True)
    assert shown.code != 0 and "kept outside" not in shown.text


def ends(call):
    """What `call` returns, or an error when it hasn't ended after 10 seconds."""
    done = []
    thread = threading.Thread(target=lambda: done.append(call()), daemon=True)
    thread.start()
    thread.join(10)
    assert done, "the call failed, or waits for a lock that its own thread holds"
    return done[0]


def symbolic(ws: Path, *names: str, last: str) -> None:
    """Make each of the branches `names` a symbolic ref to the next, and the last one to branch `last`."""
    for name, target in zip(names, [*names[1:], last], strict=True):
        path = ws / ".git" / "refs" / "heads" / name
        path.write_text(f"ref: refs/heads/{target}\n", encoding="utf-8")


@needs_host_git
@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
@pytest.mark.parametrize("names", [("a",), ("a", "b", "c")], ids=["one", "as many as git takes"])
def test_a_worktree_on_a_branch_that_is_another_name_is_stored(tmp_path, names, packed):
    """Its git folder is the one that the save holds the lock of."""
    case = prepared(tmp_path / "root")
    sh(case.ws, "branch", "there")
    sh(case.ws, "worktree", "add", "-q", "-b", "a", str(case.ws / "tree"))
    if packed:
        sh(case.ws, "pack-refs", "--all")
    symbolic(case.ws, *names, last="there")
    assert sh(case.ws / "tree", "rev-parse", "HEAD") == case.head
    assert ends(lambda: projects.snapshot(case.ws, "work")) is True
    assert sh(case.ws, "ls-tree", "HEAD", "tree") == f"160000 commit {case.head}\ttree"


@needs_host_git
@pytest.mark.parametrize("target", ["itself", "a loop", "too many", "missing", "no name"])
def test_a_worktree_on_a_branch_that_leads_nowhere_ends_the_save_with_an_error(tmp_path, target):
    case = prepared(tmp_path / "root")
    sh(case.ws, "worktree", "add", "-q", "-b", "a", str(case.ws / "tree"))
    if target == "too many":
        sh(case.ws, "branch", "there")
    many = tuple("abcd")
    names, last = {"itself": (("a",), "a"), "a loop": (("a", "b"), "a"), "too many": (many, "there"),
                   "missing": (("a",), "not-there"), "no name": (("a",), "../../../outside")}[target]
    symbolic(case.ws, *names, last=last)
    assert "fatal" in subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=case.ws / "tree", text=True,
                                     stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, timeout=60).stderr

    def save():
        try:
            return projects.snapshot(case.ws, "work")
        except projects.GitError as e:
            return e
    said = ends(save)
    if target == "missing":     # as for a branch without a commit
        assert isinstance(said, projects.GitError)
    assert "tree" not in sh(case.ws, "ls-tree", "--name-only", "refs/heads/" + sh(case.ws, "branch", "--show-current"))
    assert ends(lambda: projects.git(case.ws, "rev-parse", "HEAD", check=False, read_only=True)) is not None


@needs_host_git
@pytest.mark.parametrize("kind", ["worktree", "bisect", "rewritten"])
def test_a_worktree_on_a_ref_of_its_own_is_stored(tmp_path, kind):
    """Each linked worktree has its own refs of these kinds; the main one has others of the same names."""
    case = prepared(tmp_path / "root")
    tree, ref = case.ws / "tree", f"refs/{kind}/x"
    sh(case.ws, "worktree", "add", "-q", "-b", "a", str(tree))
    sh(tree, "commit", "-q", "--allow-empty", "-m", "of the worktree")
    sh(case.ws, "update-ref", ref, "HEAD")
    sh(tree, "update-ref", ref, "HEAD")
    sh(tree, "symbolic-ref", "refs/heads/al", ref)
    sh(tree, "symbolic-ref", "HEAD", "refs/heads/al")
    commit = sh(tree, "rev-parse", "HEAD")
    assert commit != sh(case.ws, "rev-parse", ref)
    projects.snapshot(case.ws, "work")
    assert sh(case.ws, "rev-parse", "HEAD:tree") == commit


def with_other_refs(repo: Path) -> bool:
    """A repository with a commit that keeps its refs in the `reftable` format; an older git gets the HEAD of one.
    Returns whether git can read it."""
    made = subprocess.run(["git", "init", "-q", "--ref-format=reftable", str(repo)], capture_output=True, timeout=60)
    if made.returncode != 0:
        sh(repo.parent, "init", "-q", str(repo))
    (repo / "i").write_text("1\n", encoding="utf-8")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "inside")
    if made.returncode != 0:
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/.invalid\n", encoding="utf-8")
    return made.returncode == 0


@needs_host_git
@pytest.mark.parametrize("known", [False, True], ids=["new", "in the last commit"])
def test_a_repository_whose_refs_cannot_be_read_costs_no_other_file(tmp_path, known):
    case = prepared(tmp_path / "root")
    inner, before = case.ws / "inner", ""
    if known:
        sh(case.ws, "init", "-q", str(inner))
        sh(inner, "commit", "-q", "--allow-empty", "-m", "before")
        projects.snapshot(case.ws, "with a repository")
        before = sh(case.ws, "rev-parse", "HEAD:inner")
        (inner / ".git").rename(tmp_path / "older")
    readable = with_other_refs(inner)
    (case.ws / "more").write_text("more\n", encoding="utf-8")
    if known and not readable:      # git doesn't list it as changed then
        assert projects.snapshot(case.ws, "work") is True
    else:
        with pytest.raises(projects.NotSaved, match="'inner'") as caught:
            projects.snapshot(case.ws, "work")
        assert caught.value.committed is True
    assert sh(case.ws, "show", "HEAD:more") == "more"
    entry = sh(case.ws, "ls-tree", "HEAD", "inner")
    assert entry == (f"160000 commit {before}\tinner" if known else "")
    assert projects.save_work(case.ws, "again")["auto_commit"] is False


# ---------------------------------------------------------------- how the index and the packs are moved in

@needs_host_git
def test_the_index_keeps_the_time_at_which_git_wrote_it(tmp_path, monkeypatch):
    """Git looks again at a file that is as new as the index. With a later time on it, git would take a file that
    changed since for the one it stored."""
    case, real = prepared(tmp_path / "root"), projects._index_back
    then = 1_600_000_000_123_456_789

    def back(copy, index_dir):
        os.utime(copy.at / "index", ns=(then, then))
        real(copy, index_dir)
    monkeypatch.setattr(projects, "_index_back", back)
    projects.git(case.ws, "add", "-A")
    assert (case.ws / ".git" / "index").stat().st_mtime_ns == then


@needs_host_git
def test_a_pack_is_there_before_its_index(tmp_path, monkeypatch):
    """The agent's git finds a pack by its `.idx`, and may look at any moment."""
    case, real, moved = prepared(tmp_path / "root"), projects._move_file, []
    for _ in range(2):
        sh(case.source, "commit", "-q", "--allow-empty", "-m", "more")
    monkeypatch.setattr(projects, "_isolate_env", lambda env=projects._isolate_env: {
        **env(), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "fetch.unpackLimit", "GIT_CONFIG_VALUE_0": "1"})
    packs = case.ws / ".git" / "objects" / "pack"

    def move(*args):
        real(*args)
        moved.append(args[-1])
        for index in packs.glob("*.idx"):
            assert index.with_suffix(".pack").exists()
    monkeypatch.setattr(projects, "_move_file", move)
    assert projects.refresh_origin(case.project, case.ws) == ""
    assert [name for name in moved if name.endswith(".pack")] and moved[-1].endswith(".idx")
