"""Keeps three secrets of a request's address out of uvicorn's log, which writes the path with its query: an event
stream's ticket, the token of a one-tap approval link and Google's answer to a sign-in.

The value goes, the line stays: status, the rest of the path and the other parameters can be read as before.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote, unquote_plus

from .google_signin import CALLBACK_PATH

REDACTED = "[redacted]"
SECRET_PARAMETERS = frozenset({"ticket"})  # an event stream's ticket (harness/apps.py), on whatever path it was sent
# `/a/{token}/{decision}` (harness/api.py). uvicorn writes the path as it was sent, so a slash or the `a` may be
# percent-encoded. A path that no route takes is covered too.
_SLASH = "(?:/|%2[Ff])"
APPROVAL_LINK = re.compile(f"({_SLASH}+(?:a|%61){_SLASH}+)(?:(?!{_SLASH}).)+")
LOGGERS = ("uvicorn.access", "uvicorn.error", "uvicorn")


class RedactQuery(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact(arg) for arg in record.args)
        record.msg = redact(record.msg)
        return True


def redact(value):
    """`value`, or if it is text, the same text without the secrets of the addresses in it."""
    if not isinstance(value, str):
        return value
    return " ".join(_redact_address(word) for word in value.split(" "))


def _redact_address(address: str) -> str:
    path, mark, query = address.partition("?")
    if link := APPROVAL_LINK.match(path):
        path = f"{link[1]}{REDACTED}{path[link.end():]}"
    if not mark:
        return path
    if unquote(path).endswith(CALLBACK_PATH):  # Google's code and state, or its error
        return f"{path}?{REDACTED}"
    return f"{path}?{'&'.join(map(_redact_parameter, query.split('&')))}"


def _redact_parameter(parameter: str) -> str:
    name, equals, _ = parameter.partition("=")
    # The name as the app reads it, so also when it is percent-encoded.
    return f"{name}={REDACTED}" if equals and unquote_plus(name) in SECRET_PARAMETERS else parameter


def install() -> None:
    for name in LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactQuery) for f in logger.filters):
            logger.addFilter(RedactQuery())
