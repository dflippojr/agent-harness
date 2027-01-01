"""The SDK gets over a short restart of the Server, and a tool that has run keeps its result until it arrived (#1371).

First the real SDK and a real Server, with a line between them that fails; then real restarts; then the waits and the
errors, with a stand-in Server and a clock that only the SDK's waits move."""
from __future__ import annotations

import asyncio
import json
import math
import socket
import sys
import threading
from pathlib import Path

import httpx
import pytest
import uvicorn

import harness.session_store as session_store
from harness.api import create_app
from harness.backends.events import Result
from harness.config import BackendConfig
from harness.llm import Completion
from harness.manager import Manager
from test_daemon import call, make_cfg
from test_sdk_tool_calls import AsksAtOnce, drive, order_tool, with_server
from waits import scaled

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))
import harness_client as sdk  # noqa: E402 - the SDK is one file outside the package


class Clock:
    """Time for the SDK alone: it passes only while the SDK waits."""

    def __init__(self):
        self.now, self.waits = 1000.0, []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.waits.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(sdk, "time", clock)
    return clock


# The line to a real Server fails

def _status(status: int):
    return lambda request, _send: httpx.Response(status, text="<html>Bad Gateway</html>", request=request)


def _raises(error: type[httpx.TransportError], arrives: bool = False):
    def fail(request, send):
        if arrives:
            send(request).read()
        raise error("the line broke", request=request)
    return fail


PASSING = {"502": _status(502), "503": _status(503), "504": _status(504), "refused": _raises(httpx.ConnectError),
           "timed out": _raises(httpx.ConnectTimeout), "broken": _raises(httpx.RemoteProtocolError),
           "answer lost": _raises(httpx.ReadError, arrives=True)}


class Line(httpx.BaseTransport):
    """Requests go through to the Server, but the first one of each kind that `wanted` picks fails."""

    def __init__(self, fail, wanted):
        self.fail, self.wanted, self.real, self.failed = fail, wanted, httpx.HTTPTransport(), []

    def handle_request(self, request):
        what = (request.method, request.url.path, request.url.params.get("status"))
        if self.wanted(request) and what not in self.failed:
            self.failed.append(what)
            return self.fail(request, self.real.handle_request)
        return self.real.handle_request(request)

    def close(self):
        self.real.close()


def put_line(client, fail, wanted) -> Line:
    line, plain = Line(fail, wanted), client.client
    client.client = httpx.Client(base_url=plain.base_url, headers=plain.headers, timeout=plain.timeout, transport=line)
    plain.close()
    return line


def is_result(request) -> bool:
    return request.method == "POST" and "/tool_calls/" in request.url.path


def is_stream(request) -> bool:
    return request.url.path.endswith("/events")


@pytest.mark.parametrize("problem", PASSING)
def test_the_result_of_a_finished_tool_is_sent_again_and_the_tool_does_not_run_again(tmp_path, clock, problem):
    def app(agent, client):
        line, ordered = put_line(client, PASSING[problem], is_result), []
        result = client.run("order it", tools=[order_tool(ordered.append)])
        assert len(line.failed) == 2 and ordered == [1, 2]
        assert [agent.calls[c].result() for c in ("c1", "c2")] == ["ordered 1", "ordered 2"]
        assert result.status == "done" and result.refused == [] and client.undelivered == []
    with_server(tmp_path, app, AsksAtOnce)


def test_a_result_is_sent_again_also_to_a_server_that_closes_no_call_when_its_run_ends(tmp_path, clock, monkeypatch):
    """A Server from before #1363."""
    monkeypatch.setattr(session_store, "close_open_app_calls", lambda *_args: None)
    test_the_result_of_a_finished_tool_is_sent_again_and_the_tool_does_not_run_again(tmp_path, clock, "answer lost")


