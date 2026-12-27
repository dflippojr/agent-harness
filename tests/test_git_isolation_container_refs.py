"""Host git on a workspace keeps what git in the container does to its refs meanwhile (#1164).

The harness lock orders host callers only; the agent's git takes no harness lock. These tests run a plain git process
on the workspace at a fixed point inside an isolated host call: after the host took its copy of the refs and before
it finishes with them. No thread or sleep decides the timing.
"""
from __future__ import annotations

import errno
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from harness import checkpoints, projects, repomap, state
from harness.changes import workspace_changes
from harness.config import Project
from harness.projects import GitError, git, prepare, refresh_origin, snapshot
from host_git import needs_host_git

STATE = ("HEAD", "packed-refs", "FETCH_HEAD", "ORIG_HEAD", "shallow", "index")


def sh(repo: Path, *args: str) -> str:
    """Plain git, as the agent runs it in the container: no harness call and no harness lock."""
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, message: str) -> str:
    sh(repo, "commit", "-q", "--allow-empty", "-m", message)
    return sh(repo, "rev-parse", "HEAD")


def during(monkeypatch, command: str, action) -> list:
    """Run `action` once, inside the first isolated host call of git `command`, before its git process starts.
    Returns the list that then holds the action's result."""
    done: list = []
    real = projects._run

    def run(args, *a, **k):
        if "--git-dir" in args and command in args and not done:
            done.append(None)  # the action's own git is not a host call, but never run it twice
            done[0] = action()
        return real(args, *a, **k)

    monkeypatch.setattr(projects, "_run", run)
    return done


# The host's own commit (`projects._commit_index`): what the container does before each of its steps.
at_each_commit_step = pytest.mark.parametrize("step", ["write-tree", "commit-tree", "update-ref"])


@pytest.fixture
def source(tmp_path) -> Path:
    src = tmp_path / "src"
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    (src / "app.py").write_bytes(b"VALUE = 1\n")
    sh(src, "add", ".")
    commit(src, "init")
    sh(src, "branch", "gone")
    return src


@pytest.fixture
def ws(tmp_path, source) -> Path:
    workspace = tmp_path / "ws"
    prepare(Project(name="proj", repo=str(source)), workspace, "refs01")
    return workspace


BRANCH = "refs/heads/agent/refs01"


def agent_work(ws: Path):
    def work() -> str:
        sha = commit(ws, "made in the container")
        sh(ws, "tag", "container-tag")
        sh(ws, "branch", "container-branch")
        return sha
    return work


def assert_agent_work_kept(ws: Path, sha: str) -> None:
    assert sh(ws, "rev-parse", BRANCH) == sha, "the branch tip moved back"
    tags = sh(ws, "for-each-ref", "--format=%(objectname) %(refname)", "refs/tags", "refs/heads/container-branch")
    assert tags.splitlines() == [f"{sha} refs/heads/container-branch", f"{sha} refs/tags/container-tag"]
    assert "made in the container" in sh(ws, "reflog", "show", BRANCH)
    assert "made in the container" in sh(ws, "reflog", "show", "HEAD")


@needs_host_git
def test_a_host_read_keeps_a_commit_and_tag_made_in_the_container(ws, monkeypatch):
    made = during(monkeypatch, "status", agent_work(ws))
    workspace_changes(ws)
    assert made, "the container's git never ran inside the host call"
    assert_agent_work_kept(ws, made[0])


@needs_host_git
def test_a_host_fetch_keeps_a_commit_and_tag_made_in_the_container(ws, source, monkeypatch):
    sh(source, "branch", "-D", "gone")
    new_base = commit(source, "new upstream commit")
    made = during(monkeypatch, "fetch", agent_work(ws))
    assert refresh_origin(Project(name="proj", repo=str(source)), ws) == ""
    assert made, "the container's git never ran inside the host call"
    assert_agent_work_kept(ws, made[0])
    # What the fetch meant to change did change: one ref updated, one pruned.
    assert sh(ws, "rev-parse", "refs/remotes/origin/main") == new_base
    assert "origin/gone" not in sh(ws, "branch", "-r")


@needs_host_git
@at_each_commit_step
def test_a_host_commit_keeps_a_tag_and_branch_made_in_the_container(ws, monkeypatch, step):
    (ws / "app.py").write_bytes(b"VALUE = 2\n")
    old = sh(ws, "rev-parse", "HEAD")

    def work() -> None:
        sh(ws, "tag", "container-tag")
        sh(ws, "branch", "container-branch")

    made = during(monkeypatch, step, work)
    assert snapshot(ws, "saved by the host") is True
    assert made, "the container's git never ran inside the host call"
    kept = sh(ws, "for-each-ref", "--format=%(objectname) %(refname)", "refs/tags", "refs/heads/container-branch")
    assert kept.splitlines() == [f"{old} refs/heads/container-branch", f"{old} refs/tags/container-tag"]
    assert sh(ws, "log", "-1", "--format=%s %P", BRANCH) == f"saved by the host {old}"
    assert "saved by the host" in sh(ws, "reflog", "show", "HEAD")


def state_files(ws: Path) -> dict[str, tuple]:
    """Every ref state file and the index, with the inode and times that any rewrite would change."""
    git_dir = ws / ".git"
    paths = [git_dir / name for name in STATE] + [p for d in ("refs", "logs") for p in (git_dir / d).rglob("*")]
    return {str(p.relative_to(git_dir)): (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_ctime_ns)
            for p in paths if p.exists()}


