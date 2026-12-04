"""A JSON body read by hand (request_body.json_body) is read only up to its limit.

The routes that read their body by hand take a few short fields (a pairing verifier, a login code, a key). A body
past the limit is treated like any body that is not acceptable JSON (None), and the request's `receive` counts how
many bytes were pulled, so the test sees that the rest was never read.
"""
from __future__ import annotations

import asyncio
import json
import tracemalloc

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


LIMIT = 4 * CHUNK_BYTES
OVERHEAD = 64 * 1024  # the event loop, the request and its stream


def _events_request(headers: list[tuple[bytes, bytes]], chunks: list[bytes]):
    """A Request whose body arrives as exactly these ASGI events (the chunks are built by the caller)."""
    pending = list(chunks)

    async def receive():
        if not pending:
            return {"type": "http.disconnect"}
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    scope = {"type": "http", "method": "POST", "path": "/", "headers": headers, "query_string": b""}
    return Request(scope, receive)


BUFFER_CASES = {
    "one event past the limit, no Content-Length": ([], [b"x" * (4 * LIMIT)]),
    "a small Content-Length, then a large event": ([(b"content-length", b"10")], [b"x" * (4 * LIMIT)]),
    "an accepted prefix, then an event past the limit": ([], [b"x" * (LIMIT - 10), b"y" * CHUNK_BYTES]),
}


@pytest.mark.parametrize("case", list(BUFFER_CASES))
def test_a_body_past_the_limit_is_refused_without_buffering_past_it(case):
    """Peak memory traced while reading stays within the limit (plus the reader's own small overhead): the buffer
    holds at most the accepted part, and the event that would cross the limit is never copied in."""
    headers, chunks = BUFFER_CASES[case]
    request = _events_request(headers, chunks)
    tracemalloc.start()
    try:
        with pytest.raises(request_body.BodyTooLarge):
            asyncio.run(request_body.read_limited(request, LIMIT))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < LIMIT + OVERHEAD, f"reading allocated {peak} bytes at its peak, past the {LIMIT}-byte limit"


def test_a_body_in_several_events_up_to_the_limit_is_read_whole():
    chunks = [b"a" * CHUNK_BYTES, b"b" * CHUNK_BYTES, b"c" * (LIMIT - 2 * CHUNK_BYTES)]
    assert asyncio.run(request_body.read_limited(_events_request([], chunks), LIMIT)) == b"".join(chunks)


def _traced_peak(read, request) -> tuple[object, int]:
    tracemalloc.start()
    try:
        result = asyncio.run(read(request))
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_many_small_events_up_to_the_limit_are_kept_in_one_buffer():
    """A body sent as one-byte events is kept in one growing buffer, not as a list of fragments: beyond what
    streaming the same events costs with nothing kept, reading allocates a small multiple of the body itself."""
    limit = 64 * 1024

    async def keep_nothing(request):
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
        return size

    _, baseline = _traced_peak(keep_nothing, _events_request([], [b"x"] * limit))
    body, peak = _traced_peak(lambda request: request_body.read_limited(request, limit),
                              _events_request([], [b"x"] * limit))
    assert body == b"x" * limit
    assert peak - baseline < 3 * limit, f"reading {limit} one-byte events allocated {peak - baseline} bytes more"
