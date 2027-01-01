"""The SDK carries out an App's tool call only while it is open, and says which ones closed meanwhile (#1379).

The real SDK against a real Server on loopback. Only the agent is a stand-in: it makes its calls as a hosted CLI does,
which can have two of them open at once."""
from __future__ import annotations

import asyncio
import json
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

import harness.session_store as session_store
from harness.api import create_app
from harness.llm import Completion
from harness.manager import Manager
from test_daemon import make_cfg
from waits import scaled

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))
import harness_client as sdk  # noqa: E402 - the SDK is one file outside the package


class Agent:
    """The Server's side of a run: it goes on until every call that the agent made has its answer, or for good."""

    def __init__(self, m: Manager, loop: asyncio.AbstractEventLoop, port: int):
        self.m, self.loop, self.port = m, loop, port
        self.answered = asyncio.Event()
        self.calls: dict[str, asyncio.Task] = {}

    async def think(self, *_args, **_kwargs) -> Completion:
        await asyncio.wait_for(self.answered.wait(), scaled(60))
        return Completion(content="done")

    async def _ask(self, sid: str, numbers: tuple[int, ...]) -> None:
        s = self.m.db.sessions.get_session(sid)
        for n in numbers:
            self.calls[f"c{n}"] = asyncio.create_task(self.m.app_tools.call(s, f"c{n}", "order", {"n": n}))
        async with asyncio.timeout(scaled(20)):
            while len(self.m.db.sessions.app_tool_calls(sid)) < len(self.calls):
                await asyncio.sleep(0.01)
        asyncio.create_task(self._finish())

    async def _finish(self) -> None:
        await asyncio.gather(*self.calls.values(), return_exceptions=True)
        self.answered.set()

    def ask(self, sid: str, *numbers: int) -> None:
        """From the App's thread: the agent makes a call `c<n>` of the tool `order` for each number."""
        asyncio.run_coroutine_threadsafe(self._ask(sid, numbers), self.loop).result(scaled(30))

    def states(self, sid: str) -> dict[str, str]:
        return {c["call_id"]: c["status"] for c in self.m.db.sessions.app_tool_calls(sid)}


@asynccontextmanager
async def server(tmp_path):
    cfg, listener = make_cfg(tmp_path), socket.create_server(("127.0.0.1", 0))
    cfg.port = listener.getsockname()[1]
    m = Manager(cfg, chat=lambda *args, **kwargs: agent.think(*args, **kwargs))
    agent = Agent(m, asyncio.get_running_loop(), cfg.port)
    web = uvicorn.Server(uvicorn.Config(create_app(m), log_level="warning", timeout_graceful_shutdown=1))
    serving = asyncio.create_task(web.serve([listener]))
    try:
        async with asyncio.timeout(scaled(60)):
            while not web.started:
                await asyncio.sleep(0.01)
            yield agent
    finally:
        agent.answered.set()
        for waiting in agent.calls.values():
            waiting.cancel()
        web.should_exit = True
        await serving
        m.db.close()


def with_server(tmp_path, app, client_type=sdk.Harness):
    """Run `app(agent, client)`, an App's own code, in a thread against a Server."""
    async def body():
        async with server(tmp_path) as agent:
            token = agent.m.db.credentials.create_api_key("shop", "sessions", kind="app")[1]
            with client_type(f"http://127.0.0.1:{agent.port}", token=token) as client:
                client.agent = agent
                return await asyncio.to_thread(app, agent, client)
    return asyncio.run(body())


def order_tool(carry_out):
    """The App's tool. `carry_out(n)` is what it does."""
    @sdk.tool("Place an order", n={"type": "integer"})
    def order(n):
        carry_out(n)
        return f"ordered {n}"
    return order


class AsksAtOnce(sdk.Harness):
    """The agent has made its calls by the time that the App knows its session."""
    numbers = (1, 2)

    def create_session(self, *args, **kwargs):
        s = super().create_session(*args, **kwargs)
        self.agent.ask(s["id"], *self.numbers)
        return s


class AsksOnceTheListWasRead(sdk.Harness):
    """The agent makes its calls after the App has read the list of open ones, so that it has them from events."""
    numbers = (1, 2)

    def events(self, sid, *args, **kwargs):
        self.agent.ask(sid, *self.numbers)
        return super().events(sid, *args, **kwargs)


def drive(client, how: str, tool):
    """Have the App follow a run: one that it starts itself, or one that it finds."""
    if how == "run":
        return client.run("order it", tools=[tool])
    return client.attach(client.create_session("order it", tools=[tool])["id"], tools=[tool])


