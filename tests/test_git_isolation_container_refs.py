"""Host git on a workspace keeps what git in the container does to its refs meanwhile (#1164).

The harness lock orders host callers only; the agent's git takes no harness lock. These tests run a plain git process
on the workspace at a fixed point inside an isolated host call: after the host took its copy of the refs and before
it finishes with them. No thread or sleep decides the timing.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from harness import projects
from harness.changes import workspace_changes
from harness.config import Project
from harness.projects import prepare, refresh_origin, snapshot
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
def test_a_host_commit_keeps_a_tag_and_branch_made_in_the_container(ws, monkeypatch):
    (ws / "app.py").write_bytes(b"VALUE = 2\n")
    old = sh(ws, "rev-parse", "HEAD")

    def work() -> None:
        sh(ws, "tag", "container-tag")
        sh(ws, "branch", "container-branch")

    made = during(monkeypatch, "commit", work)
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