@needs_host_git
def test_loading_changes_writes_no_ref_state_and_no_index(ws):
    sh(ws, "tag", "a-tag")
    commit(ws, "second")
    (ws / "new.txt").write_bytes(b"untracked\n")
    os.utime(ws / "app.py", ns=(1, 1))  # a stale index entry: a status or diff that may take the lock rewrites it
    before = state_files(ws)
    assert workspace_changes(ws)["repos"]
    assert state_files(ws) == before


@needs_host_git
@pytest.mark.parametrize("read", [
    state.git_porcelain, state._rev_parse_head, repomap.list_source_files, projects.head, checkpoints.head_and_branch,
    lambda ws: projects.commits_ahead(ws, "main"), lambda ws: checkpoints.git_state(ws, "agent/refs01"),
], ids=["git_porcelain", "rev_parse_head", "list_source_files", "head", "head_and_branch", "commits_ahead", "git_state"])
def test_every_other_reader_writes_no_ref_state_and_no_index(ws, monkeypatch, read):
    monkeypatch.setattr(checkpoints, "_read_head", lambda *_: None)  # make head_and_branch ask git
    sh(ws, "tag", "a-tag")
    commit(ws, "second")
    (ws / "new.txt").write_bytes(b"untracked\n")
    os.utime(ws / "app.py", ns=(1, 1))
    made = during(monkeypatch, "--git-dir", lambda: state_files(ws))
    assert read(ws)
    assert made, "the reader ran no host git"
    assert state_files(ws) == made[0]


# ---------------------------------------------------------------- both sides change refs