@pytest.mark.parametrize("problem", [p for p in PASSING if p != "answer lost"])
def test_an_event_stream_that_fails_once_does_not_end_the_run(tmp_path, clock, problem):
    def app(agent, client):
        line, ordered = put_line(client, PASSING[problem], is_stream), []
        result = client.run("order it", tools=[order_tool(ordered.append)])
        assert len(line.failed) == 1 and ordered == [1, 2] and result.status == "done"
    with_server(tmp_path, app, AsksAtOnce)


@pytest.mark.parametrize("how", ["run", "attach"])
def test_each_request_of_a_run_may_fail_once(tmp_path, clock, how):
    """The list of open calls, the look before a function, the results, the events and the session at the end."""
    def app(agent, client):
        line = put_line(client, PASSING["503"], lambda r: r.url.path != "/api/v1/sessions")
        ordered = []
        result = drive(client, how, order_tool(ordered.append))
        assert {path.rsplit("/", 1)[1] for _, path, _ in line.failed} == {
            result.session["id"], "tool_calls", "c1", "c2", "events"}
        assert ordered == [1, 2] and result.status == "done" and result.refused == []
    with_server(tmp_path, app, AsksAtOnce)


@pytest.mark.parametrize("problem", ["refused", "503"])
def test_a_session_or_a_message_is_not_sent_again(tmp_path, clock, problem):
    """A second one could start a second run. That is what an idempotency key is for."""
    def app(agent, client):
        put_line(client, PASSING[problem], lambda r: r.method == "POST")
        for send in (lambda: client.run("order it", idempotency_key="k"), lambda: client.send("s1", "hello")):
            with pytest.raises((httpx.ConnectError, sdk.HarnessError)):
                send()
        assert clock.waits == [] and agent.m.db.app_session_ids(agent.m.db.credentials.list_api_keys()[0]["id"]) == []
    with_server(tmp_path, app)


def test_a_call_that_closed_before_its_result_could_be_sent_is_told(tmp_path, clock):
    """Sent again after a broken line, the result gets 409. Here that doesn't mean that it had arrived."""
    def app(agent, client):
        put_line(client, _raises(httpx.ConnectError), is_result)
        ordered = []

        def carry_out(n):
            ordered.append(n)
            client.cancel(client.sessions()[0]["id"])
        result = client.run("order it", tools=[order_tool(carry_out)])
        assert ordered == [1] and [c.call_id for c in result.refused] == ["c1"] and client.undelivered == []
    with_server(tmp_path, app, AsksAtOnce)


# A real restart of the Server while a tool runs

class Restarts:
    """A Server with data of its own that stops and starts again at the same address."""

    def __init__(self, tmp_path, chat, hosted: bool):
        self.tmp_path, self.chat, self.hosted = tmp_path, chat, hosted
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.asked: list[str] = []      # what the agent got for its calls

    async def start(self) -> None:
        cfg = make_cfg(self.tmp_path)
        cfg.port = self.port
        self.m = m = Manager(cfg, chat=self.chat)
        if self.hosted:
            cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5")

            async def cli(sid, recovered=False):
                """A hosted CLI: after a restart it goes on with its run and asks for the same call under the same id."""
                m.db.sessions.update_session(sid, backend="claude", status="running",
                                             **({} if recovered else {"run": {"run_id": "r", "started_at": 1.0}}))
                self.asked.append(await m.app_tools.call(m.db.sessions.get_session(sid), "c1", "order", {"n": 1}))
                m.runner._finish_cli_result(sid, Result(answer="placed"))
                m.bus.emit(sid, "run_finished", {"status": "done"})
            m.runner.run = cli
        self.web = uvicorn.Server(uvicorn.Config(create_app(m), host="127.0.0.1", port=self.port, log_level="warning",
                                                 timeout_graceful_shutdown=1))
        self.serving = asyncio.create_task(self.web.serve())
        async with asyncio.timeout(scaled(60)):
            while not self.web.started:
                await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self.web.should_exit = True
        await self.serving
        self.m.db.close()


