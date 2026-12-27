"""A linked worktree inside a workspace is checked like the repository itself before the clean-up removes the workspace:
its files, the submodules in it, and every commit that its own git folder names, whichever commit it is at."""

from __future__ import annotations

import asyncio
import errno
import tracemalloc
from pathlib import Path

import pytest
from host_git import needs_host_git
from test_checkpoints import two_edits
from test_phase3 import finished, make_repo, project_cfg
from test_unpushed_commits import (BRANCH, COMMITS, FILES, NOWHERE, SID, TRACKING, Runner, Server, add_ignored_worktree, add_nested,
                                   as_the_sandbox_writes_it, commit, make_source, make_workspace, sh)

from harness import projects
from harness.config import Project
from harness.manager import Manager

pytestmark = needs_host_git
ANOTHER = "refs/remotes/origin/another"
AT = ["the workspace's commit", "another commit"]
HIDDEN = "a linked worktree inside it has files that git was told not to look at"
INSIDE = "a repository inside it has"
WORKTREE = f"a linked worktree inside it has {FILES}"
ALONE = f"it has {COMMITS}"
OTHER_GIT = "git could not save or check it: a linked worktree inside it has another .git than its own"
UNFINISHED = "it has a rebase or another git command that is not finished"


@pytest.fixture(params=[Server, Runner], ids=["server", "runner"])
def host(request, tmp_path, monkeypatch):
    return request.param(tmp_path, monkeypatch)


def linked(ws: Path, at: str, submodule: bool = False) -> tuple[str, Path]:
    """The base commit, and a worktree without work in a folder that git ignores."""
    ids = make_workspace(ws)
    if submodule:
        source = ws.parent.parent / "sub-source"
        make_workspace(source)
        sh(ws, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), "sub")
        commit(ws, "a submodule")
    tree = add_ignored_worktree(ws)
    if at == "another commit":
        sh(tree, "checkout", "-q", "--detach", "HEAD~1")
    if submodule:
        sh(tree, "-c", "protocol.file.allow=always", "submodule", "--quiet", "update", "--init")
        for key, value in (("user.name", "t"), ("user.email", "t@t")):
            sh(tree / "sub", "config", key, value)
    assert sh(tree, "status", "--porcelain") == ""
    return ids[0], tree


def own(tree: Path) -> Path:
    """The worktree's git folder."""
    return tree.parent.parent / ".git" / "worktrees" / tree.name


def a_commit(repo: Path) -> str:
    """One that no ref names."""
    return sh(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "alone")


# ---------------------------------------------------------------- without work

@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("submodule", [False, True])
@pytest.mark.parametrize("at", AT)
def test_a_worktree_without_work_does_not_keep_the_workspace(host, at, submodule, sandbox):
    base, tree = linked(host.ws, at, submodule)
    if sandbox:
        as_the_sandbox_writes_it(host.ws, tree)
    assert host.clean_up(base, "pushed") == ""
    assert not host.ws.exists()


@pytest.mark.parametrize("at", AT)
def test_a_worktree_on_its_own_branch_without_work_does_not_keep_the_workspace(host, at):
    base, tree = linked(host.ws, at)
    sh(tree, "checkout", "-q", "-b", "side")
    assert host.clean_up(base, "pushed") == ""


@pytest.mark.parametrize("at", AT)
def test_a_sparse_worktree_without_work_does_not_keep_the_workspace(host, at):
    base, tree = linked(host.ws, at)
    sparse(tree)
    assert host.clean_up(base, "pushed") == ""


@pytest.mark.parametrize("at", AT)
def test_names_of_commits_that_are_elsewhere_do_not_keep_the_workspace(host, at):
    """Those on the remote, and one that the repository doesn't have."""
    base, tree = linked(host.ws, at)
    for folder in (own(tree), host.ws / ".git"):
        for name in ("MERGE_HEAD", "ORIG_HEAD", "CHERRY_PICK_HEAD"):
            (folder / name).write_text(f"{sh(tree, 'rev-parse', 'HEAD~1')}\n")
        (folder / "REVERT_HEAD").write_text(f"{NOWHERE}\n")
        (folder / "FETCH_HEAD").write_text(f"{NOWHERE}\t\tbranch 'x' of elsewhere\n")
        (folder / "MERGE_MSG").write_text(f"This is about {NOWHERE}\n")
    sh(tree, "update-ref", "refs/worktree/known", "HEAD")
    assert host.clean_up(base, "pushed") == ""


