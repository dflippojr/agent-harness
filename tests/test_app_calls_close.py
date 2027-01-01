"""A call of an App's tool closes when its run ends (#1363): it leaves the list of open calls, and a late result gets 409.

A run that goes on keeps its open call, unless the agent is told that the call was cut off: that closes it too."""
from __future__ import annotations

import asyncio
import contextlib
import socket
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

import harness.apps as apps_mod
from harness.api import create_app
from harness.apps import AppTool
from harness.backends.events import Result
from harness.config import BackendConfig
from harness.efficiency import seeds_failure
from harness.fileops import ToolError
from harness.llm import Completion
from harness.manager import Manager
from harness.runner import INTERRUPTED
from test_daemon import Script, call, events, make_cfg, wait_status
from waits import scaled

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))
import harness_client as sdk  # noqa: E402 - the SDK is one file outside the package

ORDER = {"name": "order", "description": "Place an order", "timeout_seconds": 600,
         "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}
PLACE = call("order", 0, n=1)
CANCELLED = "Cancelled by the user while running."
TWICE = [Completion(tool_calls=[PLACE])] * 2 + [Completion(content="ok")]


@pytest.fixture(autouse=True)
def parks_at_once(monkeypatch):
    monkeypatch.setattr(apps_mod, "HOLD_SLOT_SECONDS", 0.05)


def _calls(m: Manager, sid: str) -> list[tuple[str, str]]:
    return [(c["call_id"], c["status"]) for c in m.db.sessions.app_tool_calls(sid)]


def _told(m: Manager, sid: str) -> list[str]:
    """What the agent was told of each of its calls."""
    return [x["content"] for x in m.db.sessions.get_session(sid)["context"] if x["role"] == "tool"]


class Shop:
    """An App with a session of its own, over the HTTP API."""

    def __init__(self, m: Manager, client: httpx.AsyncClient, key: dict):
        self.m, self.client, self.key = m, client, key

    def order(self) -> str:
        return self.m.create("order it", app=self.key, app_tools=[AppTool(**ORDER)])["id"]

    async def start(self) -> str:
        """A session whose agent waits for the App's answer to its call, parked as `waiting_app`."""
        sid = self.order()
        await wait_status(self.m, sid, "waiting_app")
        return sid

    async def start_second(self) -> tuple[str, str]:
        """A session whose agent used one call id twice: the first call was answered, the second one is open. With the
        id that the App has for the second."""
        sid = await self.start()
        assert await self.answer(sid, PLACE["id"]) == 200
        async with asyncio.timeout(scaled(20)):
            while len(_calls(self.m, sid)) < 2:
                await asyncio.sleep(0.01)
        [(first, _), (second, state)] = _calls(self.m, sid)
        assert first == PLACE["id"] != second and state == "pending"
        return sid, second

    async def open_calls(self, sid: str) -> list[str]:
        answer = await self.client.get(f"/api/v1/sessions/{sid}/tool_calls")
        assert answer.status_code == 200, answer.text
        return [c["call_id"] for c in answer.json()]

    async def answer(self, sid: str, call_id: str) -> int:
        return (await self.client.post(f"/api/v1/sessions/{sid}/tool_calls/{call_id}",
                                       json={"output": "ordered"})).status_code


@asynccontextmanager
async def shop(tmp_path, steps):
    cfg = make_cfg(tmp_path)
    cfg.port = 1  # of the address in each request, which the Server compares with its own; nothing listens
    m = Manager(cfg, chat=Script(steps))
    app = create_app(m)
    app.state.manager = m  # the lifespan's part: the Manager is started and stopped here
    await m.start()
    try:
        key, token = m.db.credentials.create_api_key("shop", "sessions", kind="app")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:1",
                                     headers={"Authorization": f"Bearer {token}"}) as client:
            yield Shop(m, client, key)
    finally:
        await m.stop()
        m.db.close()


# The end of a run