def refs(ws: Path) -> dict[str, str]:
    lines = sh(ws, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    return dict(line.split(" ") for line in lines)


@needs_host_git
@at_each_commit_step
def test_a_branch_both_sides_moved_keeps_the_containers_commit_and_reports_it(ws, monkeypatch, step):
    (ws / "app.py").write_bytes(b"VALUE = 2\n")
    made = during(monkeypatch, step, lambda: sh(ws, "commit", "-q", "--allow-empty", "--only", "-m", "agent") or
                  sh(ws, "rev-parse", "HEAD"))
    with pytest.raises(GitError, match=f"refs changed during this operation.*'{BRANCH}' changed"):
        snapshot(ws, "saved by the host")
    assert sh(ws, "rev-parse", BRANCH) == made[0]
    assert "saved by the host" not in sh(ws, "reflog", "show", "HEAD")
    assert snapshot(ws, "saved by the host") is True  # nothing was lost: the next save commits it on top
    assert sh(ws, "log", "-1", "--format=%s %P") == f"saved by the host {made[0]}"


@needs_host_git
@pytest.mark.parametrize("command", ["status", "update-ref"], ids=["read", "write"])
def test_refs_the_container_deleted_moved_or_packed_stay_that_way(ws, monkeypatch, command):
    sh(ws, "tag", "deleted")
    sh(ws, "branch", "moved")
    sh(ws, "tag", "packed")

    def work() -> str:
        sh(ws, "tag", "-d", "deleted")
        sh(ws, "checkout", "-q", "moved")
        sha = commit(ws, "on another branch")
        sh(ws, "pack-refs", "--all", "--prune")
        return sha

    made = during(monkeypatch, command, work)
    if command == "status":
        workspace_changes(ws)
    else:
        git(ws, "update-ref", "refs/host/new", "HEAD")
    after = refs(ws)
    assert "refs/tags/deleted" not in after and "refs/tags/packed" in after
    assert after["refs/heads/moved"] == made[0] != after[BRANCH]
    assert sh(ws, "symbolic-ref", "HEAD") == "refs/heads/moved"
    assert after.get("refs/host/new") == (None if command == "status" else after[BRANCH])


@needs_host_git
@at_each_commit_step
@pytest.mark.parametrize("reflogs", [True, False])
def test_a_host_commit_that_raced_a_container_checkout_is_not_saved(ws, monkeypatch, reflogs, step):
    """The index is the workspace's own, so after a checkout there the host's commit holds the other branch's files."""
    if not reflogs:
        sh(ws, "config", "core.logAllRefUpdates", "false")
        shutil.rmtree(ws / ".git" / "logs")
    sh(ws, "branch", "other")
    (ws / "agent.txt").write_bytes(b"agent\n")
    sh(ws, "add", "agent.txt")
    commit(ws, "agent")
    before = refs(ws)
    (ws / "app.py").write_bytes(b"VALUE = 2\n")  # the same in both branches, so the checkout carries it along
    made = during(monkeypatch, step, lambda: sh(ws, "checkout", "-q", "other"))
    with pytest.raises(GitError, match=f"refs changed during this operation.*'{BRANCH}': HEAD changed"):
        snapshot(ws, "saved by the host")
    assert made, "the container's git never ran inside the host call"
    assert refs(ws) == before, "a branch got a commit with the other branch's files"
    assert sh(ws, "symbolic-ref", "HEAD") == "refs/heads/other"
    assert "saved by the host" not in sh(ws, "reflog", "show", "HEAD") + sh(ws, "reflog", "show", BRANCH)
    assert snapshot(ws, "saved by the host") is True  # nothing was lost: the next save commits it where HEAD is now
    assert sh(ws, "diff", "--name-only", before["refs/heads/other"], "refs/heads/other") == "app.py"


@needs_host_git
def test_both_sides_fetching_the_same_update_is_no_conflict(ws, source, monkeypatch):
    new_base = commit(source, "new upstream commit")
    during(monkeypatch, "fetch", lambda: sh(ws, "fetch", "-q", "origin"))
    assert refresh_origin(Project(name="proj", repo=str(source)), ws) == ""
    assert refs(ws)["refs/remotes/origin/main"] == new_base
    log = (ws / ".git" / "logs" / "refs" / "remotes" / "origin" / "main").read_text()
    assert log.count(new_base) == 1


# ---------------------------------------------------------------- deletions

@needs_host_git
@pytest.mark.parametrize("stored", ["loose", "packed", "both"])
def test_fetch_prune_deletes_the_ref_however_it_is_stored(ws, source, stored):
    sh(ws, "tag", "-a", "annotated", "-m", "a peeled line in packed-refs")
    sh(ws, "tag", "zz-last")
    if stored != "loose":
        sh(ws, "pack-refs", "--all", "--prune")
    if stored != "packed":
        sha = sh(ws, "rev-parse", "refs/remotes/origin/gone")
        path = ws / ".git" / "refs" / "remotes" / "origin" / "gone"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{sha}\n".encode())
    before = refs(ws)
    sh(source, "branch", "-D", "gone")
    assert refresh_origin(Project(name="proj", repo=str(source)), ws) == ""
    before.pop("refs/remotes/origin/gone")
    assert refs(ws) == before
    assert sh(ws, "rev-parse", "annotated^{commit}") == sh(ws, "rev-parse", "zz-last")
    assert "origin/gone" not in (ws / ".git" / "packed-refs").read_text()
    sh(ws, "fsck", "--strict")


@needs_host_git
@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
def test_a_ref_the_container_moved_is_not_pruned(ws, source, monkeypatch, packed):
    def work() -> str:
        sha = commit(ws, "agent")
        sh(ws, "update-ref", "refs/remotes/origin/gone", sha)
        if packed:
            sh(ws, "pack-refs", "--all", "--prune")
        return sha

    sh(source, "branch", "-D", "gone")
    made = during(monkeypatch, "fetch", work)
    with pytest.raises(GitError, match="'refs/remotes/origin/gone' changed"):
        git(ws, "fetch", "-q", "--prune", str(source), "+refs/heads/*:refs/remotes/origin/*")
    assert refs(ws)["refs/remotes/origin/gone"] == made[0]


@needs_host_git
def test_a_locked_packed_refs_keeps_the_whole_ref(ws, monkeypatch):
    """Deleting only the loose file would bring back the older packed value."""
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
    sh(ws, "update-ref", "refs/heads/topic", "HEAD")
    sh(ws, "pack-refs", "--all", "--prune")
    new = commit(ws, "newer")
    sh(ws, "update-ref", "refs/heads/topic", new)
    lock = ws / ".git" / "packed-refs.lock"
    during(monkeypatch, "update-ref", lambda: lock.write_bytes(b""))
    with pytest.raises(GitError, match="packed-refs is locked by another git process"):
        git(ws, "update-ref", "-d", "refs/heads/topic")
    assert lock.exists(), "another process's lock was removed"
    lock.unlink()
    assert refs(ws)["refs/heads/topic"] == new


@needs_host_git
def test_a_host_delete_of_a_packed_ref_keeps_it_while_its_lock_is_held(ws, monkeypatch):
    """Plain git keeps a ref whose lock another process holds. The write-back does the same, so the ref is still there
    and the error says why it was not deleted."""
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
    sha = sh(ws, "rev-parse", "HEAD")
    sh(ws, "update-ref", "refs/heads/topic", sha)
    sh(ws, "pack-refs", "--all", "--prune")
    lock = ws / ".git" / "refs" / "heads" / "topic.lock"
    lock.write_bytes(b"")
    with pytest.raises(GitError, match="'refs/heads/topic' is locked by another git process"):
        git(ws, "update-ref", "-d", "refs/heads/topic")
    assert lock.exists(), "another process's lock was removed"
    lock.unlink()
    assert refs(ws)["refs/heads/topic"] == sha


@needs_host_git
def test_a_locked_packed_ref_does_not_hold_back_the_others(ws, monkeypatch):
    """A packed ref whose lock is held stays; the other refs in the same call are still deleted."""
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
    sha = sh(ws, "rev-parse", "HEAD")
    sh(ws, "update-ref", "refs/heads/topic", sha)
    sh(ws, "update-ref", "refs/heads/other", sha)
    sh(ws, "pack-refs", "--all", "--prune")
    lock = ws / ".git" / "refs" / "heads" / "topic.lock"
    lock.write_bytes(b"")
    with pytest.raises(GitError, match="'refs/heads/topic' is locked by another git process"):
        git(ws, "update-ref", "--stdin", input_="delete refs/heads/topic\ndelete refs/heads/other\n")
    assert lock.exists(), "another process's lock was removed"
    lock.unlink()
    assert refs(ws)["refs/heads/topic"] == sha
    assert "refs/heads/other" not in refs(ws)


def packed_branches(ws: Path, *names: str) -> str:
    sha = sh(ws, "rev-parse", "HEAD")
    for name in names:
        sh(ws, "update-ref", f"refs/heads/{name}", sha)
    sh(ws, "pack-refs", "--all", "--prune")
    return sha


def after_unlock(monkeypatch, ref: str, action) -> None:
    """Run `action` once, right after the write-back removes its own lock on `ref`, once the packed entry is gone."""
    real, done = projects._drop_lock_file, []

    def drop(root, path):
        real(root, path)
        packed = os.fsdecode(projects._read_if_file(root, "packed-refs") or b"")
        if path == ref and not done and ref not in packed:
            done.append(action())

    monkeypatch.setattr(projects, "_drop_lock_file", drop)


@needs_host_git
def test_one_failed_unlock_still_removes_the_other_locks(ws, monkeypatch):
    """The write-back's own locks all go, even when removing one of them fails; the failure is still reported."""
    packed_branches(ws, "a", "b", "c")
    real, calls = projects._drop_lock_file, []

    def drop(root, path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError(errno.EMFILE, "Too many open files")
        real(root, path)

    monkeypatch.setattr(projects, "_drop_lock_file", drop)
    with pytest.raises(GitError, match="Too many open files"):
        git(ws, "update-ref", "--stdin", input_="".join(f"delete refs/heads/{n}\n" for n in "abc"))
    heads = ws / ".git" / "refs" / "heads"
    assert calls[0] == "refs/heads/a"
    assert not (heads / "b.lock").exists() and not (heads / "c.lock").exists()
    (heads / "a.lock").unlink()


@needs_host_git
def test_a_packed_ref_made_again_right_after_its_delete_stays(ws, monkeypatch):
    """The packed entry, the loose file and the reflog go under one hold of the ref's lock, as in git. A ref the
    workspace's git makes again once that lock is free, even at the same value, is a newer ref and stays."""
    sha = packed_branches(ws, "topic")
    after_unlock(monkeypatch, "refs/heads/topic", lambda: sh(ws, "update-ref", "refs/heads/topic", sha))
    git(ws, "update-ref", "-d", "refs/heads/topic")
    assert refs(ws)["refs/heads/topic"] == sha


@needs_host_git
def test_a_packed_ref_locked_right_after_its_delete_is_reported_deleted(ws, monkeypatch):
    """A ref this call deleted is not named among the changes that were not saved, even when another git process
    takes its lock right afterwards."""
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
    packed_branches(ws, "topic", "other")
    heads = ws / ".git" / "refs" / "heads"
    (heads / "topic.lock").write_bytes(b"")
    after_unlock(monkeypatch, "refs/heads/other", lambda: (heads / "other.lock").write_bytes(b""))
    with pytest.raises(GitError, match="'refs/heads/topic' is locked by another git process") as error:
        git(ws, "update-ref", "--stdin", input_="delete refs/heads/topic\ndelete refs/heads/other\n")
    assert "refs/heads/other" not in str(error.value)
    (heads / "other.lock").unlink()
    (heads / "topic.lock").unlink()
    assert "refs/heads/other" not in refs(ws)
    assert "refs/heads/topic" in refs(ws)


@needs_host_git
def test_one_locked_packed_ref_does_not_keep_the_others_locked_for_the_whole_wait(ws, monkeypatch):
    """Git waits 0.1 s for a ref's lock. While the write-back waits for a stuck one, the free refs it already locked
    stay locked about that long too, not for the whole write-back wait, or git in the workspace fails on them."""
    packed_branches(ws, "a", "topic")
    heads = ws / ".git" / "refs" / "heads"
    (heads / "topic.lock").write_bytes(b"")
    real, polls = projects._sleep, []

    def sleep(seconds) -> None:
        polls.append((time.monotonic(), (heads / "a.lock").exists()))
        real(seconds)

    monkeypatch.setattr(projects, "_sleep", sleep)
    with pytest.raises(GitError, match="'refs/heads/topic' is locked by another git process"):
        git(ws, "update-ref", "--stdin", input_="delete refs/heads/a\ndelete refs/heads/topic\n")
    held = [at for at, locked in polls if locked]
    assert not held or held[-1] - held[0] < 1.0, f"refs/heads/a stayed locked {held[-1] - held[0]:.1f} s"
    (heads / "topic.lock").unlink()
    assert "refs/heads/a" not in refs(ws)
    assert "refs/heads/topic" in refs(ws)


@needs_host_git
def test_many_locked_packed_refs_keep_the_others_locked_no_longer_than_one(ws, monkeypatch):
    """A killed git leaves a lock on every ref of its transaction. Git gives up at the first ref it cannot lock, so the
    write-back waits git's 0.1 s once for all of them, not once per ref, while it holds the free refs' locks."""
    stuck = [f"stuck{n:02}" for n in range(30)]
    packed_branches(ws, "a", *stuck)
    heads = ws / ".git" / "refs" / "heads"
    for name in stuck:
        (heads / f"{name}.lock").write_bytes(b"")
    real, polls = projects._sleep, []

    def sleep(seconds) -> None:
        polls.append((time.monotonic(), (heads / "a.lock").exists()))
        real(seconds)

    monkeypatch.setattr(projects, "_sleep", sleep)
    with pytest.raises(GitError, match="'refs/heads/stuck00' is locked by another git process"):
        git(ws, "update-ref", "--stdin", input_="".join(f"delete refs/heads/{n}\n" for n in ["a", *stuck]))
    held = [at for at, locked in polls if locked]
    assert not held or held[-1] - held[0] < 0.5, f"refs/heads/a stayed locked {held[-1] - held[0]:.2f} s"
    for name in stuck:
        (heads / f"{name}.lock").unlink()
    assert "refs/heads/a" not in refs(ws)
    assert all(f"refs/heads/{name}" in refs(ws) for name in stuck)


@needs_host_git
def test_a_lock_freed_on_the_way_out_is_not_removed_again(ws, monkeypatch):
    """When taking a ref's lock is cut short after the lock file was made, that file is removed once. A lock another
    git process takes right afterwards under the same name is that process's and stays."""
    packed_branches(ws, "topic")
    lock = ws / ".git" / "refs" / "heads" / "topic.lock"
    stopped, taken = [], []

    class StoppedLock(projects._EntryLock):
        @property
        def held(self) -> bool:
            return self.__dict__.get("_held", True)

        @held.setter
        def held(self, value: bool) -> None:
            if not value and self.name == "topic" and not stopped:
                stopped.append(True)
                raise RuntimeError("stopped while taking the lock")
            self.__dict__["_held"] = value

        def release(self) -> None:
            super().release()
            if stopped and self.name == "topic" and not taken:
                taken.append(True)
                lock.write_bytes(b"")  # another git process takes the free lock

    monkeypatch.setattr(projects, "_EntryLock", StoppedLock)
    with pytest.raises(RuntimeError, match="stopped while taking the lock"):
        git(ws, "update-ref", "-d", "refs/heads/topic")
    assert taken, "the write-back did not free its lock"
    assert lock.exists(), "another process's lock was removed"
    lock.unlink()
    assert "refs/heads/topic" in refs(ws)


@needs_host_git
def test_a_ref_name_turns_from_directory_to_file_and_back(ws):
    sha = sh(ws, "rev-parse", "HEAD")
    for old, new in (("refs/heads/a/b/c", "refs/heads/a"), ("refs/heads/a", "refs/heads/a/b")):
        sh(ws, "update-ref", "--create-reflog", old, sha)
        git(ws, "update-ref", "--stdin", input_=f"delete {old}\n")
        assert old not in refs(ws)
        git(ws, "update-ref", new, sha)
        assert refs(ws)[new] == sha
        sh(ws, "update-ref", "-d", new)
    # Git may leave empty directories where a ref is to go.
    (ws / ".git" / "refs" / "heads" / "x" / "y").mkdir(parents=True)
    (ws / ".git" / "logs" / "refs" / "heads" / "x" / "y").mkdir(parents=True)
    git(ws, "update-ref", "refs/heads/x", sha)
    assert refs(ws)["refs/heads/x"] == sha


@needs_host_git
@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
@pytest.mark.parametrize("host, agent", [("refs/heads/a", "refs/heads/a/b"), ("refs/heads/a/b", "refs/heads/a")])
def test_a_new_ref_never_clashes_with_one_the_container_made(ws, monkeypatch, host, agent, packed):
    def work() -> None:
        sh(ws, "update-ref", agent, "HEAD")
        if packed:
            sh(ws, "pack-refs", "--all", "--prune")

    during(monkeypatch, "update-ref", work)
    with pytest.raises(GitError, match="refs changed during this operation"):
        git(ws, "update-ref", host, "HEAD")
    after = refs(ws)
    assert agent in after and host not in after


# ---------------------------------------------------------------- locks

@needs_host_git
@pytest.mark.parametrize("freed", [True, False])
def test_a_host_write_waits_for_the_containers_lock_on_the_ref(ws, monkeypatch, freed):
    sha, old = commit(ws, "agent"), sh(ws, "rev-parse", "main")
    lock = ws / ".git" / "refs" / "heads" / "main.lock"
    during(monkeypatch, "update-ref", lambda: lock.write_bytes(b""))
    waits = []

    def sleep(_seconds) -> None:
        waits.append(lock.exists())
        if freed:
            lock.unlink()

    monkeypatch.setattr(projects, "_sleep", sleep)
    if freed:
        git(ws, "update-ref", "refs/heads/main", sha)
        assert waits == [True]
    else:
        monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
        with pytest.raises(GitError, match="'refs/heads/main' is locked by another git process"):
            git(ws, "update-ref", "refs/heads/main", sha)
        assert lock.exists(), "another process's lock was removed"
    assert refs(ws)["refs/heads/main"] == (sha if freed else old)


@needs_host_git
def test_many_locked_refs_share_one_wait(ws, monkeypatch):
    """A killed git can leave a lock file on every ref it was updating. The wait is for the whole write-back, and a
    ref that is free is still written after it has passed."""
    sha, wait = commit(ws, "agent"), 1.0
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", wait)
    locked = [f"refs/host/{n}" for n in range(8)]
    locks = [ws / ".git" / f"{ref}.lock" for ref in locked]

    def leave_locks() -> None:
        locks[0].parent.mkdir(parents=True)
        for lock in locks:
            lock.write_bytes(b"")

    during(monkeypatch, "update-ref", leave_locks)
    started = time.monotonic()
    with pytest.raises(GitError) as error:
        git(ws, "update-ref", "--stdin", input_="".join(f"create {ref} {sha}\n" for ref in [*locked, "refs/host/free"]))
    took = time.monotonic() - started
    assert all(f"'{ref}' is locked by another git process" in str(error.value) for ref in locked)
    assert wait <= took < len(locked) * wait / 2, f"took {took:.1f} s"
    assert all(lock.exists() for lock in locks), "another process's lock was removed"
    assert {ref for ref in refs(ws) if ref.startswith("refs/host/")} == {"refs/host/free"}


@needs_host_git
def test_a_lock_the_container_holds_is_never_copied_in_or_back(ws):
    """The lock file exists only while the host takes its copy. It must not stop the host's git, nor come back."""
    lock = ws / ".git" / "refs" / "heads" / "main.lock"
    real = projects._copy_git_state
    lock.write_bytes(b"")

    def copy_state(src, dst, *taken):
        real(src, dst, *taken)
        lock.unlink(missing_ok=True)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(projects, "_copy_git_state", copy_state)
        git(ws, "update-ref", "refs/heads/main", "HEAD")
    assert not list((ws / ".git").rglob("*.lock"))


@needs_host_git
def test_a_ref_packed_during_the_copy_in_is_still_read(ws, monkeypatch):
    """The container packs its refs between the listing of the loose ones and their copy."""
    sh(ws, "update-ref", "refs/tags/t", "HEAD")
    real, done = projects._StateDir.names, []

    def names(self):
        listed = real(self)
        if self.path == ws / ".git" / "refs" / "tags" and not done:
            done.append(sh(ws, "pack-refs", "--all", "--prune"))
        return listed

    monkeypatch.setattr(projects._StateDir, "names", names)
    assert git(ws, "rev-parse", "refs/tags/t", read_only=True).out.strip() == sh(ws, "rev-parse", "HEAD")
    assert done


@needs_host_git
@pytest.mark.parametrize("read, expected", [
    (lambda ws: git(ws, "log", "--format=%s", check=False, read_only=True).out, "init\n"),
    (lambda ws: [f for repo in workspace_changes(ws)["repos"] for f in repo["files"]], []),
], ids=["log", "changes"])
def test_a_branch_created_during_the_copy_in_never_leaves_head_unborn(ws, monkeypatch, read, expected):
    """The container creates and checks out a branch between the listing of the loose branches and their copy."""
    real, done = projects._StateDir.names, []

    def names(self):
        listed = real(self)
        if self.path == ws / ".git" / "refs" / "heads":  # in every host call: Changes makes several
            done.append(sh(ws, "checkout", "-q", "-b", f"fresh{len(done)}"))
        return listed

    monkeypatch.setattr(projects._StateDir, "names", names)
    assert read(ws) == expected
    assert done


def before_copying(monkeypatch, ws: Path, name: str, action) -> list:
    """Run `action` once, when a copy-in is about to copy top-level state file `name`."""
    real, done = projects._copy_top_file, []

    def copy(src, dst, copied):
        if src.path == ws / ".git" and copied == name and not done:
            done.append(None)
            action()
        real(src, dst, copied)

    monkeypatch.setattr(projects, "_copy_top_file", copy)
    return done


def after_head_is_read(monkeypatch, ws: Path, action) -> list:
    real, done = projects._copy_top_file, []

    def copy(src, dst, copied):
        real(src, dst, copied)
        if src.path == ws / ".git" and copied == "HEAD" and not done:
            done.append(None)
            action()

    monkeypatch.setattr(projects, "_copy_top_file", copy)
    return done


def after_the_refs_are_copied(monkeypatch, ws: Path, action) -> list:
    return before_copying(monkeypatch, ws, "packed-refs", action)  # the first file copied after the ref directories


def delete_current_branch(ws: Path) -> None:
    sh(ws, "checkout", "-q", "main")
    sh(ws, "branch", "-D", "agent/refs01")


def rename_current_branch(ws: Path) -> None:
    sh(ws, "branch", "-m", "renamed")


def head_branch(ws: Path) -> str:
    """The branch HEAD names, read by host git; empty when HEAD does not resolve."""
    return git(ws, "rev-parse", "--verify", "--symbolic-full-name", "HEAD", check=False, read_only=True).out.strip()


def changed_files(ws: Path) -> list:
    return [f for repo in workspace_changes(ws)["repos"] for f in repo["files"]]


@needs_host_git
@pytest.mark.parametrize("read", [head_branch, changed_files])
@pytest.mark.parametrize("stored", ["loose", "packed"])
@pytest.mark.parametrize("point", [after_head_is_read, after_the_refs_are_copied])
@pytest.mark.parametrize("action, now", [(delete_current_branch, "main"), (rename_current_branch, "renamed")],
                         ids=["deleted", "renamed"])
def test_a_branch_deleted_or_renamed_during_the_copy_in_never_leaves_head_unborn(ws, monkeypatch, action, now, point,
                                                                                stored, read):
    if stored == "packed":
        sh(ws, "pack-refs", "--all", "--prune")
    done = point(monkeypatch, ws, lambda: action(ws))
    assert read(ws) == (f"refs/heads/{now}" if read is head_branch else [])
    assert done, "the container's git never ran during the copy-in"


@needs_host_git
def test_a_head_that_moves_in_every_copy_in_is_an_error_not_an_unborn_branch(ws, monkeypatch):
    """Each copy finds HEAD's branch gone and HEAD on a new one: after three the call fails, and runs no git."""
    real, done = projects._copy_top_file, []

    def copy(src, dst, name):
        real(src, dst, name)
        if src.path == ws / ".git" and name == "HEAD":
            old = sh(ws, "symbolic-ref", "--short", "HEAD")
            sh(ws, "checkout", "-q", "-b", f"fresh{len(done)}")
            sh(ws, "branch", "-D", old)
            done.append(old)

    monkeypatch.setattr(projects, "_copy_top_file", copy)
    with pytest.raises(GitError, match="HEAD kept changing"):
        git(ws, "log", "-1", read_only=True)
    assert done == ["agent/refs01", "fresh0", "fresh1"]


@needs_host_git
def test_a_second_copy_in_keeps_nothing_the_container_removed_since_the_first(ws, monkeypatch):
    (ws / ".git" / "ORIG_HEAD").write_text(sh(ws, "rev-parse", "HEAD") + "\n")

    def work() -> None:
        sh(ws, "checkout", "-q", "main")
        (ws / ".git" / "ORIG_HEAD").unlink()

    done = before_copying(monkeypatch, ws, "shallow", work)  # the last file copied
    assert git(ws, "rev-parse", "--verify", "-q", "ORIG_HEAD", check=False, read_only=True).code == 1
    assert done


@needs_host_git
def test_a_ref_directory_removed_during_the_copy_in_is_skipped(ws, monkeypatch):
    """The container deletes the last ref of a directory between the copy's look at that directory and its open."""
    sh(ws, "update-ref", "refs/heads/dir/last", "HEAD")
    real, done = projects._StateDir.subdir, []

    def subdir(self, name):
        if name == "dir" and not done:
            done.append(sh(ws, "update-ref", "-d", "refs/heads/dir/last"))
        return real(self, name)

    monkeypatch.setattr(projects._StateDir, "subdir", subdir)
    assert git(ws, "rev-parse", "HEAD", read_only=True).out.strip() == sh(ws, "rev-parse", "HEAD")
    assert done and not (ws / ".git" / "refs" / "heads" / "dir").exists()


# ---------------------------------------------------------------- failed calls

@needs_host_git
@pytest.mark.parametrize("keep", [True, False])
def test_a_failed_call_writes_back_its_own_changes_only_if_kept(ws, keep):
    sha = sh(ws, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError, match="stopped"):
        with projects.isolated_git_dir(ws, projects._isolate_env(), keep_on_error=keep) as (flags, env, _):
            projects._run([*flags, "update-ref", "refs/host/new", sha], env=env)
            made = agent_work(ws)()
            raise RuntimeError("stopped")
    assert_agent_work_kept(ws, made)
    assert ("refs/host/new" in refs(ws)) is keep


@needs_host_git
def test_a_failed_call_reports_its_own_error_over_a_conflict(ws):
    host = sh(ws, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "host")
    with pytest.raises(RuntimeError, match="stopped"):
        with projects.isolated_git_dir(ws, projects._isolate_env()) as (flags, env, _):
            projects._run([*flags, "update-ref", "HEAD", host], env=env)
            made = commit(ws, "agent")
            raise RuntimeError("stopped")
    assert refs(ws)[BRANCH] == made


# ---------------------------------------------------------------- links raced in before the write-back

@needs_host_git
@pytest.mark.parametrize("entry, command", [
    ("refs/heads/main", "update-ref refs/heads/main {sha}"),
    ("refs/heads", "update-ref refs/heads/main {sha}"),
    ("logs/refs/heads/main", "update-ref refs/heads/main {sha}"),
    ("logs/refs/heads", "update-ref refs/heads/main {sha}"),
    ("logs", "update-ref refs/heads/main {sha}"),
    ("packed-refs", "update-ref -d refs/tags/t"),
    ("refs/tags", "update-ref -d refs/tags/t"),
    ("HEAD", "symbolic-ref HEAD refs/heads/main"),
    ("logs/HEAD", "symbolic-ref -m why HEAD refs/heads/main"),
    ("ORIG_HEAD", "update-ref ORIG_HEAD {sha}"),
])
def test_a_link_at_an_entry_the_host_changes_is_refused(ws, tmp_path, monkeypatch, entry, command):
    sha = commit(ws, "newer")
    sh(ws, "tag", "t")
    sh(ws, "pack-refs", "--all", "--prune")
    (ws / ".git" / "refs" / "heads" / "main").write_text(sh(ws, "rev-parse", "main") + "\n")  # loose again
    sh(ws, "tag", "loose")
    path, outside = ws / ".git" / entry, tmp_path / "outside"
    git(ws, "update-ref", "ORIG_HEAD", "main")

    def swap() -> None:
        path.rename(outside)
        path.symlink_to(outside, target_is_directory=outside.is_dir())

    def content() -> dict:
        files = [p for p in outside.rglob("*") if p.is_file()] if outside.is_dir() else [outside]
        return {str(p): (p.read_bytes(), p.stat().st_ino) for p in files}

    made = during(monkeypatch, command.split()[0], lambda: swap() or content())
    with pytest.raises(GitError, match="refusing|could not"):
        git(ws, *command.format(sha=sha).split())
    assert made[0] and content() == made[0], "the write went through the link"


@needs_host_git
@pytest.mark.parametrize("call", ["open", "replace"])
@pytest.mark.parametrize("swapped", [".git/refs/heads", ".git/refs", ".git", "."])
def test_a_directory_swapped_for_a_link_during_the_write_back_is_not_followed(ws, tmp_path, monkeypatch, swapped, call):
    """A directory on the ref's path becomes a link right before the write-back locks the ref or renames the new value
    over it: the write goes on in the directory it holds open, and nothing lands where the link points."""
    sha = commit(ws, "newer")
    outside, below = tmp_path / "outside", Path(".git/refs/heads").relative_to(swapped)
    (outside / below).mkdir(parents=True)
    (outside / below / "main").write_bytes(b"outside\n")
    path, moved = ws / swapped, tmp_path / "moved"
    real, done = getattr(os, call), []

    def patched(name, *args, **kwargs):
        if name == "main.lock" and not done:
            done.append(True)
            path.rename(moved)
            path.symlink_to(outside, target_is_directory=True)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(os, call, patched)
    git(ws, "update-ref", "refs/heads/main", sha)
    assert done
    assert {p.relative_to(outside): p.read_bytes() for p in outside.rglob("*") if p.is_file()} == {
        below / "main": b"outside\n"}
    assert (moved / below / "main").read_text().strip() == sha


@needs_host_git
def test_a_reflog_with_another_hard_link_is_replaced_not_written_in_place(ws, tmp_path):
    outside = tmp_path / "outside"
    log = ws / ".git" / "logs" / "HEAD"
    os.link(log, outside)
    before = outside.read_bytes()
    (ws / "app.py").write_bytes(b"VALUE = 2\n")
    assert snapshot(ws, "saved by the host") is True
    assert outside.read_bytes() == before
    assert log.read_bytes().startswith(before) and b"saved by the host" in log.read_bytes()


@needs_host_git
def test_a_read_refuses_a_linked_index(ws, tmp_path):
    index = ws / ".git" / "index"
    index.rename(tmp_path / "outside")
    index.symlink_to(tmp_path / "outside")
    with pytest.raises(GitError, match="index"):
        git(ws, "status", "--porcelain", read_only=True)


@needs_host_git
def test_a_call_that_packs_its_copy_changes_nothing_in_the_workspace(ws):
    before = state_files(ws)
    git(ws, "pack-refs", "--all", "--prune")
    assert state_files(ws) == before


@needs_host_git
def test_a_lock_the_container_takes_right_after_the_hosts_write_is_left_alone(ws, monkeypatch):
    """Renaming its lock file over the ref ends the host's lock; a lock file there afterwards is someone else's."""
    lock = ws / ".git" / "refs" / "heads" / "main.lock"
    sha = commit(ws, "newer")
    real = os.replace

    def replace(source, target, **kwargs):
        real(source, target, **kwargs)
        if source == "main.lock":
            lock.write_bytes(b"the container's")

    monkeypatch.setattr(os, "replace", replace)
    git(ws, "update-ref", "refs/heads/main", sha)
    assert lock.read_bytes() == b"the container's"
    assert refs(ws)["refs/heads/main"] == sha


@needs_host_git
def test_only_names_under_refs_are_written_back(ws):
    """Write-back accepts ref names outside refs/; now only names under refs/ are written back."""
    sha, git_dir = sh(ws, "rev-parse", "HEAD"), ws / ".git"
    before = {p for p in git_dir.rglob("*")}
    with projects.isolated_git_dir(ws, projects._isolate_env()) as (_flags, _env, copy):
        with (copy / "packed-refs").open("ab") as packed:
            for name in ("other/name", "refs-outside/x", "refs/../other-name", "refs/host/./x", "refs/host/new"):
                packed.write(f"{sha} {name}\n".encode())
    assert {str(p.relative_to(git_dir)) for p in set(git_dir.rglob("*")) - before} == {"refs/host", "refs/host/new"}


@needs_host_git
@pytest.mark.parametrize("name", ["refs/heads/main.lock", "refs/heads/main.lock/x", "refs/heads/.x", "refs/.x/y",
                                  "refs/heads/a\x01b", "refs/heads/a\x7fb"],
                         ids=["lock", "lock-directory", "dot", "dot-directory", "control", "delete"])
def test_ref_names_that_git_itself_would_refuse_are_not_written_back(ws, name):
    sha, git_dir = sh(ws, "rev-parse", "HEAD"), ws / ".git"
    before = {p for p in git_dir.rglob("*")}
    with projects.isolated_git_dir(ws, projects._isolate_env()) as (_flags, _env, copy):
        with (copy / "packed-refs").open("ab") as packed:
            packed.write(f"{sha} {name}\n{sha} refs/host/new\n".encode())
    assert {str(p.relative_to(git_dir)) for p in set(git_dir.rglob("*")) - before} == {"refs/host", "refs/host/new"}
    assert not list(git_dir.rglob("*.lock"))


@needs_host_git
def test_a_ref_name_with_a_nul_is_a_git_error_and_is_not_written_back(ws):
    """Ref names that git itself would refuse are not written back."""
    sha, git_dir = sh(ws, "rev-parse", "HEAD"), ws / ".git"
    before = {p for p in git_dir.rglob("*")}
    with pytest.raises(GitError, match="ref name"):
        with projects.isolated_git_dir(ws, projects._isolate_env()) as (_flags, _env, copy):
            with (copy / "packed-refs").open("ab") as packed:
                packed.write(f"{sha} refs/heads/a\0b\n".encode())
    assert {p for p in git_dir.rglob("*")} == before
