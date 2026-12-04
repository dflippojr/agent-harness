"""Every request body is limited while it streams in, before a handler or a body model sees it.

Requests go straight to the ASGI app with a `receive` that counts the body bytes it hands over, so each test sees how
many bytes the Server pulled, not only the status it answered. A body declared too large by Content-Length is
refused before any of it is read. A body sent without one is handed over in chunks up to the limit and then one byte
event, so a Server that stops at the first byte past the limit has pulled exactly limit + 1 (the rest follows in
chunks again, so a Server that reads it all still finishes quickly).

Limits: 64 KiB for the pairing routes that take no token, the runner result's 16 MiB, and 1 MiB for every other JSON
body. Synthetic data only.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from harness import local_owner
from harness.api import create_app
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


def send_body(client: TestClient, app, path: str, body: bytes, *, declared: bool, limit: int,
              headers: tuple[tuple[bytes, bytes], ...] = (), content_type: bytes = b"application/json",
              chunk: int = 4 * KIB) -> tuple[int, bytes, int]:
    """(status, response body, body bytes the app pulled). The body arrives in `chunk`-sized events up to `limit`
    bytes, then one event of a single byte, then `chunk`-sized events again."""
    pulled = 0
    sent: list[dict] = []

    async def receive():
        nonlocal pulled
        if pulled >= len(body):
            return {"type": "http.disconnect"}
        size = min(chunk, limit - pulled) if pulled < limit else 1 if pulled == limit else chunk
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
                                     declared=True, limit=PAIRING_LIMIT)
    assert_too_large(status, body, PAIRING_LIMIT)
    assert pulled == 0, f"the Server read {pulled} bytes of a body it was told is too large"


def test_a_pairing_claim_without_a_length_is_read_only_to_its_limit(server):
    client, app = server
    claim = padded(json.dumps({"code_challenge": CHALLENGE}).encode(), 8 * PAIRING_LIMIT)
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests/pr-unknown/claim", claim,
                                     declared=False, limit=PAIRING_LIMIT)
    assert_too_large(status, body, PAIRING_LIMIT)
    assert pulled <= PAIRING_LIMIT + 1, f"the Server read {pulled} bytes, past the limit"


def test_a_json_body_without_a_length_is_read_only_to_the_default_limit(server):
    client, app = server
    status, body, pulled = send_body(client, app, MESSAGE_PATH, padded(b'{"content": "hello"}', 4 * JSON_LIMIT),
                                     declared=False, limit=JSON_LIMIT, chunk=64 * KIB, headers=_owner(app))
    assert_too_large(status, body, JSON_LIMIT)
    assert pulled <= JSON_LIMIT + 1, f"the Server read {pulled} bytes, past the limit"


def _runner_result(total: int) -> bytes:
    return padded(json.dumps({"id": "no-request", "ok": True, "value": "x"}).encode(), total)


def test_a_runner_result_without_a_length_is_read_only_to_its_limit(runners):
    """The result's limit applies to the stream itself, whatever the request carries."""
    client, app = runners
    status, body, pulled = send_body(client, app, "/runners/mac/results", _runner_result(RUNNER_LIMIT + 4 * MIB),
                                     declared=False, limit=RUNNER_LIMIT, chunk=MIB,
                                     headers=((b"authorization", b"Bearer not-the-runner-token"),))
    assert_too_large(status, body, RUNNER_LIMIT)
    assert pulled <= RUNNER_LIMIT + 1, f"the Server read {pulled} bytes, past the limit"


# At the limit every body is still read whole and reaches its handler.

@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_pairing_request_at_its_limit_reaches_the_handler(server, declared):
    client, app = server
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", _pairing_request(PAIRING_LIMIT),
                                     declared=declared, limit=PAIRING_LIMIT)
    assert status == 201, body[:300]
    assert pulled == PAIRING_LIMIT


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_json_body_at_the_default_limit_reaches_the_handler(server, declared):
    client, app = server
    status, body, pulled = send_body(client, app, MESSAGE_PATH, padded(b'{"content": "hello"}', JSON_LIMIT),
                                     declared=declared, limit=JSON_LIMIT, chunk=64 * KIB, headers=_owner(app))
    assert status == 404, body[:300]  # the handler ran: there is no such session
    assert pulled == JSON_LIMIT


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_runner_result_at_its_limit_reaches_the_handler(runners, declared):
    client, app = runners
    status, body, pulled = send_body(client, app, "/runners/mac/results", _runner_result(RUNNER_LIMIT),
                                     declared=declared, limit=RUNNER_LIMIT, chunk=MIB,
                                     headers=((b"authorization", b"Bearer not-the-runner-token"),))
    assert status == 401, body[:300]  # the handler ran: the token is not the runner's
    assert pulled == RUNNER_LIMIT


@pytest.mark.parametrize("too_long", [True, False], ids=["too long to convert", "leading zeros"])
def test_a_content_length_of_many_digits_is_judged_by_its_value(server, too_long):
    """A Content-Length too long to convert is over the limit (413, nothing read); leading zeros do not count."""
    client, app = server
    request = _pairing_request(128)
    length = b"9" * 5000 if too_long else b"0" * 30 + str(len(request)).encode()
    status, body, pulled = send_body(client, app, "/api/v1/pair/requests", request, declared=False,
                                     limit=PAIRING_LIMIT, headers=((b"content-length", length),))
    if too_long:
        assert_too_large(status, body, PAIRING_LIMIT)
        assert pulled == 0
    else:
        assert status == 201, body[:300]