def test_a_local_project_with_a_worktree_is_removed_once_its_work_is_saved(host, tmp_path):
    """The save makes a commit in the workspace, and the worktree stays at the one before."""
    source = make_source(tmp_path / "src")
    base, _tree = linked(host.ws, AT[0])
    (host.ws / "late.txt").write_text("x")
    assert host.clean_up(base, "", repo=str(source)) == ""
    assert sh(source, "show", f"{BRANCH}:late.txt") == "x" and not host.ws.exists()


# ---------------------------------------------------------------- work, in each place that can hold some

def changed(tree: Path) -> None:
    (tree / "a.txt").write_text("changed")


def staged(tree: Path) -> None:
    changed(tree)
    sh(tree, "add", "a.txt")


def new(tree: Path) -> None:
    (tree / "new.txt").write_text("x")


def what_the_workspace_has_in_a_commit(tree: Path) -> None:
    sh(tree, "checkout", "-q", "--detach", "HEAD~1")
    (tree / ".gitignore").write_text("trees/\n")
    sh(tree, "add", ".gitignore")


def assumed_unchanged(tree: Path) -> None:
    changed(tree)
    sh(tree, "update-index", "--assume-unchanged", "a.txt")


def skipped(tree: Path) -> None:
    changed(tree)
    sh(tree, "update-index", "--skip-worktree", "a.txt")


def sparse(tree: Path) -> None:
    (tree / "deep").mkdir()
    (tree / "deep" / "file").write_text("1\n")
    commit(tree, "a folder")
    sh(tree, "update-ref", ANOTHER, "HEAD")
    sh(tree, "sparse-checkout", "set", "--cone")
    assert not (tree / "deep").exists()


def outside_a_sparse_checkout(tree: Path) -> None:
    sparse(tree)
    (tree / "deep").mkdir()
    (tree / "deep" / "file").write_text("written back\n")


def folder_gone_after_staging(tree: Path) -> None:
    staged(tree)
    tree.rename(tree.parent.parent.parent.parent / "taken")


def own_ref(tree: Path) -> None:
    sh(tree, "update-ref", "refs/worktree/mine", a_commit(tree))


def bisect_ref(tree: Path) -> None:
    sh(tree, "update-ref", "refs/bisect/bad", a_commit(tree))


def detached(tree: Path) -> None:
    commit(tree, "on no branch")


def made_and_left(tree: Path) -> None:
    """A commit on no branch, which only the worktree's reflog names afterwards."""
    commit(tree, "on no branch")
    sh(tree, "checkout", "-q", "--detach", "HEAD~1")
    (own(tree) / "ORIG_HEAD").unlink(missing_ok=True)


def named_in(name: str):
    def write(tree: Path) -> None:
        (own(tree) / name).write_text(f"{sh(tree, 'rev-parse', 'HEAD')}\n{a_commit(tree)}\n")
    write.__name__ = name
    return write


def put_aside_by_a_rebase(tree: Path) -> None:
    changed(tree)
    aside = sh(tree, "stash", "create")
    sh(tree, "checkout", "-q", "--", "a.txt")
    (own(tree) / "rebase-merge").mkdir()
    (own(tree) / "rebase-merge" / "autostash").write_text(f"{aside}\n")


def paused_rebase(tree: Path) -> None:
    sh(tree, "-c", "sequence.editor=sed -i 1s/pick/edit/", "rebase", "-q", "-i", "HEAD~1")
    assert sh(tree, "status", "--porcelain") == "" and (own(tree) / "rebase-merge").is_dir()


def bisect(tree: Path) -> None:
    sh(tree, "bisect", "start", "HEAD", "HEAD~1")
    assert sh(tree, "status", "--porcelain") == "" and (own(tree) / "BISECT_START").is_file()


def folder_of(name: str):
    def make(tree: Path) -> None:
        (own(tree) / name).mkdir()
        (own(tree) / name / "0001").write_text("a patch, a list or a note")
    make.__name__ = name
    return make


