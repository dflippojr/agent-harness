"""An App's answer that the Server accepted is what the agent gets, and one that comes too late is refused (#1380).

Also at the time limit of the call, and when the run is cut off before the agent has the answer."""
from __future__ import annotations

import asyncio
import dataclasses
from contextlib import asynccontextmanager

import pytest

from harness.apps import AppTool
from harness.fileops import ToolError
from harness.llm import Completion
from harness.manager import Manager
from harness.policy import TOOLS_ONLY
from harness.taint import context_banner
from test_app_calls_close import (ORDER, PLACE, _calls, _hold_the_gpu, _told, hosted, parks_at_once,  # noqa: F401
                                  shop)
from test_daemon import Script, call, events, make_cfg, wait_status
from waits import scaled

ONCE = [Completion(tool_calls=[PLACE]), Completion(content="ok")]
SHORT = {**ORDER, "timeout_seconds": 0.3}
TIME_IS_OVER = "the app didn't return a result for order within 0.3 s"
ANSWERS = pytest.mark.parametrize(("ok", "output", "gets"), [(True, "ordered", "ordered"),
                                                             (False, "sold out", "Error: sold out")],
                                  ids=["done", "an error"])


def _at_the_closing_write(m: Manager, monkeypatch, *, before=None, after=None) -> list:
    """Run `before` right before the write that closes a call at its time limit, or `after` right after it, once. What
    that returned."""
    store_type, said = type(m.db.web.sessions), []
    real = store_type.finish_app_tool_call

    def finish(self, sid, call_id, status, output, ok):
        if status != "expired" or said:
            return real(self, sid, call_id, status, output, ok)
        said.append(None)
        if before is not None:
            said[0] = before(sid, call_id)
        closed = real(self, sid, call_id, status, output, ok)
        if after is not None:
            said[0] = after(sid, call_id)
        return closed
    monkeypatch.setattr(store_type, "finish_app_tool_call", finish)
    return said


@asynccontextmanager
async def _asking(backend: str, tmp_path, cli: Manager):
    """A session on `backend` whose agent calls the App's tool, which has a short time limit: its Manager, its id, and
    what gets the agent's result."""
    if backend == "local":
        async with shop(tmp_path / "local", ONCE) as app:
            m, sid = app.m, app.order()
            m.db.sessions.update_session(sid, app_tools=[SHORT])  # below what an App may ask for; the run hasn't begun

            async def result() -> str:
                await wait_status(m, sid, "done")
                [told] = _told(m, sid)
                return told
            yield m, sid, result
        return
    cli.db.sessions.update_session("s1", app_tools=[SHORT])
    cli.runner._grant_mcp("s1", "mcp__harness__order", {"n": 1}, "c1")
    asking = asyncio.create_task(cli.runner.mcp_call("s1", "order", {"n": 1}, "c1"))

    async def text() -> str:
        return (await asyncio.wait_for(asking, scaled(20)))[0]
    yield cli, "s1", text


@pytest.mark.parametrize("backend", ["local", "claude"])
@ANSWERS
@pytest.mark.parametrize("moment", ["before the limit", "at the closing write", "after the closing write"])
def test_an_answer_reaches_the_agent_or_is_refused(tmp_path, monkeypatch, hosted, backend, ok, output, gets, moment):  # noqa: F811
    """At the closing write: the answer is stored once the time is over, right before the write that closes the call."""
    async def body():
        async with _asking(backend, tmp_path, hosted) as (m, sid, result):
            def answer(sid, call_id):
                return m.app_tools.submit(sid, call_id, output, ok)
            if moment == "before the limit":
                async with asyncio.timeout(scaled(20)):
                    while not _calls(m, sid):
                        await asyncio.sleep(0.005)
                said = [answer(sid, _calls(m, sid)[0][0])]
            elif moment == "at the closing write":
                said = _at_the_closing_write(m, monkeypatch, before=answer)
            else:
                said = _at_the_closing_write(m, monkeypatch, after=answer)
            got = await result()
            [(_, state)] = _calls(m, sid)
            if moment == "after the closing write":
                assert (said, state, got) == ([False], "expired", f"Error: {TIME_IS_OVER}")
            else:
                assert (said, state, got) == ([True], "done", gets)
    asyncio.run(body())


