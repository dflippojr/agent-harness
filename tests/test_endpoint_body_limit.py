"""The inference endpoint refuses a request body over its limit before reading it all.

The request is sent straight to the ASGI app with a `receive` that counts the body bytes it hands over, so the test
sees how much the Server pulled, not only the status it answered. A body declared too large by Content-Length is
refused without reading it; a body sent without Content-Length is read only up to the limit.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from harness.api import create_app
from harness_modules.endpoint import service
from test_module_endpoint import endpoint_manager

PATH = "/v1/chat/completions"
CHUNK_BYTES = 2**20
CHUNK = b"x" * CHUNK_BYTES
LIMIT = service.MAX_BODY
OVER = LIMIT + 8 * CHUNK_BYTES


def _scope(host: bytes, key: str, headers: list[tuple[bytes, bytes]]) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": PATH, "raw_path": PATH.encode(), "root_path": "",
        "query_string": b"", "client": ("testclient", 50000), "server": ("testserver", 80),
        "headers": [(b"host", host), (b"authorization", f"Bearer {key}".encode()),
                    (b"content-type", b"application/json"), *headers],
    }


def _send_streamed(client: TestClient, app, key: str, headers: list[tuple[bytes, bytes]], total: int):
    """(status, response body, body bytes the app pulled) for a body of `total` bytes sent in 1 MiB chunks."""
    pulled = 0
    sent: list[dict] = []

    async def receive():
        nonlocal pulled
        if pulled >= total:
            return {"type": "http.disconnect"}
        chunk = CHUNK[:min(CHUNK_BYTES, total - pulled)]
        pulled += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": pulled < total}

    async def send(message):
        sent.append(message)

    async def run():
        host = f"127.0.0.1:{app.state.manager.cfg.port}".encode()  # a daemon address, as conftest rewrites to
        await app(_scope(host, key, headers), receive, send)

    client.portal.call(run)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], body, pulled


@pytest.fixture
def endpoint(tmp_path):
    m = endpoint_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        key = client.post("/keys", json={"name": "fake"}).json()["key"]
        yield client, app, key
    m.db.close()


def _assert_too_large(status: int, body: bytes) -> None:
    assert status == 413
    assert json.loads(body)["error"]["type"] == "request_too_large"


def test_a_body_declared_over_the_limit_is_refused_before_it_is_read(endpoint):
    client, app, key = endpoint
    status, body, pulled = _send_streamed(client, app, key, [(b"content-length", str(OVER).encode())], OVER)
    _assert_too_large(status, body)
    assert pulled == 0, f"the Server read {pulled} bytes of a body it was told is too large"


def test_a_body_without_a_length_is_read_only_up_to_the_limit(endpoint):
    client, app, key = endpoint
    status, body, pulled = _send_streamed(client, app, key, [], OVER)
    _assert_too_large(status, body)
    assert pulled <= LIMIT + CHUNK_BYTES, f"the Server read {pulled} bytes, past the limit"


def test_a_body_at_the_limit_is_still_read(endpoint):
    """Up to the limit the body is read and parsed as before: these bytes are not JSON, so the answer is the 400."""
    client, app, key = endpoint
    status, _, pulled = _send_streamed(client, app, key, [(b"content-length", str(LIMIT).encode())], LIMIT)
    assert status == 400
    assert pulled == LIMIT


@pytest.mark.parametrize("length", [b"12abc", b"-1", b"1_000", b"\xc2\xb2"])
def test_a_content_length_that_is_not_a_number_is_the_flavor_400(endpoint, length):
    client, app, key = endpoint
    status, body, pulled = _send_streamed(client, app, key, [(b"content-length", length)], 2)
    assert status == 400
    assert json.loads(body)["error"]["type"] == "invalid_request_error"
    assert pulled == 0