def _restart_while_the_tool_runs(tmp_path, chat, hosted: bool):
    """`run()` of an App whose tool has just done its work when the Server stops. What the agent got, the numbers that the
    tool was run with, and the result."""
    ordered, working, stopped = [], threading.Event(), threading.Event()

    def carry_out(n):
        ordered.append(n)
        if len(ordered) == 1:
            working.set()
            assert stopped.wait(scaled(60))

    async def body():
        server = Restarts(tmp_path, chat, hosted)
        await server.start()
        token = server.m.db.credentials.create_api_key("shop", "sessions", kind="app")[1]
        with sdk.Harness(f"http://127.0.0.1:{server.port}", token=token) as client:
            running = asyncio.create_task(asyncio.to_thread(client.run, "order it", tools=[order_tool(carry_out)]))
            try:
                assert await asyncio.to_thread(working.wait, scaled(60))
                await server.stop()
                stopped.set()
                await asyncio.sleep(1.5)  # the SDK meets a closed port at least once
                assert not running.done()
                await server.start()
                async with asyncio.timeout(scaled(60)):
                    result = await running
                return server.asked, ordered, result, client.undelivered
            finally:
                stopped.set()
                await server.stop()
    return asyncio.run(body())


def test_over_a_restart_a_hosted_agent_gets_the_result_of_a_tool_that_ran_once(tmp_path):
    asked, ordered, result, undelivered = _restart_while_the_tool_runs(tmp_path, None, hosted=True)
    assert ordered == [1] and asked == ["ordered 1"]
    assert result.status == "done" and result.refused == [] and undelivered == []


def test_over_a_restart_a_run_on_the_local_model_goes_on_and_the_app_learns_that_its_call_closed(tmp_path):
    """The Server closes the open call of such a session when it starts, and tells the agent so. The result has nowhere
    to go, so the App is told."""
    async def chat(_model, messages, *_args, **_kwargs):
        if any(m["role"] == "tool" for m in messages):
            return Completion(content="done")
        return Completion(tool_calls=[call("order", 0, n=1)])
    _, ordered, result, undelivered = _restart_while_the_tool_runs(tmp_path, chat, hosted=False)
    assert ordered == [1] and result.status == "done" and undelivered == []
    assert [(c.name, c.args, c.output) for c in result.refused] == [("order", {"n": 1}, "ordered 1")]


# The waits and the errors, with a stand-in Server

class StandIn:
    """One session with one open call. `down(request)` may answer in the Server's place."""

    def __init__(self, **options):
        self.status, self.state, self.output, self.down = "running", "pending", None, lambda request: None
        self.seen, self.options = [], options

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append((request.method, path.removeprefix("/api/v1/sessions")))
        assert len(self.seen) < 20_000, "the SDK tries without an end"
        if (answer := self.down(request)) is not None:
            if isinstance(answer, Exception):
                raise answer
            return answer
        row = {"call_id": "c1", "name": "order", "args": {"n": 1}, "status": self.state, "output": self.output,
               "ok": 1}
        if is_result(request):
            if self.state != "pending":
                return httpx.Response(409, json={"detail": "no pending call with that id"})
            self.state, self.output, self.status = "done", json.loads(request.content)["output"], "done"
            return httpx.Response(200, json={"accepted": True})
        if path.endswith("/tool_calls"):
            return httpx.Response(200, json=[row] if request.url.params["status"] in ("", self.state) else [])
        if is_stream(request):
            return httpx.Response(200, text='data: {"seq": 1, "type": "run_finished", "data": {}}\n\n')
        return httpx.Response(200, json={"id": "s1", "status": self.status, "last_event_seq": 0})

    def client(self) -> sdk.Harness:
        client = sdk.Harness("http://127.0.0.1:1", **self.options)
        client.client.close()
        client.client = httpx.Client(base_url=client.base, transport=httpx.MockTransport(self.handle))
        return client

    def count(self, method: str, path: str) -> int:
        return self.seen.count((method, path))


