"""Every request body is limited while it streams in, before a handler or a body model sees it.

Requests go straight to the ASGI app with a `receive` that counts the body bytes it hands over, so each test sees how
many bytes the Server pulled, not only the status it answered. A body declared too large by Content-Length is
refused before any of it is read. A body sent without one arrives in fixed-size events that know nothing of the
limit: the handler and the body parser never see more than the limit, and at most one event past it is pulled (the
event that crosses it, which is never handed on). How large one event can be is the server's read bound, which
tests/test_body_transport_bound.py pins.

Limits: 64 KiB for the pairing routes that take no token, the runner result's 16 MiB, and 1 MiB for every other JSON
body. Synthetic data only.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from harness import local_owner
from harness.api import create_app
from harness.body_limit import BodyLimitExceeded, _LimitedBody, body_limit
from test_module_endpoint import endpoint_manager
from test_module_runners import runner_manager

KIB = 1024
MIB = 2**20
PAIRING_LIMIT = 64 * KIB
JSON_LIMIT = 1 * MIB
RUNNER_LIMIT = 16 * MIB
CHALLENGE = "c" * 43
MESSAGE_PATH = "/sessions/no-such-session/messages"  # a JSON body model on an owner route


def _scope(app, method: str, path: str, headers: list[tuple[bytes, bytes]]) -> dict:
    host = f"127.0.0.1:{app.state.manager.cfg.port}".encode()  # a daemon address, as conftest rewrites to
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "client": ("testclient", 50000), "server": ("testserver", 80),
        "headers": [(b"host", host), *headers],
    }


def padded(prefix: bytes, total: int) -> bytes:
    """`prefix` (a JSON document) followed by spaces up to `total` bytes: still the same JSON document."""
    assert len(prefix) <= total
    return prefix + b" " * (total - len(prefix))


def send_body(client: TestClient, app, path: str, body: bytes, *, declared: bool,
              headers: tuple[tuple[bytes, bytes], ...] = (), content_type: bytes = b"application/json",
              chunk: int = 4 * KIB, first: tuple[int, ...] = ()) -> tuple[int, bytes, int]:
    """(status, response body, body bytes the app pulled). The body arrives in events of the sizes in `first`, then
    in `chunk`-sized events."""
    sizes = list(first)
    pulled = 0
    sent: list[dict] = []

    async def receive():
        nonlocal pulled
        if pulled >= len(body):
            return {"type": "http.disconnect"}
        size = sizes.pop(0) if sizes else chunk
        piece = body[pulled:pulled + size]
        pulled += len(piece)
        return {"type": "http.request", "body": piece, "more_body": pulled < len(body)}

    async def send(message):
        sent.append(message)

    all_headers = [(b"content-type", content_type), *headers]
    if declared:
        all_headers.append((b"content-length", str(len(body)).encode()))

    async def run():
        await app(_scope(app, "POST", path, all_headers), receive, send)

    client.portal.call(run)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"), pulled


def assert_too_large(status: int, body: bytes, limit: int) -> None:
    assert status == 413, body[:300]
    error = json.loads(body)
    assert error["error"]["code"] == "payload_too_large"
    assert str(limit) in error["detail"], error["detail"]


@pytest.fixture
def server(tmp_path):
    m = endpoint_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        yield client, app
    m.db.close()


@pytest.fixture
def runners(tmp_path):
    m = runner_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        yield client, app
    m.db.close()


def _owner(app) -> tuple[tuple[bytes, bytes], ...]:
    """The local owner token, as the CLI sends it."""
    return ((local_owner.HEADER.lower().encode(), app.state.manager.local_owner_token.encode()),)


def _pairing_request(total: int) -> bytes:
    return padded(json.dumps({"name": "Shopping list", "code_challenge": CHALLENGE}).encode(), total)


def test_a_pairing_request_declared_over_its_limit_is_refused_before_it_is_read(server):
    client, app = server
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", _pairing_request(8 * PAIRING_LIMIT),
                                     declared=True)
    assert_too_large(status, body, PAIRING_LIMIT)
    assert pulled == 0, f"the Server read {pulled} bytes of a body it was told is too large"


def test_a_pairing_claim_without_a_length_is_read_only_to_its_limit(server):
    client, app = server
    claim = padded(json.dumps({"code_challenge": CHALLENGE}).encode(), 8 * PAIRING_LIMIT)
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests/pr-unknown/claim", claim,
                                     declared=False)
    assert_too_large(status, body, PAIRING_LIMIT)
    assert pulled <= PAIRING_LIMIT + 4 * KIB, f"the Server read {pulled} bytes, past the limit"


def test_a_json_body_without_a_length_is_read_only_to_the_default_limit(server):
    client, app = server
    status, body, pulled = send_body(client, app, MESSAGE_PATH, padded(b'{"content": "hello"}', 4 * JSON_LIMIT),
                                     declared=False, chunk=64 * KIB, headers=_owner(app))
    assert_too_large(status, body, JSON_LIMIT)
    assert pulled <= JSON_LIMIT + 64 * KIB, f"the Server read {pulled} bytes, past the limit"


def _runner_result(total: int) -> bytes:
    return padded(json.dumps({"id": "no-request", "ok": True, "value": "x"}).encode(), total)


def test_a_runner_result_without_a_length_is_read_only_to_its_limit(runners):
    """The runner's own token does not lift the limit on the stream."""
    client, app = runners
    status, body, pulled = send_body(client, app, "/runners/mac/results", _runner_result(RUNNER_LIMIT + 4 * MIB),
                                     declared=False, chunk=MIB,
                                     headers=((b"authorization", b"Bearer already-paired"),))
    assert_too_large(status, body, RUNNER_LIMIT)
    assert pulled <= RUNNER_LIMIT + MIB, f"the Server read {pulled} bytes, past the limit"


