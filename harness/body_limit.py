"""Every route's request body is limited while it streams in, before a handler or a body model sees any of it.

FastAPI reads the whole body for a route with a body model (or a form) before the handler runs, so a check in the
handler comes too late. `LimitedRoute` is the app's route class: it wraps each route's ASGI app so that the route's
`receive` refuses a Content-Length over the limit before reading anything, counts every event of a body sent without
one (or with one that undercounts it), and stops at the first event that takes it past the limit. Past the limit the
request ends in a 413 that names the limit (`too_large_response`); `request_body.read_limited` reports it as
BodyTooLarge, so the routes that read by hand answer as they always did.

The limit is the route's `body_limit` (set with the `body_limit` decorator), read when the request arrives, so it may
follow a setting: a number of bytes, or a function of the request giving one. The function may also refuse the request
by raising a HarnessError, which is answered before any of the body is read. Without a limit a route takes
JSON_BODY_BYTES. The wrapper sits inside the routing, below the HTTP middleware, so its 413 reaches the handler and
the error handlers as it was raised.

A route with a body model decodes its JSON body with `request_body.loads_body`, the body read through that same
limit: a body holding an unpaired surrogate in any string, a value or an object key at any depth, is refused before
validation with a 422 in the shape of the model's own errors (type `string_unicode`, the path to the string as `loc`,
the string as `input`, each within the bounds of harness/validation_errors.py), so the handler never runs and nothing
is stored or sent on. A body too large for the walk that names the string (`request_body.WALK_ITEMS`) gets the same
422 for the body as a whole: `loc` `["body"]`, no input. One nested too deep to be checked at
all gets a `json_invalid` 422 at `["body"]`.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from fastapi.utils import create_model_field
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .request_body import JSON_BODY_BYTES, RefusedBody, UnpairedSurrogate, loads_body
from .response_docs import BodyTooLargeResponse

BODY_LIMIT_ATTR = "body_limit"
UNICODE_MESSAGE = "Input should be a valid string, unable to parse raw data as a unicode string"  # pydantic's own
UNNAMED_MESSAGE = "A string in the body holds an unpaired surrogate; the body is too large to name which"
UNCHECKED_MESSAGE = "The body nests too deep and is too large to check its strings for an unpaired surrogate"
TOO_LARGE_DOC = "The request body is larger than this route's limit"
_MAX_LENGTH_DIGITS = 18  # longer Content-Length values are larger than any limit (and than int() converts freely)
Limit = int | Callable[[Request], int]


class BodyLimitExceeded(HTTPException):
    """The request body is, or says it is, longer than its route's limit."""

    def __init__(self, limit: int):
        super().__init__(413, f"the request body is larger than the {limit}-byte limit for this route")
        self.limit = limit


def body_limit(limit: Limit) -> Callable[[Any], Any]:
    """Decorator: the route's body limit, in bytes or as a function of the request, in place of JSON_BODY_BYTES."""
    def mark(fn):
        setattr(fn, BODY_LIMIT_ATTR, limit)
        return fn
    return mark


def limit_of(endpoint: Any, request: Request) -> int:
    limit: Limit = getattr(endpoint, BODY_LIMIT_ATTR, JSON_BODY_BYTES)
    return limit(request) if callable(limit) else limit


def _declared_length(scope: Scope) -> int | None:
    """The Content-Length as a plain decimal number, or None (absent or malformed: then only the count decides). A
    number too long to convert is over every limit."""
    for name, value in scope.get("headers") or ():
        if name.lower() == b"content-length":
            text = value.strip().lstrip(b"0") or b"0"
            if not text.isdigit():
                return None
            return int(text) if len(text) <= _MAX_LENGTH_DIGITS else 10**_MAX_LENGTH_DIGITS
    return None


class _LimitedBody:
    def __init__(self, app: ASGIApp, endpoint: Any):
        self.app, self.endpoint = app, endpoint

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = limit_of(self.endpoint, Request(scope))
        declared = _declared_length(scope)
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            if declared is not None and declared > limit:
                raise BodyLimitExceeded(limit)  # before reading any of it
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyLimitExceeded(limit)  # this event is never handed on
            return message

        await self.app(scope, limited_receive, send)


class _CheckedRequest(Request):
    """A request whose JSON body is decoded by `loads_body`: the decoding FastAPI runs for a body model."""

    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            self._json = loads_body(await self.body())
        return self._json


def _refusal_error(refusal: RefusedBody) -> RequestValidationError:
    if not isinstance(refusal, UnpairedSurrogate):   # UncheckedBody: there may be no surrogate at all
        kind, message = "json_invalid", UNCHECKED_MESSAGE
    else:
        kind, message = "string_unicode", UNICODE_MESSAGE if refusal.text is not None else UNNAMED_MESSAGE
    return RequestValidationError([{"type": kind, "loc": ("body", *refusal.loc), "msg": message,
                                    "input": refusal.text}])


class LimitedRoute(APIRoute):
    """An APIRoute whose request body is limited while it streams in (see the module docstring). A route with a body
    model or form documents the 413; one that reads its body by hand answers in its own way and does not."""

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any):
        super().__init__(path, endpoint, **kwargs)
        self.app = _LimitedBody(self.app, endpoint)
        if self.body_field is not None and 413 not in self.responses:
            self.responses = {**self.responses, 413: {"model": BodyTooLargeResponse, "description": TOO_LARGE_DOC}}
            self.response_fields = {**self.response_fields, 413: create_model_field(
                name=f"Response_413_{self.unique_id}", type_=BodyTooLargeResponse, mode="serialization")}

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()

        async def checked(request: Request) -> Response:
            try:
                return await handler(_CheckedRequest(request.scope, request.receive))
            except RequestValidationError as e:  # FastAPI reports a JSONDecodeError as a decode error at a position
                if isinstance(e.__cause__, RefusedBody):
                    raise _refusal_error(e.__cause__) from None
                raise
        return checked


def too_large_response(_request: Request, exc: Exception) -> JSONResponse:
    """The 413, in the daemon's error shape."""
    message = exc.detail if isinstance(exc, HTTPException) else "the request body is too large"
    return JSONResponse({"detail": message, "error": {"code": "payload_too_large", "message": message,
                                                      "retryable": False}}, status_code=413)