def _refuse(wanted):
    return lambda request: httpx.ConnectError("refused", request=request) if wanted(request) else None


def _answer(wanted, status: int, **body):
    return lambda request: httpx.Response(status, json=body) if wanted(request) else None


AT_ONCE = [(s, {"detail": "no"}) for s in (400, 401, 403, 404, 413, 422, 429, 500)] + [
    (503, {"detail": "no", "error": {"code": "audit_record_incomplete", "message": "no", "retryable": False}}),
    (503, {"detail": "no", "error": {"operation_id": "o", "may_have_completed": True}})]


@pytest.mark.parametrize("wanted", [is_result, is_stream])
@pytest.mark.parametrize(("status", "body"), AT_ONCE)
def test_an_error_that_can_not_pass_ends_the_run_at_once(clock, wanted, status, body):
    server, ordered = StandIn(), []
    server.down = _answer(wanted, status, **body)
    with server.client() as client:
        with pytest.raises(sdk.HarnessError) as e:
            client.attach("s1", tools=[order_tool(ordered.append)])
        assert e.value.status == status and (status != 503 or not e.value.retryable)
        assert clock.waits == [] and ordered == [1]
        assert [r.output for r in client.undelivered] == (["ordered 1"] if wanted is is_result else [])
    assert server.count("POST", "/s1/tool_calls/c1") == 1
    assert server.count("GET", "/s1/events") == (1 if wanted is is_stream else 0)


@pytest.mark.parametrize("body", [["Bad Gateway"], "Bad Gateway", None, {"error": "Bad Gateway"}, {"error": None},
                                  {"message": "no"}, {"error": {"code": "app_store_unavailable", "retryable": True}}])
def test_a_proxys_own_error_body_does_not_end_the_run(clock, body):
    server, left = StandIn(), [is_result, is_stream]

    def down(request):
        for wanted in left:
            if wanted(request):
                left.remove(wanted)
                return httpx.Response(502, json=body)
    server.down = down
    with server.client() as client:
        assert client.attach("s1", tools=[order_tool(lambda n: None)]).status == "done"
    assert left == [] and server.output == "ordered 1" and len(clock.waits) == 2


@pytest.mark.parametrize("wanted", [is_result, is_stream, lambda r: r.url.path.endswith("/tool_calls")],
                         ids=["result", "stream", "list"])
@pytest.mark.parametrize(("options", "limit"), [({}, 600), ({"retry_seconds": 5}, 5), ({"retry_seconds": 0}, 0)])
def test_the_waits_grow_and_end_and_then_the_app_gets_the_error(clock, options, limit, wanted):
    server = StandIn(**options)
    server.down = _refuse(wanted)
    with server.client() as client, pytest.raises(httpx.ConnectError):
        client.attach("s1", tools=[order_tool(lambda n: None)])
    assert sum(clock.waits) == limit
    grow = clock.waits[:-1]  # the last one is cut to the time that is left
    assert grow == sorted(grow) and max(clock.waits, default=0) <= 30
    if limit:
        assert clock.waits[1] > clock.waits[0]


def test_an_app_can_wait_without_an_end(clock):
    server = StandIn(retry_seconds=math.inf)
    server.down = lambda request: (httpx.ConnectError("refused", request=request)
                                   if is_stream(request) and clock.now < 20_000 else None)
    with server.client() as client:
        assert client.attach("s1", tools=[order_tool(lambda n: None)]).status == "done"