@pytest.mark.parametrize("how", ["cancelled", "deadline", "failed"])
def test_an_open_call_closes_when_its_run_ends(tmp_path, how):
    async def body():
        async with shop(tmp_path, [Completion(tool_calls=[PLACE]), Completion(content="ok")]) as app:
            m = app.m
            if how == "failed":  # the run breaks as it parks: the App has the call, and nobody waits for it any more
                release, broken = m.scheduler.release, []

                def breaks_once(sid):
                    release(sid)
                    if not broken:
                        broken.append(sid)
                        raise RuntimeError("boom")
                m.scheduler.release = breaks_once
                sid = app.order()
            else:
                sid = await app.start()
                assert await app.open_calls(sid) == [PLACE["id"]]
            if how == "cancelled":
                await m.cancel(sid)
            elif how == "deadline":
                m.runner._stop_on_deadline(sid, m.tasks[sid], "budget_time")
            ended = await wait_status(m, sid, "cancelled", "done", "failed")
            assert ended["status"] == ("done" if how == "deadline" else how)
            assert await app.open_calls(sid) == []
            assert await app.answer(sid, PLACE["id"]) == 409
            assert _calls(m, sid) == [(PLACE["id"], "expired")]
            await m.send(sid, "don't order")
            await wait_status(m, sid, "done")
            assert await app.open_calls(sid) == []
            assert await app.answer(sid, PLACE["id"]) == 409
            assert events(m, sid, "app_tool_result") == []
    asyncio.run(body())


def _insert(m: Manager, sid: str, status: str, **fields) -> None:
    m.db.sessions.insert_session({"id": sid, "title": "t", "project": "scratch", "target": "tower", "model": "fake",
                                  "backend": "local", "status": status, "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "app_tools": [ORDER],
                                  "run": {"run_id": "r-" + sid, "started_at": time.time()}, **fields})


@pytest.fixture
def hosted(tmp_path):
    """A hosted session whose run goes on, as the store has it; no CLI runs."""
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5")
    m = Manager(cfg)
    _insert(m, "s1", "running", backend="claude")
    yield m
    m.db.close()


@pytest.mark.parametrize("result", [Result(answer="ok"), Result(answer="broke", is_error=True)], ids=["done", "failed"])
def test_an_open_call_closes_when_a_hosted_cli_ends_its_turn(hosted, result):
    m = hosted

    async def body():
        waiting = asyncio.create_task(m.app_tools.call(m.db.sessions.get_session("s1"), "c1", "order", {"n": 1}))
        await asyncio.sleep(0)  # up to its wait
        assert _calls(m, "s1") == [("c1", "pending")]
        m.runner._finish_cli_result("s1", result)
        assert _calls(m, "s1") == [("c1", "expired")]
        assert not m.app_tools.submit("s1", "c1", "ordered", True)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    asyncio.run(body())


def test_a_call_that_comes_after_the_end_of_its_run_does_not_reach_the_app(hosted):
    """A hosted CLI is stopped after its run's final status: what it still asks for belongs to no run."""
    m = hosted
    s = m.db.sessions.get_session("s1")
    m.runner._finish_cli_result("s1", Result(answer="ok"))

    async def body():
        async with asyncio.timeout(1):  # refused at once; before #1363 it waited for the App
            with pytest.raises(ToolError, match="the run has ended"):
                await m.app_tools.call(s, "c1", "order", {"n": 1})
    asyncio.run(body())
    assert _calls(m, "s1") == [] and events(m, "s1", "app_tool_call") == []


def test_a_cancel_that_commits_as_a_hosted_call_parks_stays(hosted, monkeypatch):
    """The call has waited long enough to park its run as `waiting_app`, and the cancel commits once it has looked at the
    run's status. Written over the cancel, `waiting_app` would have the next start of the Server go on with the run."""
    m, real, cancels = hosted, hosted.runner._hosted_status, []
    store = m.db.for_session("s1")

    async def body():
        m.runner._grant_mcp("s1", "mcp__harness__order", {"n": 1}, "c1", "", "")
        waiting = asyncio.create_task(m.runner.mcp_call("s1", "order", {"n": 1}, "c1"))
        async with asyncio.timeout(scaled(20)):
            while not (cancels and cancels[0].done()):
                await asyncio.sleep(0.01)
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting

    with ThreadPoolExecutor(1) as pool:
        def looked(sid):
            status = real(sid)
            if not cancels:
                cancels.append(pool.submit(m.db.sessions.update_session, sid, status="cancelled"))
                if not store.in_transaction():  # else the cancel's write has to wait for this one
                    cancels[0].result(scaled(20))
            return status
        monkeypatch.setattr(m.runner, "_hosted_status", looked)
        asyncio.run(body())
    assert m.db.sessions.get_session("s1")["status"] == "cancelled"
    assert _calls(m, "s1") == [("c1", "expired")]


