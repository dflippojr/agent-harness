"""A Mac that falls asleep (#1365) beside a workspace that the agent left on another branch (#1362).

What the Mac does late, a save or a Merge or Push, happens when it wakes, and the workspace can be on another branch by then.
It still publishes the session's own branch or nothing."""
from __future__ import annotations

import asyncio

import pytest

from harness.llm import Completion
from harness.manager import HarnessError
from host_git import needs_host_git
from test_daemon import call, events
from test_mac_review_branch import go_to, refs, words
from test_phase3 import sh
from test_phase4 import needs_bash
from test_sleeping_mac import World, play, quick  # noqa: F401 - a fixture

pytestmark = [needs_bash, needs_host_git]

OWN = Completion(tool_calls=[call("run_shell", 0, command="echo 1 > own.py && git add -A && git commit -q -m own")])
DONE = Completion(content="done")


def workspace(w: World, sid: str):
    return w.tmp_path / "mac-workspaces" / sid


async def refused(w: World, sid: str, action: str, review) -> None:
    with pytest.raises(HarnessError) as error:
        await w.soon(review)
    assert (error.value.status, str(error.value)) == (409, words(action, f"agent/{sid}"))
    assert w.m.db.sessions.get_session(sid)["review"] == ""


@pytest.mark.parametrize("restart", [False, True], ids=["same-server", "restarted-server"])
@pytest.mark.parametrize("who", ["the Mac's return", "a review"])
def test_a_late_save_is_of_the_sessions_own_commit_and_merge_is_refused(tmp_path, who, restart):
    async def body(w):
        base = refs(w.src)
        w.mac.sleep_at("save_branch", "before")
        sid = w.start()
        await w.asleep()
        await w.ended(sid)
        assert refs(w.src) == base
        ws, branch = workspace(w, sid), f"agent/{sid}"
        own = sh(ws, "rev-parse", branch)
        go_to(ws, "trial", "HEAD~1")
        if restart:
            await w.restart_the_server()
        if who == "a review":
            w.m.target_back = w.m.hub.on_change = lambda *_: None       # the review itself asks for the save
        w.mac.wake()
        await w.online()
        if who != "a review":
            await w.until(lambda: events(w.m, sid, "branch_saved"))
        await refused(w, sid, "merge", w.m.review(sid, "merge"))
        assert refs(w.src).splitlines() == sorted([f"refs/heads/{branch} {own}", *base.splitlines()])
        assert [e["saved"] for e in events(w.m, sid, "branch_saved")] == [own[:12]]
        assert w.mac.ops("save_branch", "merge") == ["save_branch"]
        sh(ws, "checkout", "-q", branch)
        assert (await w.soon(w.m.review(sid, "merge")))["review"] == "merged"
        files = sh(w.src, "ls-tree", "-r", "--name-only", "main").split()
        assert "own.py" in files and "trial.py" not in files
    play(tmp_path, body, work=[OWN, DONE])


@pytest.mark.parametrize("when", ["before", "unheard"])
@pytest.mark.parametrize("action", ["merge", "push"])
def test_a_review_that_the_mac_slept_through_looks_at_the_branch_when_it_wakes(tmp_path, action, when):
    """The scan is over when the Mac falls asleep, and the workspace is on another branch when it wakes."""
    async def body(w):
        if action == "push":
            w.cfg.projects["mac"].repo = w.src.as_uri()
        sid = w.start()
        await w.ended(sid)
        before, ws = refs(w.src), workspace(w, sid)
        w.mac.sleep_at(action, when)
        review = asyncio.ensure_future(w.m.review(sid, action))
        await w.asleep()
        go_to(ws, "trial", "HEAD~1")
        w.mac.wake()
        await refused(w, sid, action, review)
        assert refs(w.src) == before and w.mac.ops(action) == [action]
        sh(ws, "checkout", "-q", f"agent/{sid}")
        assert (await w.soon(w.m.review(sid, action)))["review"] == ("merged" if action == "merge" else "pushed")
    play(tmp_path, body, work=[OWN, DONE])
