"""A run that ends leaves no approval pending: nothing is left to decide once its run is over.

A hosted run recovered after a daemon restart can leave an approval the restart left unanswered and the regenerated
request never bound to (it asked for something else). When that run ends through the CLI's result, the approval is
cancelled with it, so the next run of the session does not start out parked on it."""
from __future__ import annotations

import asyncio

from test_daemon import wait_status
from test_phase8 import _claude_manager


async def _wait_made(made, timeout=10.0):
    for _ in range(int(timeout / 0.02)):
        if made:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the CLI was never started")


def test_a_recovered_hosted_run_that_ends_cancels_the_approval_it_never_bound(tmp_path):
    async def body():
        m1, _, state = _claude_manager(tmp_path, "ask")
        await m1.start()
        sid = m1.create("run it", backend="claude")["id"]
        await wait_status(m1, sid, "waiting_approval")
        aid = m1.db.sessions.pending_approvals(sid)[0]["id"]
        await m1.stop()
        m1.db.close()

        # After the restart the CLI asks for something else (a read the policy allows), so the recorded approval is
        # never rebound, and the run ends through the CLI's result.
        m2, made, _ = _claude_manager(tmp_path, "allow", state=state)
        await m2.start()
        try:
            await _wait_made(made)
            s = await wait_status(m2, sid, "done")
            assert s["answer"] == "allow"
            assert m2.db.sessions.pending_approvals(sid) == []
            assert m2.db.sessions.get_approval(aid)["status"] == "cancelled"
            # The next run starts clean: it is not reported as waiting on the old run's approval.
            seen = len(m2.db.sessions.events(sid))
            await m2.send(sid, "and again")
            s = await wait_status(m2, sid, "done")
            assert s["stop_reason"] == "final_message"
            statuses = [e["data"].get("status") for e in m2.db.sessions.events(sid)[seen:] if e["type"] == "status"]
            assert "waiting_approval" not in statuses, statuses
        finally:
            await m2.stop()
    asyncio.run(body())
