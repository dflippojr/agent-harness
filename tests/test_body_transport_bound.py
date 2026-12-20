"""How much of a body the Server can pull past a route's limit: one transport event, and how large one can be.

A route's limit is checked on every `receive` (harness/body_limit.py). ASGI's `receive` takes no size, so the event
that crosses the limit has already been read when it is refused; it is never handed to the handler or the body
parser. How large that event can be is the server's: uvicorn's HTTP/1.1 protocol (h11) keeps what arrives until the
app calls `receive`, and stops reading from the socket once more than its high-water mark (64 KiB) is waiting. On the
selector event loop one socket read (256 KiB) can land before it stops, so one event holds at most 64 KiB + 256 KiB,
and the Server pulls at most limit + 320 KiB of a body it refuses.

That bound holds for h11 on the selector event loop, which is what the daemon runs on Linux and macOS. These tests
capture the options harness's main() really passes to uvicorn, resolve the protocol and loop they select, check the
high-water pause on that protocol, and drive a real loopback connection with those options, with the body sent in
pieces that know nothing of the limit. On Windows the asyncio loop is the proactor loop, whose reads work
differently; the bound is not established there. Synthetic data only.
"""
from __future__ import annotations

import asyncio
from asyncio import selector_events
import socket
import sys
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI
from uvicorn.protocols.http import flow_control
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.server import ServerState

from harness import __main__ as daemon_main
from harness.body_limit import LimitedRoute, body_limit, too_large_response
from test_daemon import make_cfg

KIB = 1024
HIGH_WATER_BYTES = 64 * KIB
SOCKET_READ_BYTES = 256 * KIB
EVENT_BOUND = HIGH_WATER_BYTES + SOCKET_READ_BYTES
LIMIT = 64 * KIB
WINDOWS = sys.platform == "win32"


@pytest.fixture
def daemon_options(tmp_path, monkeypatch) -> dict:
    """The keyword arguments harness's main() passes to uvicorn.run, captured instead of serving."""
    captured: dict = {}

    def run(app, **kwargs):
        captured.update(kwargs)
        manager = getattr(app.state, "manager", None)
        if manager is not None:
            manager.runner.policy_checks.close()
            manager.db.close()

    monkeypatch.setattr(daemon_main.uvicorn, "run", run)
    monkeypatch.setattr(daemon_main.config_mod, "load", lambda *_args: make_cfg(tmp_path))
    monkeypatch.setattr(sys, "argv", ["harness"])
    daemon_main.main()
    assert captured, "main() did not start uvicorn"
    return captured


def test_the_daemon_starts_uvicorn_with_h11_on_the_asyncio_loop(daemon_options):
    """Named, not left to "auto": an installed httptools or uvloop must not change the protocol or the loop."""
    assert daemon_options["http"] == "h11"
    assert daemon_options["loop"] == "asyncio"


def test_the_protocol_and_loop_the_daemon_selects_are_the_ones_the_bound_is_for(daemon_options):
    config = uvicorn.Config(FastAPI(), **{**daemon_options, "port": 0})
    config.load()
    assert config.http_protocol_class is H11Protocol
    assert flow_control.HIGH_WATER_LIMIT == HIGH_WATER_BYTES
    factory = config.get_loop_factory()
    assert factory is not None
    loop = factory()
    try:
        if WINDOWS:
            assert isinstance(loop, asyncio.ProactorEventLoop)  # the bound is not established for this loop
        else:
            assert isinstance(loop, asyncio.SelectorEventLoop), type(loop)
            assert selector_events._SelectorSocketTransport.max_size == SOCKET_READ_BYTES
    finally:
        loop.close()


class _Transport:
    """Just enough of an asyncio transport for the protocol to run on, recording read pauses."""

    def __init__(self):
        self.paused = False

    def get_extra_info(self, name, default=None):
        return {"sockname": ("127.0.0.1", 8000), "peername": ("127.0.0.1", 50000)}.get(name, default)

    def pause_reading(self):
        self.paused = True

    def resume_reading(self):
        self.paused = False

    def is_closing(self):
        return False

    def write(self, _data):
        pass

    def close(self):
        pass

    def set_write_buffer_limits(self, *_args, **_kwargs):
        pass


