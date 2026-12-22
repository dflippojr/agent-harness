"""An approval decides one call of one run of one session.

A model can repeat a tool call id, tool and arguments in a later run of the same session (native ids come from the
model; a hosted CLI's tool_use id can repeat too). The decision made in the earlier run does not authorize it: the
later run asks again."""
from __future__ import annotations

import asyncio

from harness.llm import Completion
from harness.manager import Manager
from test_daemon import Script, call, make_cfg, wait_status

RULES = [{"tool": "list_files", "action": "ask", "reason": "test"}]


def test_a_decision_made_in_one_run_does_not_authorize_the_same_call_in_the_next(tmp_path):
    steps = [Completion(tool_calls=[call("list_files", 0, path=".")]), Completion(content="first done"),
             Completion(tool_calls=[call("list_files", 0, path=".")]), Completion(content="second done")]
    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script(steps))

    async def body():
        await m.start()
        try:
            sid = m.create("look around", project="guarded")["id"]
            await wait_status(m, sid, "waiting_approval")
            [first] = m.db.sessions.pending_approvals(sid)
            m.decide(sid, first["id"], approve=True)
            await wait_status(m, sid, "done")
            # The next run repeats the call exactly: same id, tool and arguments.
            await m.send(sid, "look again")
            s = await wait_status(m, sid, "waiting_approval", timeout=10)
            assert s["status"] == "waiting_approval"
            pending = m.db.sessions.pending_approvals(sid)
            assert [a["tool_call_id"] for a in pending] == ["c0-list_files"]
            assert pending[0]["id"] != first["id"]
        finally:
            await m.stop()
    asyncio.run(body())


def test_an_approval_is_found_only_in_the_run_and_session_that_asked_it(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    try:
        sid = m.create("x", project="scratch")["id"]
        other = m.create("y", project="scratch")["id"]
        args = {"path": "."}
        m.db.sessions.insert_approval({"id": "a-1", "session_id": sid, "tool_call_id": "c1", "tool": "list_files",
                                       "args": args, "reason": "asks", "status": "approved"})
        assert m.db.sessions.approval_for_exact_call(sid, "c1", "list_files", args)["id"] == "a-1"
        assert m.db.sessions.approval_for_exact_call(other, "c1", "list_files", args) is None
        # A new run of the same session: the earlier run's approval is no longer this run's.
        s = m.db.sessions.get_session(sid)
        m.db.sessions.update_session(sid, run={**s["run"], "run_id": "a-later-run"})
        assert m.db.sessions.approval_for_exact_call(sid, "c1", "list_files", args) is None
    finally:
        m.db.close()


def test_a_run_saved_before_runs_had_ids_gets_one_and_no_old_decision_authorizes_it(tmp_path):
    """After an upgrade, a run recovered from before runs had ids gets an id of its own; decisions recorded before
    then (they have no run) authorize no call in it, so the same call is asked again."""
    first = Manager(make_cfg(tmp_path, rules=RULES))
    first._spawn = lambda *_args, **_kwargs: None
    sid = first.create("look around", project="guarded")["id"]
    s = first.db.sessions.get_session(sid)
    legacy = {k: v for k, v in s["run"].items() if k != "run_id"}
    first.db.sessions.update_session(sid, status="running", run=legacy)
    # A decision from an earlier run of the same session, recorded before approvals had a run.
    first.db.sessions.insert_approval({"id": "a-old", "session_id": sid, "tool_call_id": "c0-list_files",
                                       "tool": "list_files", "args": {"path": "."}, "reason": "asks",
                                       "status": "approved"})
    assert first.db.sessions.get_approval("a-old")["run_id"] == ""
    first.db.close()

    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script([Completion(tool_calls=[call("list_files", 0, path=".")]),
                                                              Completion(content="done")]))

    async def body():
        await m.start()
        try:
            s = await wait_status(m, sid, "waiting_approval", timeout=10)
            assert s["run"].get("run_id"), "the recovered run has no id of its own"
            [pending] = m.db.sessions.pending_approvals(sid)
            assert pending["id"] != "a-old" and pending["tool_call_id"] == "c0-list_files"
        finally:
            await m.stop()
    asyncio.run(body())


def test_an_approval_without_a_run_matches_no_run(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    try:
        sid = m.create("x", project="scratch")["id"]
        s = m.db.sessions.get_session(sid)
        m.db.sessions.update_session(sid, run={k: v for k, v in s["run"].items() if k != "run_id"})
        m.db.sessions.insert_approval({"id": "a-1", "session_id": sid, "tool_call_id": "c1", "tool": "list_files",
                                       "args": {"path": "."}, "reason": "asks", "status": "approved"})
        assert m.db.sessions.approval_for_exact_call(sid, "c1", "list_files", {"path": "."}) is None
    finally:
        m.db.close()