# A result and a cancel at the same moment

class _Counted:
    """A session's store that runs `before(n)` ahead of the n-th write that the end of the run awaits."""

    def __init__(self, store, before):
        self._store, self._before, self._n = store, before, 0

    def __getattr__(self, name):
        return getattr(self._store, name)

    async def awrite(self, fn, *args, **kwargs):
        n, self._n = self._n, self._n + 1
        await self._before(n)
        return await self._store.awrite(fn, *args, **kwargs)


@pytest.mark.parametrize("at", range(4))
def test_a_result_between_two_writes_of_a_cancel_wins_or_loses_whole(tmp_path, monkeypatch, at):
    """The result comes just before the `at`-th write of the cancel. 200: the call is done, and the agent isn't told that
    the cancel stopped it. 409: the call is closed, and the agent is told so."""
    async def body():
        async with shop(tmp_path, [Completion(tool_calls=[PLACE]), Completion(content="ok")]) as app:
            m, answers = app.m, []
            sid = await app.start()

            async def before(n):
                if n == at:
                    answers.append(await app.answer(sid, PLACE["id"]))
            counted = _Counted(m.db.for_session(sid), before)
            monkeypatch.setattr(m.db, "for_session", lambda _sid: counted)
            await m.cancel(sid)
            assert m.db.sessions.get_session(sid)["status"] == "cancelled"
            assert answers == [200 if at == 0 else 409]
            [(_, state)], [told] = _calls(m, sid), _told(m, sid)
            if answers == [200]:
                assert state == "done" and "already answered" in told and told != CANCELLED
            else:
                assert (state, told) == ("expired", CANCELLED)
    asyncio.run(body())


def test_a_result_just_before_a_cancel_wins(tmp_path):
    """The App has its 200, and the cancel comes before the run has looked at the answer."""
    async def body():
        async with shop(tmp_path, [Completion(tool_calls=[PLACE]), Completion(content="ok")]) as app:
            sid = await app.start()
            assert app.m.app_tools.submit(sid, PLACE["id"], "ordered", True)
            await app.m.cancel(sid)  # nothing ran in between
            assert app.m.db.sessions.get_session(sid)["status"] == "cancelled"
            assert _calls(app.m, sid) == [(PLACE["id"], "done")]
            [told] = _told(app.m, sid)
            assert told != CANCELLED and "already answered" in told
            assert await app.answer(sid, PLACE["id"]) == 409  # a second answer, as ever
    asyncio.run(body())


def test_an_earlier_answer_is_not_taken_for_one_to_the_call_that_was_cut_off(tmp_path):
    async def body():
        async with shop(tmp_path, [Completion(tool_calls=[PLACE])] * 2 + [Completion(content="ok")]) as app:
            sid, second = await app.start_second()
            await app.m.cancel(sid)
            assert _calls(app.m, sid) == [(PLACE["id"], "done"), (second, "expired")]
            assert _told(app.m, sid) == ["ordered", CANCELLED]
            assert await app.answer(sid, second) == 409
    asyncio.run(body())


def test_a_clock_that_went_back_does_not_make_an_earlier_answer_the_one_to_the_call_that_was_cut_off(tmp_path):
    async def body():
        async with shop(tmp_path, TWICE) as app:
            sid, second = await app.start_second()
            _made_at(app.m, sid, PLACE["id"], time.time() + 3600)
            await app.m.cancel(sid)
            assert await app.answer(sid, second) == 409
            assert _told(app.m, sid) == ["ordered", CANCELLED]
    asyncio.run(body())


def test_a_call_that_could_not_be_written_is_not_called_answered(tmp_path, monkeypatch):
    """The agent's second call fails as it is written, so the App never gets it. The answer to the first isn't its."""
    async def body():
        async with shop(tmp_path, TWICE) as app:
            store_type = type(app.m.db.web.sessions)
            real, made = store_type.insert_app_tool_call, []

            def second_fails(self, *args):
                made.append(args)
                if len(made) == 2:
                    raise sqlite3.OperationalError("database or disk is full")
                return real(self, *args)
            monkeypatch.setattr(store_type, "insert_app_tool_call", second_fails)
            sid = await app.start()
            assert await app.answer(sid, PLACE["id"]) == 200
            await wait_status(app.m, sid, "failed")
            assert _calls(app.m, sid) == [(PLACE["id"], "done")]
            first, second = _told(app.m, sid)
            assert first == "ordered" and "already answered" not in second
    asyncio.run(body())