def test_the_daemons_protocol_stops_reading_once_more_than_its_high_water_mark_is_waiting(daemon_options):
    async def never_reads(scope, receive, send):
        await asyncio.sleep(30)

    async def body():
        config = uvicorn.Config(never_reads, **{**daemon_options, "port": 0, "lifespan": "off"})
        config.load()
        protocol = config.http_protocol_class(config=config, server_state=ServerState(), app_state={})
        transport = _Transport()
        protocol.connection_made(transport)  # type: ignore[arg-type]
        protocol.data_received(b"POST /x HTTP/1.1\r\nHost: t\r\nContent-Length: 1048576\r\n\r\n")
        protocol.data_received(b"x" * HIGH_WATER_BYTES)
        at_the_mark = transport.paused
        protocol.data_received(b"x")
        past_the_mark = transport.paused
        for task in list(protocol.tasks):
            task.cancel()
        await asyncio.gather(*protocol.tasks, return_exceptions=True)
        return at_the_mark, past_the_mark

    at_the_mark, past_the_mark = asyncio.run(body())
    assert not at_the_mark, "reading paused with no more than the high-water mark waiting"
    assert past_the_mark, "reading went on with more than the high-water mark waiting"


def _recording_app(events: list[int], statuses: list[int], handled: list[int]):
    app = FastAPI()
    app.router.route_class = LimitedRoute
    app.add_exception_handler(413, too_large_response)

    @app.post("/limited")
    @body_limit(LIMIT)
    async def limited(body: dict):
        handled.append(len(body))
        return {"ok": True}

    async def recording(scope, receive, send):
        async def counted():
            message = await receive()
            if message["type"] == "http.request":
                events.append(len(message.get("body", b"")))
            return message

        async def sent(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
            await send(message)

        await app(scope, counted, sent)

    return recording


def _serve(app, options: dict):
    config = uvicorn.Config(app, **{**options, "host": "127.0.0.1", "port": 0, "log_level": "warning",
                                    "lifespan": "off"})
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the test server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, port


def _send_chunked(port: int, total: int, piece: int) -> None:
    """A JSON body of `total` bytes with no Content-Length, in chunked pieces of `piece` bytes."""
    body = b'{"a": 1}' + b" " * (total - 8)
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(b"POST /limited HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                     b"Transfer-Encoding: chunked\r\n\r\n")
        try:
            for start in range(0, total, piece):
                part = body[start:start + piece]
                sock.sendall(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            sock.sendall(b"0\r\n\r\n")
            sock.recv(4096)
        except OSError:
            pass  # the server answered and closed while the body was still coming: what a refusal does


def _refused(options: dict, monkeypatch, total: int, piece: int) -> tuple[list[int], list[int], list[int], set]:
    events: list[int] = []
    statuses: list[int] = []
    handled: list[int] = []
    transports: set = set()
    made = H11Protocol.connection_made

    def recording(self, transport):
        transports.add(type(transport))
        made(self, transport)

    monkeypatch.setattr(H11Protocol, "connection_made", recording)
    server, thread, port = _serve(_recording_app(events, statuses, handled), options)
    try:
        _send_chunked(port, total, piece)
        deadline = time.monotonic() + 10
        while not statuses and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        server.should_exit = True
        thread.join(10)
    return events, statuses, handled, transports


@pytest.mark.skipif(WINDOWS, reason="the event bound is established for the selector loop, not Windows' proactor")
def test_a_body_in_small_pieces_is_refused_after_at_most_one_event_past_the_limit(daemon_options, monkeypatch):
    events, statuses, handled, transports = _refused(daemon_options, monkeypatch, 4 * 2**20, 4 * KIB)
    assert transports == {selector_events._SelectorSocketTransport}, transports
    assert statuses == [413]
    assert handled == []
    assert max(events) <= EVENT_BOUND, events
    assert sum(events) <= LIMIT + EVENT_BOUND, f"pulled {sum(events)} bytes"


@pytest.mark.skipif(WINDOWS, reason="the event bound is established for the selector loop, not Windows' proactor")
def test_a_body_in_large_pieces_is_refused_after_at_most_one_event_past_the_limit(daemon_options, monkeypatch):
    events, statuses, handled, transports = _refused(daemon_options, monkeypatch, 4 * 2**20, 2**20)
    assert transports == {selector_events._SelectorSocketTransport}, transports
    assert statuses == [413]
    assert handled == []
    assert max(events) <= EVENT_BOUND, events
    assert sum(events) <= LIMIT + EVENT_BOUND, f"pulled {sum(events)} bytes"
