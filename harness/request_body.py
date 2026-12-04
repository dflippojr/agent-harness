"""Reading a JSON request body by hand (#930, #965).

`json.loads` reports most malformed bodies as `ValueError` (bad syntax, invalid UTF-8, an integer too long to
convert), but a deeply nested body such as `[[[...]]]` exhausts the parser's recursion limit and raises
`RecursionError` instead. A route that catches only `ValueError` turns that body into a 500. Every request-body parse
catches `BODY_PARSE_ERRORS` (a module under harness_modules/, which imports only `harness.modules`, spells out the same
tuple); tests/test_request_body_parse.py audits the source for it.

`read_limited` reads a body only up to a size: a declared Content-Length over it is refused before any byte is read,
and a body sent without one (or with a Content-Length that undercounts it) is read event by event and refused at
the first event that would take it past the limit, before that event is kept.

Every request body is also limited while it streams in, by its route (harness/body_limit.py): JSON_BODY_BYTES unless
the route sets its own limit, UNAUTHENTICATED_BODY_BYTES for the pairing routes that take no token. `read_limited`
reports that limit's refusal as BodyTooLarge, like its own."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:   # the runner imports this through mcp_server and stays free of the web stack (test_tracing)
    from fastapi import Request

BODY_PARSE_ERRORS: tuple[type[Exception], ...] = (ValueError, RecursionError)
HAND_READ_BODY_BYTES = 64 * 1024  # the bodies read by hand hold a few short fields: a verifier, a code, a key
JSON_BODY_BYTES = 2**20  # every request body unless its route sets its own limit
UNAUTHENTICATED_BODY_BYTES = 64 * 1024  # the pairing routes an App or runner calls before it has a token


class BodyTooLarge(Exception):
    """The request body is, or says it is, longer than the limit."""


async def read_limited(request: Request, limit: int) -> bytes:
    """The raw body, at most `limit` bytes. BodyTooLarge past the limit; ValueError for a Content-Length that is not a
    plain decimal number."""
    from starlette.exceptions import HTTPException  # here, not at import: see TYPE_CHECKING above
    declared = request.headers.get("content-length")
    if declared is not None:
        declared = declared.strip()
        if not (declared.isascii() and declared.isdigit()):
            raise ValueError("Content-Length is not a number")
        if int(declared) > limit:
            raise BodyTooLarge
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(chunk) > limit - len(body):  # checked before keeping it: an event past the limit is never copied
                raise BodyTooLarge
            body += chunk  # one growing buffer: many small events cost no more than one large one
    except HTTPException as e:  # the route's own limit (413) may refuse an event before this loop sees it
        if e.status_code != 413:
            raise
        raise BodyTooLarge from e
    return bytes(body)


async def json_body(request: Request, limit: int = HAND_READ_BODY_BYTES) -> Any:
    """The parsed JSON body, or None when the body is not JSON or is longer than `limit` (read no further than that).
    A caller that needs an object checks the type."""
    try:
        return json.loads(await read_limited(request, limit))
    except (*BODY_PARSE_ERRORS, BodyTooLarge):
        return None