@pytest.mark.parametrize("at", [0, 1, None])
def test_a_hosted_call_closes_in_the_write_that_ends_its_run_and_not_before(hosted, monkeypatch, at):
    """The CLI would go on with the same call if the Server stopped before that write. Nothing tells its agent how the
    call ended, so there is nothing that could contradict the App's answer."""
    m, answers = hosted, []
    m.db.sessions.insert_app_tool_call("s1", "c1", "order", {"n": 1})

    async def before(n):
        assert _calls(m, "s1") == [("c1", "done" if answers else "pending")]
        if n == at:
            answers.append(m.app_tools.submit("s1", "c1", "ordered", True))
    counted = _Counted(m.db.for_session("s1"), before)
    monkeypatch.setattr(m.db, "for_session", lambda _sid: counted)
    asyncio.run(m.runner._record_cancel("s1"))
    assert m.db.sessions.get_session("s1")["status"] == "cancelled" and _told(m, "s1") == []
    if at is None:
        assert _calls(m, "s1") == [("c1", "expired")] and not m.app_tools.submit("s1", "c1", "ordered", True)
    else:
        assert answers == [True] and _calls(m, "s1") == [("c1", "done")]


# A restart of the Server

@pytest.mark.parametrize("at_the_start", [True, False])
def test_a_restart_that_tells_the_agent_of_the_cut_off_call_closes_it(tmp_path, monkeypatch, at_the_start):
    """Also where the App has the call under another id than the agent, which had used that id before; and where the start
    could not close it."""
    seen = {}

    async def body():
        async with shop(tmp_path, [Completion(tool_calls=[PLACE])] * 2) as app:
            sid, second = await app.start_second()

        def after_the_restart(messages):
            """The run goes on: the model is asked again, and the call is closed by then."""
            seen["told"] = messages[-1]["content"]
            seen["calls"] = _calls(m, sid)
            seen["accepted"] = m.app_tools.submit(sid, second, "ordered", True)
            return Completion(content="done")
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="unused")] * 2 + [after_the_restart]))
        assert _calls(m, sid)[1] == (second, "pending")
        if not at_the_start:
            monkeypatch.setattr(m.db, "close_left_app_tool_calls", lambda *_args: None)
        await m.start()
        try:
            await wait_status(m, sid, "done")
            assert seen == {"told": INTERRUPTED, "calls": [(PLACE["id"], "done"), (second, "expired")],
                            "accepted": False}
        finally:
            await m.stop()
            m.db.close()
    asyncio.run(body())


def _hold_the_gpu(m: Manager) -> tuple[asyncio.Event, asyncio.Event]:
    """No run of `m` gets the GPU until the second event is set; the first one is, once a run waits for it."""
    asked, free, real = asyncio.Event(), asyncio.Event(), m.scheduler.acquire

    async def acquire(*args, **kwargs):
        asked.set()
        await free.wait()
        return await real(*args, **kwargs)
    m.scheduler.acquire = acquire
    return asked, free


@pytest.mark.parametrize("then", ["goes on", "cancelled"])
def test_a_local_run_that_waits_to_go_on_after_a_restart_has_no_open_call(tmp_path, then):
    """The harness's own loop never goes back into the call, so an answer would reach nobody, however long the run waits."""
    async def body():
        async with shop(tmp_path, TWICE) as app:
            sid = await app.start()
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="unused"), Completion(content="done")]))
        asked, free = _hold_the_gpu(m)
        await m.start()
        try:
            await asyncio.wait_for(asked.wait(), scaled(20))
            assert _calls(m, sid) == [(PLACE["id"], "expired")] and _told(m, sid) == []
            assert not m.app_tools.submit(sid, PLACE["id"], "ordered", True)
            if then == "cancelled":
                await m.cancel(sid)
                assert _told(m, sid) == [CANCELLED]
            else:
                free.set()
                await wait_status(m, sid, "done")
                assert _told(m, sid) == [INTERRUPTED]
            assert _calls(m, sid) == [(PLACE["id"], "expired")]
        finally:
            await m.stop()
            m.db.close()
    asyncio.run(body())