@pytest.mark.parametrize("moment", ["while it waits", "at the closing write"])
def test_a_call_that_closed_with_its_run_is_not_taken_for_answered(hosted, monkeypatch, moment):  # noqa: F811
    """A hosted CLI's call can still wait when its run has ended: nobody answered it, and the App didn't fail."""
    m = hosted

    def end_run(*_):
        m.runner.set_status("s1", "cancelled")

    async def body():
        m.db.sessions.update_session("s1", app_tools=[SHORT])
        if moment == "at the closing write":
            _at_the_closing_write(m, monkeypatch, before=end_run)
        asking = asyncio.create_task(m.app_tools.call(m.db.sessions.get_session("s1"), "c1", "order", {"n": 1}))
        await asyncio.sleep(0)
        if moment == "while it waits":
            end_run()
            m.app_tools._events["s1:c1"].set()
        with pytest.raises(ToolError, match="before the app returned a result|the app didn't return a result"):
            await asyncio.wait_for(asking, scaled(20))
        assert _calls(m, "s1") == [("c1", "expired")] and events(m, "s1", "app_tool_result") == []
    asyncio.run(body())


# An answer that the agent didn't have yet when its run was cut off, on the local model

def _seen(m: Manager, sid: str) -> tuple:
    return _told(m, sid), _calls(m, sid), [(e["ok"], e["output"]) for e in events(m, sid, "tool_result")]


@ANSWERS
@pytest.mark.parametrize("cut", ["a cancel", "a restart", "a cancel after a restart"])
def test_an_accepted_answer_is_what_the_agent_sees_once_its_run_was_cut_off(tmp_path, cut, ok, output, gets):
    """The App had its 200 and the run waited for the GPU again."""
    async def body():
        async with shop(tmp_path, ONCE) as app:
            m, sid = app.m, await app.start()
            asked, _ = _hold_the_gpu(m)
            assert m.app_tools.submit(sid, PLACE["id"], output, ok)
            await asyncio.wait_for(asked.wait(), scaled(20))
            if cut == "a cancel":
                await m.cancel(sid)
                seen = _seen(m, sid)
        if cut != "a cancel":
            m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="unused"), Completion(content="done")]))
            asked, free = _hold_the_gpu(m)
            await m.start()
            try:
                await asyncio.wait_for(asked.wait(), scaled(20))
                if cut == "a restart":
                    free.set()
                    await wait_status(m, sid, "done")
                else:
                    await m.cancel(sid)
                seen = _seen(m, sid)
            finally:
                await m.stop()
                m.db.close()
        assert seen == ([gets], [(PLACE["id"], "done")], [(ok, gets)])
    asyncio.run(body())


def test_a_long_answer_is_cut_for_the_agent_as_any_other_result_is(tmp_path):
    async def body():
        async with shop(tmp_path, ONCE) as app:
            m, sid = app.m, await app.start()
            asked, _ = _hold_the_gpu(m)
            assert m.app_tools.submit(sid, PLACE["id"], "x" * 200_000, True)
            await asyncio.wait_for(asked.wait(), scaled(20))
            await m.cancel(sid)
            [told] = _told(m, sid)
            [result] = events(m, sid, "tool_result")
            assert told.startswith("xxx") and len(told) < 100_000 and "read_artifact" in told
            assert m.db.sessions.full_artifact(sid, result["artifact_id"]) == "x" * 200_000
    asyncio.run(body())


# Long answers to three calls of one reply, which share what the window has for the results of a turn
THREE = [Completion(tool_calls=[call("order", i, n=i) for i in range(3)]), Completion(content="ok")]
WINDOW = 8192
LONG = "x" * 200_000
ANSWER_TO = [LONG[:3000], LONG, LONG]  # after the first one there is room left, but less than a whole turn's


def _small(m: Manager) -> Manager:
    m.cfg.models["fake"] = dataclasses.replace(m.cfg.models["fake"], context_tokens=WINDOW)
    return m


async def _answer(m: Manager, sid: str, number: int, ok: bool) -> None:
    """The App's answer to the call with this number, once the run waits for it."""
    async with asyncio.timeout(scaled(20)):
        while [state for _, state in _calls(m, sid)] != ["done"] * number + ["pending"] \
                or m.db.sessions.get_session(sid)["status"] != "waiting_app":
            await asyncio.sleep(0.005)
    assert m.app_tools.submit(sid, _calls(m, sid)[number][0], ANSWER_TO[number], ok)


def _results(m: Manager, sid: str) -> list[dict]:
    return [{key: value for key, value in e.items() if key != "seconds"} for e in events(m, sid, "tool_result")]