def test_a_result_that_could_not_be_sent_is_sent_by_the_next_attach_and_the_tool_does_not_run_again(clock):
    server, ordered = StandIn(), []
    server.down = _refuse(is_result)
    tool = order_tool(ordered.append)
    with server.client() as client:
        with pytest.raises(httpx.ConnectError):
            client.attach("s1", tools=[tool])
        assert client.undelivered == [sdk.ToolResult("s1", "c1", "order", {"n": 1}, "ordered 1", True)]
        server.down = lambda request: None
        result = client.attach("s1", tools=[tool])
        assert result.status == "done" and result.refused == [] and client.undelivered == []
    assert ordered == [1] and server.output == "ordered 1"


def test_an_app_can_send_the_undelivered_result_itself_also_with_another_client(clock):
    server, ordered = StandIn(), []
    server.down = _refuse(is_result)
    tool = order_tool(ordered.append)
    with server.client() as client:
        with pytest.raises(httpx.ConnectError):
            client.attach("s1", tools=[tool])
        [kept] = client.undelivered
        server.down = lambda request: None
        with server.client() as later:
            later.submit_tool_result(kept.session_id, kept.call_id, kept.output, kept.ok)
            server.status = "running"
            assert later.attach("s1", tools=[tool]).refused == []
        server.state = "pending"
        client.submit_tool_result(kept.session_id, kept.call_id, kept.output, kept.ok)
        assert client.undelivered == []
    assert ordered == [1]


@pytest.mark.parametrize(("state", "output", "refused"), [
    ("done", "ordered 1", []), ("expired", "", ["c1"]), ("done", "somebody else's", ["c1"])],
    ids=["it had arrived", "the call closed", "somebody else answered"])
def test_attach_to_a_finished_session_settles_what_could_not_be_sent(clock, state, output, refused):
    server, ordered = StandIn(), []
    server.down = _refuse(is_result)
    tool = order_tool(ordered.append)
    with server.client() as client:
        with pytest.raises(httpx.ConnectError):
            client.attach("s1", tools=[tool])
        server.down = lambda request: None
        server.status, server.state, server.output = "cancelled", state, output
        result = client.attach("s1", tools=[tool])
        assert [c.call_id for c in result.refused] == refused and client.undelivered == []
    assert ordered == [1]


@pytest.mark.parametrize("status", ["running", "cancelled"])
def test_a_result_that_is_too_long_holds_up_attach_only_while_its_call_is_open(clock, status):
    """The Server refuses its size (413) before it looks whether the call is open."""
    server, ordered = StandIn(), []
    server.down = _answer(is_result, 413, detail="tool output is larger than 200,000 characters")
    tool = order_tool(ordered.append)
    with server.client() as client:
        for _ in range(2):
            with pytest.raises(sdk.HarnessError) as e:
                client.attach("s1", tools=[tool])
            assert e.value.status == 413 and len(client.undelivered) == 1
        server.status, server.state, server.output = status, "expired", ""
        assert [c.call_id for c in client.attach("s1", tools=[tool]).refused] == ["c1"]
        assert client.undelivered == []
        assert client.attach("s1", tools=[tool]).refused == []
    assert ordered == [1]


def test_an_unknown_tool_leaves_nothing_to_deliver(clock):
    """No function ran, so an App that attaches again with the tool can still carry the call out."""
    server, ordered = StandIn(), []
    server.down = _refuse(is_result)
    with server.client() as client:
        with pytest.raises(httpx.ConnectError):
            client.attach("s1")
        assert client.undelivered == []
        server.down = lambda request: None
        client.attach("s1", tools=[order_tool(ordered.append)])
    assert ordered == [1]


# The limit is one of each outage

def _stream(clock, lines: list[str], lasts: float = 0, error: Exception | None = None,
            keepalives: int = 0) -> httpx.Response:
    """`lines` at once, then a keepalive every 15 s as the Server sends them, then nothing for `lasts` seconds."""
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield "".join(line + "\n\n" for line in lines).encode()
            for _ in range(keepalives):
                clock.now += 15
                yield b": keepalive\n\n"
            clock.now += lasts
            if error is not None:
                raise error
    return httpx.Response(200, stream=Body())


