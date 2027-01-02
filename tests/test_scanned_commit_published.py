"""The scanned commit itself is published, by Merge, by Push and by the save at the end of a run (#1362).
A fork starts at its checkpoint's commit itself."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from harness import projects
from harness.manager import Manager
from host_git import needs_host_git
from test_mac_review_branch import commit, refs
from test_phase3 import edit_steps, finished, make_repo, project_cfg, sh
from test_remote_secret_scan import session

pytestmark = needs_host_git
each_session = pytest.mark.parametrize("where", ["mac", "server"])
each_kind = pytest.mark.parametrize("kind", ["heads", "tags"])


@asynccontextmanager
async def working(tmp_path, where: str, *, url: bool = False):
    """A session on a Mac, or on the Server's own computer: the Manager, its row, its workspace and the repository."""
    if where == "mac":
        async with session(tmp_path, url=url) as (m, s, ws, src, _ex, _runner):
            yield m, s, ws, src
        return
    src = make_repo(tmp_path / "source", bare=url)
    m = Manager(project_cfg(tmp_path, src.as_uri() if url else str(src)), chat=edit_steps())
    await m.start(maintenance=False)
    try:
        s = await finished(m, m.create("bump", project="proj")["id"])
        yield m, s, Path(s["workspace"]), src
    finally:
        await m.stop()


def work(ws, kind: str) -> tuple[str, str]:
    """The session's commit, and another one."""
    commit(ws, "own.py")
    own = sh(ws, "rev-parse", "HEAD")
    sh(ws, "checkout", "-q", "--detach")
    commit(ws, "other.py")
    other = sh(ws, "rev-parse", "HEAD")
    sh(ws, "checkout", "-q", "-")
    sh(ws, "update-ref", f"refs/{kind}/{own}", other)
    return own, other


def holds_none_of(repo, other: str) -> None:
    assert other not in refs(repo)
    assert projects.git(repo, "cat-file", "-e", other, check=False, trusted=True).code != 0


def reviewed(m, s) -> str:
    [review] = [e["data"] for e in m.db.sessions.events(s["id"]) if e["type"] == "review"]
    return review["head"]


@each_session
@each_kind
def test_push_publishes_the_scanned_commit_itself(tmp_path, where, kind):
    async def body():
        async with working(tmp_path, where, url=True) as (m, s, ws, remote):
            own, other = work(ws, kind)
            assert (await m.review(s["id"], "push"))["review"] == "pushed"
            assert sh(remote, "rev-parse", f"refs/heads/{s['branch']}") == own
            holds_none_of(remote, other)
            assert reviewed(m, s) == own[:12]
            assert sh(ws, "rev-parse", f"refs/remotes/origin/{s['branch']}") == own
    asyncio.run(body())


@each_session
@each_kind
def test_merge_publishes_the_scanned_commit_itself(tmp_path, monkeypatch, where, kind):
    async def body():
        async with working(tmp_path, where) as (m, s, ws, src):
            own, other = work(ws, kind)
            real, saved = projects._merge_saved, []

            def merge_saved(*args):
                saved.append(sh(src, "rev-parse", f"refs/heads/{s['branch']}"))
                return real(*args)

            monkeypatch.setattr(projects, "_merge_saved", merge_saved)
            assert (await m.review(s["id"], "merge"))["review"] == "merged"
            assert saved == [own]
            files = sh(src, "ls-tree", "-r", "--name-only", "main").split()
            assert "own.py" in files and "other.py" not in files
            assert not sh(src, "for-each-ref", f"refs/heads/{s['branch']}")     # its work is on main
            holds_none_of(src, other)
            assert reviewed(m, s) == own[:12]
    asyncio.run(body())


@each_session
@each_kind
def test_the_end_of_a_run_saves_the_commit_itself(tmp_path, where, kind):
    async def body():
        async with working(tmp_path, where) as (m, s, ws, src):
            own, other = work(ws, kind)
            await m.runner.save_branch(s["id"])
            assert sh(src, "rev-parse", f"refs/heads/{s['branch']}") == own
            holds_none_of(src, other)
            assert m.db.sessions.events(s["id"])[-1]["data"]["saved"] == own[:12]
    asyncio.run(body())


@each_kind
def test_a_fork_starts_at_its_checkpoints_commit_itself(tmp_path, kind):
    async def body():
        async with working(tmp_path, "server") as (m, s, ws, _src):
            checkpoint = m.runner.checkpointer.checkpoint(s["id"], 1)
            _own, other = work(ws, kind)
            sh(ws, "update-ref", f"refs/{kind}/{checkpoint['head']}", other)
            fork = tmp_path / "fork"
            made = m.runner.checkpointer.prepare_fork(s, 1, "fedcba9876", fork)
            assert sh(fork, "rev-parse", f"refs/heads/{made['branch']}") == checkpoint["head"]
            assert sh(fork, "symbolic-ref", "HEAD") == f"refs/heads/{made['branch']}"
            assert (fork / "app.py").read_text() == "VALUE = 2\n" and not (fork / "other.py").exists()
            holds_none_of(fork, other)
    asyncio.run(body())