@pytest.mark.parametrize("then", ["goes on", "cancelled"])
def test_an_answer_that_a_restart_kept_from_the_agent_is_told(tmp_path, then):
    """The App had its 200 and the run waited for the GPU again when the Server stopped."""
    async def body():
        async with shop(tmp_path, TWICE) as app:
            sid = await app.start()
            asked, _ = _hold_the_gpu(app.m)
            assert await app.answer(sid, PLACE["id"]) == 200
            await asyncio.wait_for(asked.wait(), scaled(20))
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="unused"), Completion(content="done")]))
        asked, free = _hold_the_gpu(m)
        await m.start()
        try:
            await asyncio.wait_for(asked.wait(), scaled(20))
            if then == "cancelled":
                await m.cancel(sid)
            else:
                free.set()
                await wait_status(m, sid, "done")
            [told] = _told(m, sid)
            assert "already answered" in told and _calls(m, sid) == [(PLACE["id"], "done")]
            assert not seeds_failure({"ok": False, "output": told}, None)  # cut off, like INTERRUPTED: no failed try
        finally:
            await m.stop()
            m.db.close()
    asyncio.run(body())


def test_a_look_at_an_app_again_leaves_the_calls_of_its_running_sessions_open(tmp_path):
    """Once the Server runs, an App's sessions that could not go on are taken up later. Its others run meanwhile."""
    async def body():
        async with shop(tmp_path, TWICE) as app:
            m, sid = app.m, await app.start()
            _insert(m, "s-late", "waiting_app", app_id=app.key["id"])
            _left_open(m, "s-late", "c1", time.time() + 60)
            m.not_resumed["s-late"] = "could not be read"
            m._spawn = lambda *_args, **_kwargs: None
            await m.read_unread_apps()
            assert m.not_resumed == {} and _calls(m, "s-late") == [("c1", "expired")]
            assert await app.open_calls(sid) == [PLACE["id"]]
            assert await app.answer(sid, PLACE["id"]) == 200
    asyncio.run(body())


# Calls that were left open before this change

def _made_at(m: Manager, sid: str, call_id: str, made: float) -> None:
    store = m.db.for_session(sid)
    store.write(lambda: store.conn.execute("UPDATE app_tool_calls SET created_at = ? WHERE session_id = ? AND call_id = ?",
                                           (made, sid, call_id)))


def _left_open(m: Manager, sid: str, call_id: str, made: float) -> None:
    m.db.sessions.insert_app_tool_call(sid, call_id, "order", {"n": 1})
    _made_at(m, sid, call_id, made)


@pytest.mark.parametrize("whose", ["web", "app"])
def test_the_start_closes_what_earlier_runs_left_open_and_nothing_else(tmp_path, monkeypatch, whose):
    cfg, now = make_cfg(tmp_path), time.time()

    async def body():
        m = Manager(cfg)
        app_id = m.db.credentials.create_api_key("shop", "sessions", kind="app")[0]["id"] if whose == "app" else ""
        for status in ("done", "failed", "cancelled"):
            _insert(m, "s-" + status, status, app_id=app_id)
            _left_open(m, "s-" + status, "c1", now + 1)
        for backend in ("local", "claude"):  # a run that goes on after the restart, and a call of the run before it
            _insert(m, "s-" + backend, "waiting_app", app_id=app_id, backend=backend)
            _left_open(m, "s-" + backend, "old", now - 60)
            _left_open(m, "s-" + backend, "live", now + 60)
            _insert(m, "s-nostart-" + backend, "waiting_app", app_id=app_id, backend=backend, run={})
            _left_open(m, "s-nostart-" + backend, "c1", now - 60)  # nothing says when its run began
        m.db.close()

        m = Manager(cfg)
        monkeypatch.setattr(m, "_spawn", lambda *_args, **_kwargs: None)  # as if each run still waited for its turn
        await m.start()
        try:
            for status in ("done", "failed", "cancelled"):
                assert _calls(m, "s-" + status) == [("c1", "expired")]
            for backend, own in (("local", "expired"), ("claude", "pending")):  # only a hosted CLI goes back into its call
                assert _calls(m, "s-" + backend) == [("old", "expired"), ("live", own)]
                assert _calls(m, "s-nostart-" + backend) == [("c1", own)]
        finally:
            await m.stop()
            m.db.close()
    asyncio.run(body())


