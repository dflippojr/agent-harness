"""How much of a body the Server can pull past a route's limit: one transport event, and how large one can be.

A route's limit is checked on every `receive` (harness/body_limit.py). ASGI's `receive` takes no size, so the event
that crosses the limit has already been read when it is refused; it is never handed to the handler or the body
parser. How large that event can be is the server's: uvicorn's HTTP/1.1 protocol keeps what arrives until the app
calls `receive`, and stops reading from the socket once more than its high-water mark (64 KiB) is waiting. One socket
read (asyncio's 256 KiB) can land before it stops, so one event holds at most 64 KiB + 256 KiB, and the Server pulls
at most limit + 320 KiB of a body it refuses.

These tests pin those numbers for the server the daemon runs (uvicorn with h11 on the asyncio loop, as
harness/__main__.py starts it) and drive a real loopback connection, with the body sent in pieces that know nothing
of the limit. Synthetic data only.
"""
from __future__ import annotations

from asyncio import selector_events
import importlib.util
import socket
import threading
import time

import uvicorn
from fastapi import FastAPI
from uvicorn.protocols.http import flow_control

from harness.body_limit import LimitedRoute, body_limit, too_large_response

KIB = 1024
HIGH_WATER_BYTES = 64 * KIB
SOCKET_READ_BYTES = 256 * KIB
EVENT_BOUND = HIGH_WATER_BYTES + SOCKET_READ_BYTES
LIMIT = 64 * KIB


def test_the_servers_read_bound_is_the_one_documented():
    """If either number changes, or the daemon would run another HTTP protocol or loop, the bound above changes."""
    assert flow_control.HIGH_WATER_LIMIT == HIGH_WATER_BYTES
    assert selector_events._SelectorSocketTransport.max_size == SOCKET_READ_BYTES
    assert importlib.util.find_spec("httptools") is None, "uvicorn would pick httptools: recheck the event bound"
    assert importlib.util.find_spec("uvloop") is None, "uvicorn would pick uvloop: recheck the event bound"
    config = uvicorn.Config(FastAPI(), host="127.0.0.1", port=0, proxy_headers=False, forwarded_allow_ips="")
    config.load()
    assert config.http_protocol_class.__name__ == "H11Protocol"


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


def _serve(app):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", proxy_headers=False,
                            forwarded_allow_ips="", lifespan="off")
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


def _refused(total: int, piece: int) -> tuple[list[int], list[int], list[int]]:
    events: list[int] = []
    statuses: list[int] = []
    handled: list[int] = []
    server, thread, port = _serve(_recording_app(events, statuses, handled))
    try:
        _send_chunked(port, total, piece)
        deadline = time.monotonic() + 10
        while not statuses and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        server.should_exit = True
        thread.join(10)
    return events, statuses, handled


def test_a_body_in_small_pieces_is_refused_after_at_most_one_event_past_the_limit():
    events, statuses, handled = _refused(4 * 2**20, 4 * KIB)
    assert statuses == [413]
    assert handled == []
    assert max(events) <= EVENT_BOUND, events
    assert sum(events) <= LIMIT + EVENT_BOUND, f"pulled {sum(events)} bytes"


def test_a_body_in_large_pieces_is_refused_after_at_most_one_event_past_the_limit():
    events, statuses, handled = _refused(4 * 2**20, 2**20)
    assert statuses == [413]
    assert handled == []
    assert max(events) <= EVENT_BOUND, events
    assert sum(events) <= LIMIT + EVENT_BOUND, f"pulled {sum(events)} bytes"
