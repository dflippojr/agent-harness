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
reports that limit's refusal as BodyTooLarge, like its own.

`loads_body` is the one JSON decoding step for request bodies: `json.loads`, then a refusal of any string (a value or
an object key, at any depth) that holds a surrogate code point. `json` joins an escaped surrogate pair into the one
character it stands for, so a surrogate left in a decoded string is unpaired: it came from a lone `\\ud800`-style
escape, or from the UTF-8 bytes of a surrogate, which `json.loads` decodes with `surrogatepass`. No such string can be
stored or sent on as UTF-8. The refusal, UnpairedSurrogate, is a `json.JSONDecodeError` and so a ValueError: every
hand-read body treats it as malformed, and the route class (harness/body_limit.py) answers it with a 422."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:   # the runner imports this through mcp_server and stays free of the web stack (test_tracing)
    from fastapi import Request

BODY_PARSE_ERRORS: tuple[type[Exception], ...] = (ValueError, RecursionError)
HAND_READ_BODY_BYTES = 64 * 1024  # the bodies read by hand hold a few short fields: a verifier, a code, a key
JSON_BODY_BYTES = 2**20  # every request body unless its route sets its own limit
UNAUTHENTICATED_BODY_BYTES = 64 * 1024  # the pairing routes an App or runner calls before it has a token


_SURROGATE = re.compile("[\ud800-\udfff]")


class BodyTooLarge(Exception):
    """The request body is, or says it is, longer than the limit."""


class UnpairedSurrogate(json.JSONDecodeError):
    """A string in the decoded body holds an unpaired surrogate. `loc` is the path to it (object keys and list
    indexes; for an object key, the key itself is the last step) and `text` the string."""

    def __init__(self, loc: tuple[str | int, ...], text: str):
        super().__init__("a string holds an unpaired surrogate", "", 0)  # no doc: it is never echoed back
        self.loc, self.text = loc, text


def _holds_surrogate(text: str) -> bool:
    return not text.isascii() and _SURROGATE.search(text) is not None


def unpaired_surrogate(value: Any) -> UnpairedSurrogate | None:
    """The refusal for the first string, in document order, that holds an unpaired surrogate; None when none does.
    The walk keeps its own stack, so a body nested as deep as the parser allows is walked without recursion, and
    each step keeps only a link to its parent: the path is built for the string it finds, never for the others."""
    stack: list[tuple[Any, Any, bool]] = [(None, value, False)]  # (path node, item, whether its key is checked)
    while stack:
        node, item, keyed = stack.pop()
        if keyed and _holds_surrogate(node[1]):
            return UnpairedSurrogate(_path(node), node[1])
        if isinstance(item, str):
            if _holds_surrogate(item):
                return UnpairedSurrogate(_path(node), item)
        elif isinstance(item, dict):
            stack.extend(((node, key), child, True) for key, child in reversed(item.items()))
        elif isinstance(item, list):
            stack.extend(((node, index), item[index], False) for index in range(len(item) - 1, -1, -1))
    return None


def _path(node: Any) -> tuple[str | int, ...]:
    steps: list[str | int] = []
    while node is not None:
        node, step = node
        steps.append(step)
    return tuple(reversed(steps))


def loads_body(raw: bytes | str) -> Any:
    """`json.loads` for a request body, refusing one that holds an unpaired surrogate (UnpairedSurrogate)."""
    value = json.loads(raw)
    refusal = unpaired_surrogate(value)
    if refusal is not None:
        raise refusal
    return value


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
        return loads_body(await read_limited(request, limit))
    except (*BODY_PARSE_ERRORS, BodyTooLarge):
        return None