# A call that closed is not carried out (#1379)

@pytest.mark.parametrize("client_type", [AsksAtOnce, AsksOnceTheListWasRead])
@pytest.mark.parametrize("how", ["run", "attach"])
def test_a_call_that_closes_while_the_app_works_on_another_is_not_carried_out(tmp_path, how, client_type):
    def app(agent, client):
        ordered = []

        def carry_out(n):
            ordered.append(n)
            client.cancel(client.sessions()[0]["id"])  # the person cancels while the App places the first order
        result = drive(client, how, order_tool(carry_out))
        assert ordered == [1]
        assert result.status == "cancelled"
        assert agent.states(result.session["id"]) == {"c1": "expired", "c2": "expired"}
        assert [(c.call_id, c.args) for c in result.refused] == [("c1", {"n": 1})]  # c2 was never carried out
    with_server(tmp_path, app, client_type)


def test_run_does_not_carry_out_a_call_whose_event_arrives_after_the_call_closed(tmp_path):
    class LateEvents(sdk.Harness):
        def events(self, sid, *args, **kwargs):
            """The connection is down for a moment. Meanwhile the agent makes a call and the person cancels."""
            self.agent.ask(sid, 1)
            self.cancel(sid)
            return super().events(sid, *args, **kwargs)

    def app(agent, client):
        ordered = []
        result = client.run("order it", tools=[order_tool(ordered.append)])
        assert [e["data"]["call_id"] for e in result.events if e["type"] == "app_tool_call"] == ["c1"]
        assert ordered == [] and result.refused == []
        assert result.status == "cancelled"
    with_server(tmp_path, app, LateEvents)


@pytest.mark.parametrize("how", ["run", "attach"])
def test_an_open_call_is_carried_out_once_also_when_the_list_and_an_event_have_it(tmp_path, how):
    class ListAndEvent(sdk.Harness):
        asked = False

        def pending_tool_calls(self, sid):
            """The call is made once the App knows where it follows the events from, and before it reads the list."""
            if not self.asked:
                self.asked = True
                self.agent.ask(sid, 1)
            return super().pending_tool_calls(sid)

    def app(agent, client):
        ordered = []
        result = drive(client, how, order_tool(ordered.append))
        assert [e["data"]["call_id"] for e in result.events if e["type"] == "app_tool_call"] == ["c1"]
        assert ordered == [1]
        assert result.status == "done" and agent.calls["c1"].result() == "ordered 1"
    with_server(tmp_path, app, ListAndEvent)


@pytest.mark.parametrize("how", ["run", "attach"])
def test_an_app_learns_that_it_carried_out_a_call_that_closed_meanwhile(tmp_path, how):
    """The run goes on without the call, and the App's `run()` or `attach()` with it."""
    def app(agent, client):
        def carry_out(n):
            sid = client.sessions()[0]["id"]
            if n == 1:  # as when its time is over
                agent.m.db.sessions.finish_app_tool_call(sid, "c1", "expired", "", False)
                agent.loop.call_soon_threadsafe(agent.calls["c1"].cancel)
        result = drive(client, how, order_tool(carry_out))
        assert result.status == "done"
        [refused] = result.refused
        assert refused == sdk.ToolResult(session_id=result.session["id"], call_id="c1", name="order", args={"n": 1},
                                         output="ordered 1", ok=True)
        assert agent.calls["c2"].result() == "ordered 2"
    with_server(tmp_path, app, AsksAtOnce)


def test_what_was_carried_out_for_a_closed_call_is_still_told_after_an_error(tmp_path):
    """An error ends `run()` before it returns. The next `attach()` with the same client says it, once."""
    class Breaks(AsksAtOnce):
        broken = False

        def events(self, *args, **kwargs):
            if not self.broken:
                self.broken = True
                raise RuntimeError("the App's own trouble")
            return super().events(*args, **kwargs)

    def app(agent, client):
        ordered = []

        def carry_out(n):
            ordered.append(n)
            client.cancel(client.sessions()[0]["id"])
        tool = order_tool(carry_out)
        with pytest.raises(RuntimeError):
            client.run("order it", tools=[tool])
        sid = client.sessions()[0]["id"]
        assert [c.call_id for c in client.attach(sid, tools=[tool]).refused] == ["c1"]
        assert client.attach(sid, tools=[tool]).refused == []
        assert ordered == [1]
    with_server(tmp_path, app, Breaks)


# An App and a Server of different ages