@pytest.mark.parametrize("cut", ["a cancel", "a restart"])
@pytest.mark.parametrize("ok", [True, False], ids=["done", "an error"])
def test_a_long_answer_takes_no_more_room_when_its_run_was_cut_off(tmp_path, ok, cut):
    """The second of three calls is cut off once the App has its 200. Each result is the one of a run that wasn't."""
    async def body():
        async with shop(tmp_path / "whole", THREE) as app:
            m, sid = _small(app.m), app.order()
            for number in range(3):
                await _answer(m, sid, number, ok)
            await wait_status(m, sid, "done")
            whole = _results(m, sid)
        async with shop(tmp_path / "cut", THREE) as app:
            m, sid = _small(app.m), app.order()
            await _answer(m, sid, 0, ok)
            async with asyncio.timeout(scaled(20)):
                while len(_calls(m, sid)) < 2 or m.db.sessions.get_session(sid)["status"] != "waiting_app":
                    await asyncio.sleep(0.005)
            asked, _ = _hold_the_gpu(m)
            await _answer(m, sid, 1, ok)
            await asyncio.wait_for(asked.wait(), scaled(20))
            if cut == "a cancel":
                await m.cancel(sid)
                got = _results(m, sid)
                assert [len(text) for text in _told(m, sid)[:2]] == [len(result["output"]) for result in whole[:2]]
        if cut == "a restart":
            m = _small(Manager(make_cfg(tmp_path / "cut"), chat=Script(THREE)))
            await m.start()
            try:
                await _answer(m, sid, 2, ok)
                await wait_status(m, sid, "done")
                got = _results(m, sid)
            finally:
                await m.stop()
                m.db.close()
        assert [len(result["output"]) for result in got[:2]] == [len(result["output"]) for result in whole[:2]]
        assert got[:2] == whole[:2]
        if cut == "a restart":
            assert got[2] == whole[2]
        else:
            assert got[2]["output"] == "Not run: the user cancelled the task."
    asyncio.run(body())


def test_a_long_answer_is_cut_short_where_the_model_is_gone(tmp_path):
    """Nothing says how much fits then, and the run has to end all the same."""
    async def body():
        async with shop(tmp_path, ONCE) as app:
            m, sid = app.m, await app.start()
            asked, _ = _hold_the_gpu(m)
            assert m.app_tools.submit(sid, PLACE["id"], LONG, False)
            await asyncio.wait_for(asked.wait(), scaled(20))
            model = m.cfg.models.pop("fake")
            try:
                await m.cancel(sid)
                [told] = _told(m, sid)
                assert m.db.sessions.get_session(sid)["status"] == "cancelled"
            finally:
                m.cfg.models["fake"] = model
            assert told.startswith("Error: xxx") and len(told) < 2_500
    asyncio.run(body())


def test_an_answer_under_the_name_of_a_tool_with_a_banner_opens_with_it(tmp_path):
    """An App may give its tool the name of an add-on module's that isn't installed."""
    async def body():
        named = Completion(tool_calls=[call("session_read", 0, n=1)])
        async with shop(tmp_path, [named, Completion(content="ok")]) as app:
            m, sid = app.m, app.order()
            m.db.sessions.update_session(sid, app_tools=[{**ORDER, "name": "session_read"}])
            await wait_status(m, sid, "waiting_app")
            asked, _ = _hold_the_gpu(m)
            assert m.app_tools.submit(sid, "c0-session_read", "what it said", True)
            await asyncio.wait_for(asked.wait(), scaled(20))
            await m.cancel(sid)
            [result] = events(m, sid, "tool_result")
            assert result["output"] == "what it said"
            assert _told(m, sid) == [context_banner("session_read") + "what it said"]
    asyncio.run(body())


def test_the_result_of_a_cut_off_call_says_how_long_the_app_took(tmp_path):
    async def body():
        async with shop(tmp_path, ONCE) as app:
            m, sid = app.m, await app.start()
            asked, _ = _hold_the_gpu(m)
            store = m.db.for_session(sid)
            store.write(lambda: store.conn.execute("UPDATE app_tool_calls SET created_at = created_at - 30"))
            assert m.app_tools.submit(sid, PLACE["id"], "ordered", True)
            await asyncio.wait_for(asked.wait(), scaled(20))
            await m.cancel(sid)
            [result] = events(m, sid, "tool_result")
            assert 30 <= result["seconds"] < 30 + scaled(20)
    asyncio.run(body())


def test_an_answer_of_an_app_only_session_still_marks_it_as_read_from_outside(tmp_path):
    async def body():
        async with shop(tmp_path, ONCE) as app:
            m = app.m
            sid = m.create("order it", app=app.key, app_tools=[AppTool(**ORDER)], kind=TOOLS_ONLY)["id"]
            await wait_status(m, sid, "waiting_app")
            asked, _ = _hold_the_gpu(m)
            assert m.app_tools.submit(sid, PLACE["id"], "ordered", True)
            await asyncio.wait_for(asked.wait(), scaled(20))
            await m.cancel(sid)
            assert _told(m, sid) == ["ordered"]
            assert [t["kind"] for t in m.db.sessions.get_session(sid)["taint"]] == ["app_tool"]
    asyncio.run(body())