@pytest.mark.parametrize("error", [None, httpx.ReadError("broken")], ids=["ends", "breaks"])
def test_outages_with_events_between_them_do_not_add_up(clock, error):
    server, left = StandIn(retry_seconds=5), list(range(1, 41))

    def down(request):
        """Each connection is refused once, then brings one event and is gone."""
        if is_stream(request):
            n = left.pop(0)
            if n % 2:
                return httpx.ConnectError("refused", request=request)
            kind = "run_finished" if not left else "status"
            return _stream(clock, [": connected", f'data: {{"seq": {n}, "type": "{kind}"}}'], error=error)
    server.down = down
    with server.client() as client:
        seen = []
        for event in client.events("s1"):
            seen.append(event["seq"])
            if event["type"] == "run_finished":
                break
    assert seen == list(range(2, 41, 2)) and sum(clock.waits) > 5


@pytest.mark.parametrize("error", [None, httpx.ReadError("broken")], ids=["ends", "breaks"])
def test_a_quiet_stream_that_a_proxy_cuts_again_and_again_goes_on(clock, error):
    server, left = StandIn(retry_seconds=5), [None] * 30

    def down(request):
        if is_stream(request) and left:
            left.pop()
            return _stream(clock, [": connected"], lasts=10, error=error)
    server.down = down
    with server.client() as client:
        assert next(client.events("s1"))["type"] == "run_finished"
    assert left == []


SILENT = httpx.ReadTimeout("silent")


@pytest.mark.parametrize("back", [True, False], ids=["comes back", "stays away"])
@pytest.mark.parametrize(("lasts", "error"), [(90, SILENT), (0, httpx.ReadError("broken")), (0, None)],
                         ids=["silent", "breaks", "ends"])
@pytest.mark.parametrize("how", ["run", "attach", "events"])
def test_an_outage_after_a_long_quiet_stream_has_the_whole_time_again(clock, how, lasts, error, back):
    """The stream got over one outage, then brought only keepalives for longer than the limit: a run that waits for an
    approval."""
    server, streams = StandIn(), []

    def down(request):
        if not is_stream(request):
            return None
        streams.append(clock.now)
        if len(streams) == 2:
            return _stream(clock, [": connected"], lasts, error, keepalives=60)
        if back and len(streams) > 2 and clock.now >= streams[2] + 500:
            return None
        return httpx.ConnectError("refused", request=request)
    server.down = down

    def follow(client):
        if how == "events":
            return next(client.events("s1"))["type"] == "run_finished"
        return drive(client, how, order_tool(lambda n: None)).events[-1]["type"] == "run_finished"
    with server.client() as client:
        if back:
            assert follow(client)
        else:
            with pytest.raises(httpx.ConnectError):
                follow(client)
    waits = clock.waits[1:]  # the first is the one of the earlier outage
    assert waits[:5] == [1, 2, 4, 8, 16] and (500 <= sum(waits) < 600 if back else sum(waits) == 600)


@pytest.mark.parametrize(("lines", "lasts", "error"), [
    ([], 0, None), ([": connected"], 0, None), ([": connected"], 0, httpx.ReadError("broken")),
    ([], 90, SILENT), ([": connected"], 90, SILENT), ([": connected", ": keepalive"], 0, httpx.ReadError("broken")),
    ([], 10, None), ([], 10, httpx.ReadError("broken"))],
    ids=["empty", "ends", "breaks", "silent", "silent after its first line", "breaks after a keepalive",
         "ends late without a line", "breaks late without a line"])
def test_a_stream_that_never_works_ends_too(clock, lines, lasts, error):
    server = StandIn(retry_seconds=300)
    server.down = lambda request: _stream(clock, lines, lasts, error) if is_stream(request) else None
    with server.client() as client, pytest.raises(httpx.TransportError):
        next(client.events("s1"))
    assert 2 < len(clock.waits) < 30
