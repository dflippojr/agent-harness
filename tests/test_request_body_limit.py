"""A JSON body read by hand (request_body.json_body) is read only up to its limit.

The routes that read their body by hand take a few short fields (a pairing verifier, a login code, a key). A body
past the limit is treated like any body that is not acceptable JSON (None), and the request's `receive` counts how
many bytes were pulled, so the test sees that the rest was never read.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from starlette.requests import Request

from harness import request_body

CHUNK_BYTES = 2**20
CHUNK = b" " * CHUNK_BYTES


def _request(headers: list[tuple[bytes, bytes]], body: bytes, total: int):
    """(a Request whose body is `body` padded with spaces to `total` bytes, a function giving the bytes pulled)."""
    pulled = 0
    data = body + b" " * (total - len(body))

    async def receive():
        nonlocal pulled
        if pulled >= total:
            return {"type": "http.disconnect"}
        chunk = data[pulled:pulled + CHUNK_BYTES]
        pulled += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": pulled < total}

    scope = {"type": "http", "method": "POST", "path": "/", "headers": headers, "query_string": b""}
    return Request(scope, receive), lambda: pulled


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
def test_a_hand_read_json_body_over_the_limit_is_not_read_past_it(declared):
    total = 8 * CHUNK_BYTES
    headers = [(b"content-length", str(total).encode())] if declared else []
    request, pulled = _request(headers, json.dumps({"code": "abc"}).encode(), total)
    assert asyncio.run(request_body.json_body(request)) is None
    assert pulled() <= (0 if declared else CHUNK_BYTES), f"read {pulled()} bytes of an oversized body"


def test_a_short_hand_read_json_body_is_still_parsed():
    body = json.dumps({"code_verifier": "v" * 64}).encode()
    request, _ = _request([(b"content-length", str(len(body)).encode())], body, len(body))
    assert asyncio.run(request_body.json_body(request)) == {"code_verifier": "v" * 64}