@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize(("work", "reason"), [
    *((work, WORKTREE) for work in (changed, staged, new, what_the_workspace_has_in_a_commit,
                                    folder_gone_after_staging)),
    *((work, HIDDEN) for work in (assumed_unchanged, skipped, outside_a_sparse_checkout)),
    *((work, ALONE) for work in (own_ref, bisect_ref, detached, made_and_left, put_aside_by_a_rebase, *map(named_in, (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "ORIG_HEAD", "REBASE_HEAD", "BISECT_HEAD",
        "MERGE_AUTOSTASH", "ANY_OTHER")))),
    *((work, UNFINISHED) for work in (paused_rebase, bisect, *map(folder_of, (
        "rebase-apply", "sequencer", "NOTES_MERGE_WORKTREE")))),
])
def test_work_in_a_worktree_keeps_the_workspace(host, at, work, reason):
    base, tree = linked(host.ws, at)
    work(tree)
    assert host.clean_up(base, "pushed") == reason
    assert (host.ws / ".git").exists()


def commit_aside(sub: Path) -> None:
    sh(sub, "checkout", "-q", "-b", "aside")
    commit(sub, "in the submodule")
    sh(sub, "checkout", "-q", "--detach", "HEAD~1")


def without_its_git(sub: Path) -> None:
    (sub / ".git").rename(sub.parent.parent.parent.parent.parent / "taken")


def taken_out(sub: Path) -> None:
    for path in sub.iterdir():
        path.unlink()


def before_a_reset(sub: Path) -> None:
    commit(sub, "in the submodule")
    sh(sub, "reset", "-q", "--keep", "HEAD~1")


def recorded_in_a_commit(sub: Path) -> None:
    """The worktree is at a commit that is on the remote, and names one of the submodule that isn't."""
    commit(sub, "in the submodule")
    commit(sub.parent, "the submodule moves")
    sh(sub.parent, "update-ref", ANOTHER, "HEAD")


@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize(("work", "reason"), [
    (changed, f"{INSIDE} {FILES}"), (new, f"{INSIDE} {FILES}"), (commit_aside, f"{INSIDE} {COMMITS}"),
    (recorded_in_a_commit, f"{INSIDE} {COMMITS}"), (before_a_reset, f"{INSIDE} {COMMITS}"),
    (assumed_unchanged, "a repository inside it has files that git was told not to look at"),
    (without_its_git, "a repository inside it has lost its .git, but not its files"),
    (taken_out, "it has the repository of a submodule that is no longer checked out"),
])
def test_work_in_a_submodule_of_a_worktree_keeps_the_workspace(host, at, work, reason):
    base, tree = linked(host.ws, at, submodule=True)
    work(tree / "sub")
    assert host.clean_up(base, "pushed") == reason
    assert (host.ws / ".git").exists()


@pytest.mark.parametrize(("name", "content"), [
    ("MERGE_HEAD", "nothing that git writes\n"), ("HEAD", "nothing that git writes\n"), ("refs/worktree/x", "no id\n"),
    ("logs/HEAD", "no id\n"), ("index.lock", ""), ("unknown", "x"), ("UNKNOWN", "x"), ("gitdir", ""),
    ("gitdir", "/workspace/.git\n"), ("gitdir", "/workspace/trees/x\n")])
def test_a_git_folder_that_cannot_be_understood_keeps_the_workspace(host, name, content):
    base, tree = linked(host.ws, AT[0])
    (own(tree) / name).parent.mkdir(parents=True, exist_ok=True)
    (own(tree) / name).write_text(content)
    assert host.clean_up(base, "pushed").startswith("git could not save or check it: ")


@pytest.mark.parametrize("name", ["x:y", "x."])
def test_a_worktree_in_a_folder_with_an_unusual_name_keeps_the_workspace(host, name):
    base, tree = linked(host.ws, AT[0])
    sh(host.ws, "worktree", "move", str(tree), str(tree.parent / name))
    assert host.clean_up(base, "pushed").startswith("git could not save or check it: ")


@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize(("state", "reason"), [("staged", WORKTREE), ("committed", ALONE), ("on the remote", "")])
def test_a_worktree_elsewhere_is_asked_for_its_commits_and_what_is_staged(host, tmp_path, at, state, reason):
    base, tree = linked(host.ws, at)
    elsewhere = tmp_path / "elsewhere"
    sh(host.ws, "worktree", "move", str(tree), str(elsewhere))
    staged(elsewhere)
    if state != "staged":
        sh(elsewhere, "commit", "-q", "-m", "elsewhere")
    if state == "on the remote":
        sh(elsewhere, "update-ref", ANOTHER, "HEAD")
    assert host.clean_up(base, "pushed") == reason


@pytest.mark.parametrize(("work", "reason"), [
    ("MERGE_HEAD", ALONE), ("CHERRY_PICK_HEAD", ALONE), ("sequencer", UNFINISHED), ("rebase-apply", UNFINISHED)])