class SdkBefore1379:
    """What `run()` and `attach()` of the SDK asked of the Server before #1379, as it was at 23fe0631."""

    def __init__(self, base_url: str, token: str):
        self.client = httpx.Client(base_url=base_url, timeout=60, headers={"Authorization": f"Bearer {token}"})

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.client.close()

    def _call(self, method: str, path: str, **kwargs):
        resp = self.client.request(method, f"/api/v1{path}", **kwargs)
        if resp.status_code >= 400:
            raise sdk.HarnessError(resp.status_code, resp.text)
        return resp.json()

    def sessions(self):
        return self._call("GET", "/sessions", params={"limit": 50})

    def cancel(self, sid: str):
        return self._call("POST", f"/sessions/{sid}/cancel")

    def create_session(self, prompt: str, tools):
        return self._call("POST", "/sessions", json={
            "prompt": prompt, "project": "scratch", "backend": "local", "metadata": {}, "title": None, "model": None,
            "context": [], "tools": [t.spec() for t in tools], "tools_only": False, "retention_days": None,
            "end_user": None, "tool_profile": "default"})

    def pending_tool_calls(self, sid: str):
        return self._call("GET", f"/sessions/{sid}/tool_calls", params={"status": "pending"})

    def events(self, sid: str, after: int = 0):
        with self.client.stream("GET", f"/api/v1/sessions/{sid}/events", params={"after": after, "follow": "true"},
                                timeout=httpx.Timeout(60, read=90)) as resp:
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    yield json.loads(line[5:].strip())

    def _serve_tool_call(self, sid: str, by_name: dict, handled: set, call: dict) -> None:
        if call["call_id"] in handled:
            return
        handled.add(call["call_id"])
        output = str(by_name[call["name"]].fn(**(call.get("args") or {})))
        try:
            self._call("POST", f"/sessions/{sid}/tool_calls/{call['call_id']}", json={"output": output, "ok": True})
        except sdk.HarnessError as e:
            if e.status != 409:
                raise

    def _drive(self, sid: str, tools, after: int, confirm_replays: bool):
        by_name, handled, result = {t.name: t for t in tools}, set(), sdk.RunResult(session={})
        for call in self.pending_tool_calls(sid):
            self._serve_tool_call(sid, by_name, handled, call)
        for event in self.events(sid, after=after):
            result.events.append(event)
            if event["type"] == "app_tool_call":
                call = {**event["data"]}
                if call["call_id"] not in handled and (
                        not confirm_replays
                        or any(c["call_id"] == call["call_id"] for c in self.pending_tool_calls(sid))):
                    self._serve_tool_call(sid, by_name, handled, call)
            if event["type"] == "run_finished":
                break
        result.session = self._call("GET", f"/sessions/{sid}")
        return result

    def run(self, prompt: str, tools):
        return self._drive(self.create_session(prompt, tools)["id"], tools, 0, False)

    def attach(self, sid: str, tools):
        after = self._call("GET", f"/sessions/{sid}").get("last_event_seq") or 0
        return self._drive(sid, tools, after, True)


class OldSdkAsksAtOnce(SdkBefore1379):
    def create_session(self, *args, **kwargs):
        s = super().create_session(*args, **kwargs)
        self.agent.ask(s["id"], 1, 2)
        return s


@pytest.mark.parametrize("how", ["run", "attach"])
def test_an_app_with_the_sdk_from_before_goes_on_working_with_this_server(tmp_path, how):
    def app(agent, client):
        ordered = []
        result = drive(client, how, order_tool(ordered.append))
        assert ordered == [1, 2] and result.status == "done"
        assert [agent.calls[c].result() for c in ("c1", "c2")] == ["ordered 1", "ordered 2"]
    with_server(tmp_path, app, OldSdkAsksAtOnce)


@pytest.mark.parametrize("how", ["run", "attach"])
def test_this_sdk_goes_on_working_with_a_server_that_closes_no_call_when_its_run_ends(tmp_path, monkeypatch, how):
    """A Server from before #1363. It lists the call of a cancelled run as open, so the SDK can't know better."""
    monkeypatch.setattr(session_store, "close_open_app_calls", lambda *_args: None)

    def app(agent, client):
        ordered = []
        result = drive(client, how, order_tool(ordered.append))
        assert ordered == [1, 2] and result.status == "done"
        assert [agent.calls[c].result() for c in ("c1", "c2")] == ["ordered 1", "ordered 2"]
    with_server(tmp_path, app, AsksAtOnce)
