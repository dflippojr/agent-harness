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
from collections.abc import Iterator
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


WALK_ITEMS = 2**16
"""The most items (a list entry, or an object entry: its key with its value) the walk looks at. A body of at most this
many items is walked to the end; one of more is refused as a whole. It counts items, not time, so a body is refused or
taken the same way on any host. With the default 8 MiB C stack it is above the deepest nesting the parser accepts
(about 58,000 on Python 3.14, 10,000 on 3.12 and 3.13), so there a body that is only deep is always walked to the end.
On 3.14 the parser's limit follows the thread's C stack: with a larger stack a narrow body nested deeper than this is
refused as a whole too. A body of 64 KiB or less holds fewer items than this (each takes two bytes at least), so the
unauthenticated routes always name the string; the walk costs a few milliseconds at most, however large the body."""


class RefusedBody(json.JSONDecodeError):
    """A decoded body refused for what its strings hold. `loc` is the path to the string (object keys and list
    indexes; for an object key, the key itself is the last step), empty for the body as a whole, and `text` the string,
    None when the body holds more than WALK_ITEMS items and the walk stopped before it found one."""

    def __init__(self, message: str, loc: tuple[str | int, ...], text: str | None):
        super().__init__(message, "", 0)  # no doc: it is never echoed back
        self.loc, self.text = loc, text


class UnpairedSurrogate(RefusedBody):
    """A string in the decoded body holds an unpaired surrogate."""

    def __init__(self, loc: tuple[str | int, ...], text: str | None):
        super().__init__("a string holds an unpaired surrogate" if text is not None else
                         f"a string holds an unpaired surrogate (the body has over {WALK_ITEMS} items: not named)",
                         loc, text)


class UncheckedBody(RefusedBody):
    """A body nested too deep for the check at C speed and too large for the walk: its strings could not be checked
    for unpaired surrogates."""

    def __init__(self) -> None:
        super().__init__(f"the body nests too deep and has over {WALK_ITEMS} items: its strings could not be checked "
                         "for an unpaired surrogate", (), None)


class _OverBudget(Exception):
    """The walk reached WALK_ITEMS before it found an unpaired surrogate."""


def _holds_surrogate(text: str) -> bool:
    return not text.isascii() and _SURROGATE.search(text) is not None



def unpaired_surrogate(value: Any, limit: int = WALK_ITEMS) -> UnpairedSurrogate | None:
    """The refusal for the first string, in document order, that holds an unpaired surrogate; None when none does.
    The walk keeps one iterator for each open container, not a frame for each item, so it holds memory in proportion
    to the depth, never the width, and a body nested as deep as the parser allows is walked without recursion. The
    path is built only for the string it finds. It looks at `limit` items at most: it raises _OverBudget when the body
    holds more, as soon as it takes the item past the limit and before it looks at that item."""
    if isinstance(value, str):
        return UnpairedSurrogate((), value) if _holds_surrogate(value) else None
    if not isinstance(value, (dict, list)):
        return None
    path: list[str | int] = []            # the steps to the innermost open container
    stack = [_children(value)]            # one iterator over (step, child) per open container
    left = limit
    while stack:
        item = next(stack[-1], None)      # an item is a (step, child) pair, never None
        if item is None:                  # this container is done
            stack.pop()
            if path:
                path.pop()
            continue
        if not left:                      # only an item that is there counts: a body of `limit` items is walked
            raise _OverBudget
        left -= 1
        step, child = item
        if isinstance(step, str) and _holds_surrogate(step):  # an object key, before its value
            return UnpairedSurrogate((*path, step), step)
        if isinstance(child, str):
            if _holds_surrogate(child):
                return UnpairedSurrogate((*path, step), child)
        elif isinstance(child, (dict, list)):
            path.append(step)
            stack.append(_children(child))
    return None


def _children(item: dict[str, Any] | list[Any]) -> Iterator[tuple[str | int, Any]]:
    return iter(item.items()) if isinstance(item, dict) else enumerate(item)


def loads_body(raw: bytes | str) -> Any:
    """`json.loads` for a request body, refusing one that holds an unpaired surrogate (UnpairedSurrogate).

    Encoding the decoded value back to UTF-8 is a check at C speed: it writes every string (keys too) as it is, so
    it fails on an unpaired surrogate and on nothing else a decoded body holds. A body it takes holds none and is not
    walked. The walk runs only when it fails, to name the string, or when the body nests deeper than the encoder
    allows (on Python 3.14 the encoder stops at about half the parser's depth), to decide. It looks at WALK_ITEMS
    items at most: a body of more is refused as a whole, one known to hold a surrogate is refused without naming the string, and one nested
    too deep to know is refused as UncheckedBody."""
    value = json.loads(raw)
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except ValueError:   # UnicodeEncodeError: some string holds an unpaired surrogate
        known = True
    except RecursionError:
        known = False
    try:
        refusal = unpaired_surrogate(value)
    except _OverBudget:
        raise (UnpairedSurrogate((), None) if known else UncheckedBody()) from None
    if refusal is not None:
        raise refusal from None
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