def test_the_repository_itself_is_asked_the_same(host, work, reason):
    base, _tree = linked(host.ws, AT[0])
    if reason == ALONE:
        (host.ws / ".git" / work).write_text(f"{a_commit(host.ws)}\n")
    else:
        (host.ws / ".git" / work).mkdir()
    assert host.clean_up(base, "pushed") == reason


def test_a_bisect_in_the_repository_keeps_the_commit_that_it_began_at(host):
    """Git moves HEAD away from a commit on no branch, and names it in BISECT_START."""
    base = make_workspace(host.ws)[0]
    sh(host.ws, "update-ref", ANOTHER, "HEAD")
    sh(host.ws, "checkout", "-q", "--detach")
    commit(host.ws, "on no branch")
    sh(host.ws, "bisect", "start", "HEAD~1", "HEAD~3")
    assert sh(host.ws, "status", "--porcelain") == ""
    assert host.clean_up(base, "pushed") == UNFINISHED


def test_a_finished_rebase_does_not_keep_the_workspace(host):
    """Git leaves REBASE_HEAD behind."""
    base = make_workspace(host.ws)[0]
    sh(host.ws, "update-ref", TRACKING, "HEAD")
    sh(host.ws, "checkout", "-q", "-b", "side", "HEAD~1")
    (host.ws / "a.txt").write_text("another")
    sh(host.ws, "commit", "-q", "-a", "-m", "another")
    sh(host.ws, "-c", "sequence.editor=sed -i 1s/pick/edit/", "rebase", "-q", "-i", "HEAD~1")
    sh(host.ws, "commit", "-q", "--amend", "-m", "another message")
    sh(host.ws, "rebase", "--continue")
    sh(host.ws, "update-ref", ANOTHER, "HEAD")
    assert sh(host.ws, "rev-list", "--count", f"{ANOTHER}..REBASE_HEAD") == "1"
    assert host.clean_up(base, "pushed") == ""


@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize(("work", "reason"), [
    (None, ""), (changed, WORKTREE), (skipped, HIDDEN), (own_ref, f"{INSIDE} {COMMITS}"),
    (bisect, f"{INSIDE} a rebase or another git command that is not finished")])
def test_a_worktree_of_a_repository_inside_the_workspace(host, at, work, reason):
    base = make_workspace(host.ws)[0]
    nested = add_nested(host.ws, "nested", pushed=True)
    tree = add_ignored_worktree(nested)
    if at == "another commit":
        sh(tree, "checkout", "-q", "--detach", "HEAD~1")
    commit(host.ws, "the repository inside moves")
    sh(host.ws, "update-ref", ANOTHER, "HEAD")
    if work:
        work(tree)
    assert host.clean_up(base, "pushed") == reason


# ---------------------------------------------------------------- a repository in the place of a worktree or a folder

def in_its_place(folder: Path, work) -> None:
    """A repository of its own in `folder`, with the files that were there. Its work isn't in the files."""
    if (folder / ".git").exists():
        (folder / ".git").rename(folder.parent.parent.parent.parent / "taken")
    sh(folder, "init", "-q", "-b", "main")
    sh(folder, "add", "-A")
    sh(folder, "commit", "-q", "-m", "what is there")
    work(folder)
    assert sh(folder, "status", "--porcelain") == ""


def committed_aside(repo: Path) -> None:
    sh(repo, "checkout", "-q", "-b", "aside")
    commit(repo, "aside")
    sh(repo, "checkout", "-q", "main")


def put_aside(repo: Path) -> None:
    changed(repo)
    sh(repo, "stash")


@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize("work", [committed_aside, put_aside])
def test_a_repository_in_the_place_of_a_worktree_keeps_the_workspace(host, at, work):
    base, tree = linked(host.ws, at)
    in_its_place(tree, work)
    assert host.clean_up(base, "pushed") == OTHER_GIT


@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize("pointer", [None, "gitdir: ../../.git\n", "gitdir: /workspace/.git/worktrees/y\n", "x", "folder"])
def test_a_worktree_with_another_git_file_keeps_the_workspace(host, at, pointer):
    base, tree = linked(host.ws, at)
    (tree / ".git").unlink()
    if pointer == "folder":
        (tree / ".git").mkdir()
    elif pointer:
        (tree / ".git").write_text(pointer)
    assert host.clean_up(base, "pushed") == OTHER_GIT