# At the limit every body is still read whole and reaches its handler.

@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_pairing_request_at_its_limit_reaches_the_handler(server, declared):
    client, app = server
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", _pairing_request(PAIRING_LIMIT),
                                     declared=declared)
    assert status == 201, body[:300]
    assert pulled == PAIRING_LIMIT


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_json_body_at_the_default_limit_reaches_the_handler(server, declared):
    client, app = server
    status, body, pulled = send_body(client, app, MESSAGE_PATH, padded(b'{"content": "hello"}', JSON_LIMIT),
                                     declared=declared, chunk=64 * KIB, headers=_owner(app))
    assert status == 404, body[:300]  # the handler ran: there is no such session
    assert pulled == JSON_LIMIT


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_runner_result_at_its_limit_reaches_the_handler(runners, declared):
    client, app = runners
    status, body, pulled = send_body(client, app, "/runners/mac/results", _runner_result(RUNNER_LIMIT),
                                     declared=declared, chunk=MIB,
                                     headers=((b"authorization", b"Bearer already-paired"),))
    assert status == 200 and json.loads(body) == {"accepted": False}, body[:300]  # the handler ran: no such request
    assert pulled == RUNNER_LIMIT


@pytest.mark.parametrize("too_long", [True, False], ids=["too long to convert", "leading zeros"])
def test_a_content_length_of_many_digits_is_judged_by_its_value(server, too_long):
    """A Content-Length too long to convert is over the limit (413, nothing read); leading zeros do not count."""
    client, app = server
    request = _pairing_request(128)
    length = b"9" * 5000 if too_long else b"0" * 30 + str(len(request)).encode()
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", request, declared=False,
                                     headers=((b"content-length", length),))
    if too_long:
        assert_too_large(status, body, PAIRING_LIMIT)
        assert pulled == 0
    else:
        assert status == 201, body[:300]


# The event that crosses the limit, wherever it falls, is the last one pulled.

def test_a_body_whose_second_event_crosses_the_limit_stops_after_that_event(server):
    client, app = server
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", _pairing_request(8 * PAIRING_LIMIT),
                                     declared=False, first=(PAIRING_LIMIT - 1,), chunk=4 * KIB)
    assert_too_large(status, body, PAIRING_LIMIT)
    assert pulled == PAIRING_LIMIT - 1 + 4 * KIB


def test_a_body_sent_as_one_large_event_stops_after_that_event(server):
    client, app = server
    request = _pairing_request(4 * PAIRING_LIMIT)
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", request + b" " * 4096, declared=False,
                                     first=(len(request),))
    assert_too_large(status, body, PAIRING_LIMIT)
    assert pulled == len(request)


@pytest.mark.parametrize("events", [(PAIRING_LIMIT - 1, 4 * KIB), (4 * PAIRING_LIMIT,), (PAIRING_LIMIT, 1)],
                         ids=["crossing second event", "one large event", "one byte past"])
def test_the_handler_never_receives_more_than_the_limit(events):
    """The limited receive hands on whole events up to the limit and refuses the event that crosses it."""
    handed: list[int] = []
    pending = [b"x" * size for size in events]

    async def inner(scope, receive, send):
        while True:
            message = await receive()
            handed.append(len(message.get("body", b"")))
            if not message.get("more_body"):
                return

    async def receive():
        piece = pending.pop(0)
        return {"type": "http.request", "body": piece, "more_body": bool(pending)}

    async def send(message):
        raise AssertionError("nothing is sent")

    @body_limit(PAIRING_LIMIT)
    def endpoint():
        return None

    async def run():
        with pytest.raises(BodyLimitExceeded):
            await _LimitedBody(inner, endpoint)({"type": "http", "headers": []}, receive, send)

    asyncio.run(run())
    assert sum(handed) <= PAIRING_LIMIT, handed
    assert not pending, "the limited receive pulled events after the one that crossed the limit"