def test_one_apps_calls_that_cannot_be_closed_hold_up_neither_the_start_nor_the_others(tmp_path):
    cfg = make_cfg(tmp_path)

    async def body():
        m = Manager(cfg)
        first, other = sorted(m.db.credentials.create_api_key(name, "sessions", kind="app")[0]["id"]
                              for name in ("one", "two"))
        for app_id in (first, other):
            _insert(m, "s-" + app_id, "done", app_id=app_id)
            _left_open(m, "s-" + app_id, "c1", time.time())
        store = m.db.for_app(first)
        store.write(lambda: store.conn.execute("CREATE TRIGGER stuck BEFORE UPDATE ON app_tool_calls "
                                               "BEGIN SELECT RAISE(ABORT, 'stuck'); END"))
        m.db.close()
        m = Manager(cfg)
        await m.start()
        try:
            assert _calls(m, "s-" + first) == [("c1", "pending")]
            assert _calls(m, "s-" + other) == [("c1", "expired")]
        finally:
            await m.stop()
            m.db.close()
    asyncio.run(body())


def test_an_app_whose_store_is_read_after_the_start_has_its_left_calls_closed_then(tmp_path):
    async def body():
        m = Manager(make_cfg(tmp_path))
        ids = [m.db.credentials.create_api_key(name, "sessions", kind="app")[0]["id"] for name in ("one", "two")]
        await m.start()
        try:
            for app_id in ids:
                _insert(m, "s-" + app_id, "done", app_id=app_id)
                _left_open(m, "s-" + app_id, "c1", time.time())
            m.db.read_late.add(ids[0])
            await m.read_unread_apps()
            assert [_calls(m, "s-" + app_id) for app_id in ids] == [[("c1", "expired")], [("c1", "pending")]]
        finally:
            await m.stop()
            m.db.close()
    asyncio.run(body())


# The SDK

class _Model:
    """Orders in the first run. In the next one it answers only once `go` is set."""

    def __init__(self):
        self.go, self.asked = asyncio.Event(), asyncio.Event()

    async def __call__(self, _model, messages, *_args, **_kwargs):
        if not any(x["role"] == "assistant" for x in messages):
            return Completion(tool_calls=[PLACE])
        self.asked.set()
        await asyncio.wait_for(self.go.wait(), scaled(60))
        return Completion(content="nothing ordered")


def test_an_sdk_app_that_attaches_after_a_cancel_does_not_run_the_cancelled_call(tmp_path):
    import uvicorn
    ordered = []

    @sdk.tool("Place an order", n={"type": "integer"})
    def order(n):
        ordered.append(n)
        return "ordered"

    async def body():
        model, loop = _Model(), asyncio.get_running_loop()
        cfg, listener = make_cfg(tmp_path), socket.create_server(("127.0.0.1", 0))
        cfg.port = listener.getsockname()[1]
        m = Manager(cfg, chat=model)
        token = m.db.credentials.create_api_key("shop", "sessions", kind="app")[1]
        server = uvicorn.Server(uvicorn.Config(create_app(m), log_level="warning", timeout_graceful_shutdown=1))
        serving = asyncio.create_task(server.serve([listener]))

        class Client(sdk.Harness):
            def events(self, *args, **kwargs):  # attach() has dealt with the open calls: the run may end now
                loop.call_soon_threadsafe(model.go.set)
                return super().events(*args, **kwargs)
        client = Client(f"http://127.0.0.1:{cfg.port}", token=token)
        try:
            async with asyncio.timeout(scaled(60)):
                while not server.started:
                    await asyncio.sleep(0.01)
                sid = (await asyncio.to_thread(client.create_session, "order it", tools=[order]))["id"]
                await wait_status(m, sid, "waiting_app")
                assert (await asyncio.to_thread(client.cancel, sid))["status"] == "cancelled"
                await asyncio.to_thread(client.send, sid, "don't order")
                await model.asked.wait()  # the next run goes on, so attach() doesn't return at once
                result = await asyncio.to_thread(client.attach, sid, tools=[order])
            assert ordered == []
            assert (result.status, result.answer) == ("done", "nothing ordered")
            with pytest.raises(sdk.HarnessError) as late:  # what an App gets that was at it when the cancel came
                await asyncio.to_thread(client.submit_tool_result, sid, PLACE["id"], "ordered")
            assert late.value.status == 409
        finally:
            model.go.set()
            client.close()
            server.should_exit = True
            await serving
            m.db.close()
    asyncio.run(body())