@pytest.mark.parametrize("folder", ["src", "src/deep"])
@pytest.mark.parametrize("where", ["the workspace", "a worktree"])
@pytest.mark.parametrize(("work", "reason"), [
    (committed_aside, COMMITS), (put_aside, COMMITS), (skipped, "files that git was told not to look at")])
def test_a_repository_in_a_tracked_folder_is_checked(host, folder, where, work, reason):
    base = make_workspace(host.ws)[0]
    (host.ws / folder).mkdir(parents=True)
    (host.ws / folder / "a.txt").write_text("1\n")
    commit(host.ws, "a folder")
    tree = add_ignored_worktree(host.ws)
    repo = (host.ws if where == "the workspace" else tree) / folder
    in_its_place(repo, lambda _repo: None)
    if work is skipped:     # its commits are elsewhere, too
        sh(repo, "update-ref", TRACKING, "HEAD")
        sh(repo, "update-index", "--skip-worktree", "a.txt")
    else:
        work(repo)
    assert host.clean_up(base, "pushed") == f"{INSIDE} {reason}"


# ---------------------------------------------------------------- what git's own files may be

HOLE = 64 << 20


@pytest.mark.parametrize(("where", "name"), [
    *(("a worktree", name) for name in ("logs/HEAD", "gitdir")),
    *((where, name) for where in ("a worktree", "the workspace")
      for name in ("MERGE_HEAD", "refs/worktree/x", "HEAD", "rebase-merge/autostash"))])
def test_git_files_are_read_up_to_a_size(host, monkeypatch, name, where):
    base, tree = linked(host.ws, AT[0])
    file = (own(tree) if where == "a worktree" else host.ws / ".git") / name
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("ab") as out:
        out.truncate(HOLE)
    monkeypatch.setattr(projects, "_STATE_TEXT", 1 << 20)
    tracemalloc.start()
    try:
        assert host.clean_up(base, "pushed").startswith("git could not save or check it: ")
        assert tracemalloc.get_traced_memory()[1] < 32 << 20
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("name", ["MERGE_HEAD", "FETCH_HEAD", "logs/HEAD"])
def test_a_git_file_of_short_lines(host, name):
    """Each line that git writes there has a commit id."""
    base, tree = linked(host.ws, AT[0])
    (own(tree) / name).write_bytes(b"\n" * (8 << 20))
    tracemalloc.start()
    try:
        assert "has lines that git doesn't write" in host.clean_up(base, "pushed")
        assert tracemalloc.get_traced_memory()[1] < 40 << 20
    finally:
        tracemalloc.stop()


# ---------------------------------------------------------------- where a worktree is

def closed(tree: Path) -> None:
    tree.parent.chmod(0)


def recorded_at(pointer: str):
    def write(tree: Path) -> None:
        (own(tree) / "gitdir").write_text(f"{pointer}\n")
    write.__name__ = f"recorded at {pointer[:30]}"
    return write


def moved_by_hand(tree: Path) -> None:
    tree.rename(tree.with_name("y"))


def moved_into_a_new_folder(tree: Path) -> None:
    (tree.parent / "a" / "b").mkdir(parents=True)
    tree.rename(tree.parent / "a" / "b" / "c")


@pytest.mark.parametrize("work", [changed, new])
@pytest.mark.parametrize("place", [
    closed, moved_by_hand, moved_into_a_new_folder, *map(recorded_at, (
        f"/workspace/trees/{'x' * 300}/.git", f"/workspace/{'x/' * 2500}.git", "/workspace/trees/other/.git",
        "/workspace/a.txt/x/.git", "/elsewhere/x/.git"))])
def test_work_in_a_worktree_that_is_not_seen_at_its_place_keeps_the_workspace(host, place, work):
    base, tree = linked(host.ws, AT[0])
    work(tree)
    place(tree)
    try:
        reason = host.clean_up(base, "pushed")
    finally:
        if (host.ws / "trees").exists():
            (host.ws / "trees").chmod(0o755)
    assert reason.startswith("git could not save or check it: ") or reason == WORKTREE and place is closed    # as root
    assert str(host.ws) not in reason


@pytest.mark.parametrize("sandbox", [False, True])
def test_a_worktree_that_was_moved_by_hand_can_be_repaired(host, sandbox):
    base, tree = linked(host.ws, AT[0])
    if sandbox:
        as_the_sandbox_writes_it(host.ws, tree)
    moved_by_hand(tree)
    with pytest.raises(projects.GitError, match="was moved to 'trees/y'.*git worktree repair"):
        projects._work_only_here(host.ws, [base])
    if sandbox:
        (own(tree) / "gitdir").write_text("/workspace/trees/y/.git\n")     # what it does there
    else:
        sh(host.ws, "worktree", "repair", "trees/y")
    assert host.clean_up(base, "pushed") == ""


@pytest.mark.parametrize("git_file", ["", "x", "gitdir: ../.git/worktrees/other\n", "gitdir: /workspace/.git/modules/x\n"])
def test_a_worktree_whose_folder_is_gone_does_not_keep_the_workspace(host, tmp_path, git_file):
    """Other `.git` files don't name it."""
    base, tree = linked(host.ws, AT[0])
    tree.rename(tmp_path / "taken")
    (host.ws / "trees" / "some").mkdir()
    (host.ws / "trees" / "some" / ".git").write_text(git_file)
    assert host.clean_up(base, "pushed") == ""


def test_what_cannot_be_looked_at_is_not_gone(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("x")
    assert projects._is_there(tmp_path / "file")
    assert not projects._is_there(tmp_path / "other") and not projects._is_there(tmp_path / "file" / "x")
    for path in (tmp_path / ("x" * 300), Path("a\0b")):
        with pytest.raises(projects.GitError):
            projects._is_there(path)

    def closed(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(tmp_path))
    monkeypatch.setattr(projects.os, "lstat", closed)
    with pytest.raises(projects.GitError, match="Permission denied$"):
        projects._is_there(tmp_path / "file")


def test_a_long_path_of_a_worktree(host):
    base, tree = linked(host.ws, AT[0])
    (own(tree) / "gitdir").write_text(f"/workspace/{'x/../' * 16_000}trees/x/.git\n")
    assert "larger than 8 KB" in host.clean_up(base, "pushed")


def test_the_reflogs_of_a_worktree_have_a_size_together(host, monkeypatch):
    base, tree = linked(host.ws, AT[0])
    line = (own(tree) / "logs" / "HEAD").read_bytes().splitlines(keepends=True)[-1]
    for name in ("HEAD", "one", "two"):
        (own(tree) / "logs" / name).write_bytes(line * 300)
    monkeypatch.setattr(projects, "_STATE_TEXT", len(line) * 800)
    with pytest.raises(projects.StateLimit, match="take more than.*git reflog expire"):
        projects._work_only_here(host.ws, [base])
    (own(tree) / "logs" / "two").unlink()
    assert host.clean_up(base, "pushed") == ""


def test_the_commits_that_worktrees_name_have_a_number(host, monkeypatch):
    base, tree = linked(host.ws, AT[0])
    log = own(tree) / "logs" / "HEAD"
    line, old = log.read_text().splitlines(keepends=True)[-1], log.read_text()
    monkeypatch.setattr(projects, "_NAMED", 100)
    log.write_text(old + "".join(f"{n:040x} {n + 1:040x}{line[81:]}" for n in range(1, 200)))
    with pytest.raises(projects.StateLimit, match="name more than 100 commits.*git reflog expire --expire=now HEAD"):
        projects._work_only_here(host.ws, [base])
    sh(tree, "reflog", "expire", "--expire=now", "HEAD")
    assert host.clean_up(base, "pushed") == ""


def many_refs_of(tree: Path, commits: list[str]) -> None:
    folder = own(tree) / "refs" / "worktree"
    folder.mkdir(parents=True)
    for number, commit_id in enumerate(commits):
        (folder / str(number)).write_text(f"{commit_id}\n")


def test_the_commits_that_refs_of_worktrees_name_have_a_number(host, monkeypatch):
    base, tree = linked(host.ws, AT[0])
    monkeypatch.setattr(projects, "_NAMED", 100)
    many_refs_of(tree, [f"{number:040x}" for number in range(1, 200)])
    with pytest.raises(projects.StateLimit, match="name more than 100 commits.*git worktree remove"):
        projects._work_only_here(host.ws, [base])


def test_many_refs_of_a_worktree_are_no_arguments(host, monkeypatch):
    """A system takes only so many."""
    base, tree = linked(host.ws, AT[0])
    many_refs_of(tree, [sh(tree, "rev-parse", "HEAD~1"), *[base] * 300])
    real, arguments = projects._run, []

    def run(args, **kwargs):
        arguments.append(list(args))
        return real(args, **kwargs)
    monkeypatch.setattr(projects, "_run", run)
    assert host.clean_up(base, "pushed") == ""
    assert max(map(len, arguments)) < 100


def test_a_commit_that_a_worktrees_ref_names_and_that_is_missing_is_an_error(host):
    base, tree = linked(host.ws, AT[0])
    many_refs_of(tree, [NOWHERE])
    assert host.clean_up(base, "pushed").startswith("git could not save or check it")


@pytest.mark.parametrize("name", ["refs", "logs", "refs/worktree"])
def test_a_link_in_place_of_a_worktrees_refs_or_logs_is_refused(host, name):
    base, tree = linked(host.ws, AT[0])
    sh(tree, "update-ref", "refs/worktree/mine", a_commit(tree))
    folder = own(tree) / name
    folder.rename(host.ws / ".git" / "moved")
    folder.symlink_to(host.ws / ".git" / "moved")
    assert host.clean_up(base, "pushed").startswith("git could not save or check it")


@pytest.mark.parametrize("where", ["logs", "refs", "logs of the repository", "refs of the repository"])
def test_folders_of_refs_and_logs_have_a_depth(host, where):
    base, tree = linked(host.ws, AT[0])
    at = (host.ws / ".git" if "repository" in where else own(tree)) / where.partition(" ")[0]
    (at / "/".join("d" * 100)).mkdir(parents=True)
    assert "nested more than 64 deep" in host.clean_up(base, "pushed")


# ---------------------------------------------------------------- what was fetched

@pytest.mark.parametrize("where", ["a worktree", "the workspace"])
@pytest.mark.parametrize("ref", ["main", "HEAD"])
@pytest.mark.parametrize("scheme", ["", "file://"])
def test_what_was_fetched_from_a_folder_counts(host, where, ref, scheme):
    base, tree = linked(host.ws, AT[0])
    clone = host.ws.parent.parent / "clone"
    sh(host.ws, "clone", "-q", str(host.ws), str(clone))
    sh(clone, "checkout", "-q", "-B", "main")
    commit(clone, "in a clone")
    sh(tree if where == "a worktree" else host.ws, "fetch", "-q", f"{scheme}{clone}", ref)
    clone.rename(clone.with_name("gone"))
    assert host.clean_up(base, "pushed") == ALONE


@pytest.mark.parametrize("address", ["https://example.com/a/b", "git@example.com:a/b", "ssh://git@example.com/a/b",
                                     "ssh://git@example.com:2222/a/b", "http://192.0.2.7:3000/a", "[2001:db8::1]:a",
                                     "git@gitserver:a of b", "https://example.com/a of c/b"])
def test_what_was_fetched_from_a_server_does_not_count(host, address):
    """A pull request, for example: no branch of `origin` has to name it."""
    base, tree = linked(host.ws, AT[0])
    for folder in (own(tree), host.ws / ".git"):
        (folder / "FETCH_HEAD").write_text(f"{a_commit(tree)}\t\t'refs/pull/1/head' of {address}\n")
    assert host.clean_up(base, "pushed") == ""


@pytest.mark.parametrize("folder", ["notes of a:b", "it's of a:b", "a:b"])
@pytest.mark.parametrize("ref", ["main", "it's", "v1", "refs/pull/1/head", "HEAD"])
def test_a_folder_of_any_name_is_no_server(host, folder, ref):
    base, tree = linked(host.ws, AT[0])
    clone = host.ws.parent.parent / folder
    sh(host.ws, "clone", "-q", str(host.ws), str(clone))
    sh(clone, "checkout", "-q", "-B", "main")
    commit(clone, "in a clone")
    for name in ("refs/heads/it's", "refs/pull/1/head"):
        sh(clone, "update-ref", name, "HEAD")
    sh(clone, "tag", "v1")
    sh(tree, "fetch", "-q", "--no-tags", str(clone), ref)
    clone.rename(clone.with_name("gone"))
    assert host.clean_up(base, "pushed") == ALONE


@pytest.mark.parametrize("address", [
    "ssh://localhost/a/b", "ssh://git@LOCALHOST:22/a/b", "http://127.0.0.1:8000/a", "http://127.1/a", "http://[::1]/a",
    "http://[::1]:8000/a", "http://[::ffff:127.0.0.1]/a", "http://0.0.0.0/a", "http://2130706433/a", "http://0x7f.1/a",
    "git://git.localhost/a", "http://localhost./a", "git@localhost:a/b", "[::1]:a/b", "git@[::1]:a/b",
    "[localhost:22]:a/b", "127.0.0.1:a", "C:/x", "C:\\x", "c:x", "ext::sh -c x", "http:///a", "other"])
@pytest.mark.parametrize("note", ["", "branch 'main' of "])
def test_what_was_fetched_on_this_computer_counts(host, address, note):
    base, tree = linked(host.ws, AT[0])
    (own(tree) / "FETCH_HEAD").write_text(f"{a_commit(tree)}\t\t{note}{address}\n")
    assert host.clean_up(base, "pushed") == ALONE


@pytest.mark.parametrize("by", ["the harness", "the agent"])
def test_what_a_local_project_fetched_from_its_source_does_not_count(host, tmp_path, by):
    """The source is a folder, too, and `origin` has it."""
    source = make_repo(tmp_path / "src")
    project = Project(name="p", repo=str(source))
    host.ws.mkdir(parents=True, exist_ok=True)
    info = projects.prepare(project, host.ws, SID)
    (source / "app.py").write_text("VALUE = 5\n")
    sh(source, "commit", "-q", "-a", "-m", "later")
    if by == "the harness":
        projects.refresh_origin(project, host.ws)
    else:
        sh(host.ws, "fetch", "-q", "origin")
    fetched = (host.ws / ".git" / "FETCH_HEAD")
    assert by == "the harness" or sh(source, "rev-parse", "HEAD") in fetched.read_text()
    assert host.clean_up(info["base_commit"], "", repo=str(source)) == ""


# ---------------------------------------------------------------- local projects and rewinds

@pytest.mark.parametrize("at", AT)
@pytest.mark.parametrize(("work", "reason"), [
    (None, ""), (changed, WORKTREE), (skipped, HIDDEN), (detached, ALONE), (paused_rebase, UNFINISHED)])
def test_a_worktree_in_the_workspace_of_a_local_project(host, tmp_path, at, work, reason):
    source = make_source(tmp_path / "src")
    base, tree = linked(host.ws, at)
    (host.ws / "late.txt").write_text("x")
    if work:
        work(tree)
    assert host.clean_up(base, "", repo=str(source)) == reason
    assert sh(source, "show", f"{BRANCH}:late.txt") == "x"      # saved in either case


@pytest.mark.parametrize("work", [None, changed])
def test_a_worktree_in_a_workspace_that_was_rewound(tmp_path, work):
    async def body():
        source = make_repo(tmp_path / "src")
        (source / ".gitignore").write_text("trees/\n")
        sh(source, "add", ".gitignore")
        sh(source, "commit", "-q", "-m", "ignore the worktrees")
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        project, ws = m.cfg.projects["proj"], Path(s["workspace"])
        sh(ws, "worktree", "add", "-q", "--detach", str(ws / "trees" / "x"), s["base_commit"])
        tree = ws / "trees" / "x"
        if work:
            (tree / "app.py").write_text("VALUE = 3\n")
        before = sh(tree, "status", "--porcelain"), sh(tree, "rev-parse", "HEAD")
        await m.rewind(s["id"], 1)
        assert (sh(tree, "status", "--porcelain"), sh(tree, "rev-parse", "HEAD")) == before
        await m.rewind(s["id"], 2)
        await m.rewind(s["id"], 1)
        assert "saved branch" in projects.reason_to_keep(project, ws, s["id"], s["branch"], s["base_commit"])
        sh(source, "branch", "-q", "-D", s["branch"])       # what was saved after the run
        reason = projects.reason_to_keep(project, ws, s["id"], s["branch"], s["base_commit"])
        assert reason == (WORKTREE if work else "")
        await m.stop()
    asyncio.run(body())


# ---------------------------------------------------------------- what changes meanwhile

def test_a_worktree_that_is_replaced_while_it_is_checked_keeps_the_workspace(host, tmp_path, monkeypatch):
    base, tree = linked(host.ws, AT[0])
    real, elsewhere = projects._run, tmp_path / "elsewhere"
    elsewhere.mkdir()
    for path in tree.iterdir():
        if path.name != ".git":
            (elsewhere / path.name).write_bytes(path.read_bytes())

    def run(args, *rest, **options):
        if "status" in args and str(tree) in args and not tree.is_symlink():
            tree.rename(tmp_path / "held")
            tree.symlink_to(elsewhere)
        return real(args, *rest, **options)
    monkeypatch.setattr(projects, "_run", run)
    assert "worktree" in host.clean_up(base, "pushed") and host.ws.exists()
