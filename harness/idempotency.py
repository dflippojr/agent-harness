"""A request that is sent again after its answer got lost is done once: the sender's `Idempotency-Key` (#462).

A new session, a new chat and a message to either take the header, from every sender: the owner, a member, an App or a
device. A retry with the same key and the same content gets the session as it is now (200, `Idempotency-Replayed:
true`) and starts nothing.

The store that holds the session keeps one row per key (migration 0058): the hash of the sender and the key, a digest
of the validated request and the session id, written in the transaction that inserts the session or its message. So a
crash after the commit still finds it, a refused request leaves no row, and of two requests at once the second one
finds the first's. Nothing of the prompt, message, context or tools is kept. A key is protected for `WINDOW_SECONDS`
from its first use, then reusable. Under a protected key: another request is 409 `idempotency_conflict`; a session that
was erased is 410 `idempotency_session_erased` (the erase clears the row's session id, leaving a tombstone until
expiry) and is never created again.

A key is its sender's alone: the hash holds who sent it, so the same key of somebody else is another key. The caller
is authenticated, and the session a message goes to is resolved for that caller, before a key is looked up.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Annotated

from fastapi import Header, Response
from pydantic import BaseModel

from .manager import HarnessError

HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotency-Replayed"
WINDOW_SECONDS = 24 * 3600
_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
CONFLICT = "idempotency_conflict"
ERASED = "idempotency_session_erased"
clock = time.time  # tests move it


def check_key(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise HarnessError(400, f"{HEADER} must be 1-128 ASCII letters, digits, hyphens or underscores",
                           "invalid_idempotency_key")
    return key


def key_hash(sender: str, key: str) -> str:
    """`sender` is an App's or device's id, a member's user id, or `owner`."""
    return hashlib.sha256(f"{sender}\0{key}".encode()).hexdigest()


def request_digest(body: dict) -> str:
    """A digest of every creation field (end user, tools, context and metadata included), independent of key order."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def new_record(sender: str, key: str, body: dict, op: str = "") -> dict:
    """The row to write with the session; the manager fills `session_id` and the insert sets the timestamps. `op` says
    what the request does. Then the digest holds it and the key too, and nobody can guess a short message from the
    digest: the key is not kept. An App's new session has none, so its keys from before `op` still replay."""
    if op:
        body = {"op": op, "key": key, "body": body}
    return {"key_hash": key_hash(sender, key), "request_digest": request_digest(body), "session_id": ""}


def replayed_session(store, record: dict) -> str | None:
    """The id of the session this key already created, or None when the key is free. Raises 409 for a different
    request and 410 when that session was erased. The insert uses its own current clock for cleanup and expiry."""
    row = store.sessions.find_idempotency_key(record["key_hash"], clock())
    if row is None:
        return None
    if row["request_digest"] != record["request_digest"]:
        raise HarnessError(409, f"this {HEADER} was already used for a different request", CONFLICT)
    if not row["session_id"] or store.sessions.get_session(row["session_id"]) is None:
        raise HarnessError(410, f"the session this {HEADER} created was erased; it is not created again",
                           ERASED)
    return row["session_id"]


def replayed_view(m, app_id: str, record: dict) -> dict | None:
    """The session of an earlier request with this key, as it is now; None when the key is free. `app_id` names the
    App whose store holds the sender's sessions, "" for the owner and members."""
    sid = replayed_session(m.db.for_app(app_id), record)
    if sid is None:
        return None
    session = m.db.sessions.get_session(sid)
    if session is None:  # erased since the look above
        raise HarnessError(410, f"the session this {HEADER} created was erased; it is not created again", ERASED)
    return session


def create(m, sender: str, key: str | None, op: str, body: BaseModel, start) -> tuple[dict, bool]:
    """`start(record)`, which creates a session of the owner or a member, under the sender's key (None: without one).
    Returns the session and whether an earlier request had created it. There is no await between the look and the
    insert, so of two creates at once the second one finds the first's row. A message with the key can be written in
    between, on the writer thread: `claim` refuses the create then."""
    if key is None:
        return start(None), False
    # Without the defaults: a field added later doesn't change the digest of a request that leaves it out.
    record = new_record(sender, check_key(key), body.model_dump(mode="json", exclude_defaults=True), op)
    session = replayed_view(m, "", record)
    return (start(record), False) if session is None else (session, True)


def claim(store, record: dict) -> None:
    """Record the key, in the write that creates the session. Raises 409 when another request has used it since the look
    before the write, and 410 when that one's session is erased by now."""
    replayed_session(store, record)
    store.sessions.insert_idempotency_key(record)


async def send(m, sid: str, content: str, sender: str, key: str | None, *, context=None) -> tuple[dict, bool]:
    """`Manager.send` under the sender's key (None: without one). Returns the session and whether an earlier request
    had sent this message."""
    if key is None:
        return await m.send(sid, content, context=context), False
    app_id = m.db.app_of(sid)
    store = m.db.for_app(app_id)
    record = {**new_record(sender, check_key(key), {"content": content}, f"message:{sid}"), "session_id": sid}
    # Before the checks of `Manager.send`: they are about a new message, and this one may have been sent.
    session = replayed_view(m, app_id, record)
    if session is not None:
        return session, True
    replayed = False

    def first() -> bool:  # again in the write: the first request with this key may have been at work until now
        nonlocal replayed
        replayed = replayed_session(store, record) is not None
        if not replayed:
            store.sessions.insert_idempotency_key(record)
        return not replayed
    session = await m.send(sid, content, context=context, first=first)
    return session, replayed


def answer(response: Response, session: dict, replayed: bool) -> dict:
    """Mark `response` as a replay when it is one; returns the session."""
    if replayed:
        response.status_code = 200
        response.headers[REPLAYED_HEADER] = "true"
    return session


# How the API document describes the key
_REPLAYED = {REPLAYED_HEADER: {"description": "`true` on a replay", "schema": {"type": "string"}}}
_CONFLICT = {"description": "A conflict, named by `error.code`. `idempotency_conflict`: the Idempotency-Key was used for "
                            "a different request in the last 24 hours."}


def create_responses(model=None) -> dict[int | str, dict]:
    """The `responses=` of a route that creates a session under a key; `model` is what it answers, if it has one."""
    return {
        200: {**({"model": model} if model else {}), "headers": _REPLAYED, "description":
              "A retry with the same Idempotency-Key and body: the session the first request created, as it is now, "
              "with `Idempotency-Replayed: true`. Nothing new starts."},
        201: {"description": "A new session."},
        409: _CONFLICT,
        410: {"description": "`idempotency_session_erased`: the session this Idempotency-Key created was erased; it is "
                             "not created again until the key expires."},
    }


def send_responses(model=None) -> dict[int | str, dict]:
    """The `responses=` of a route that sends a message under a key."""
    return {
        200: {**({"model": model} if model else {}), "headers": _REPLAYED, "description":
              "The session. On a retry with the same Idempotency-Key and content it comes with `Idempotency-Replayed: "
              "true`, and nothing is sent again."},
        409: _CONFLICT,
    }


CreateKey = Annotated[str | None, Header(alias=HEADER, description=(
    "Optional: 1-128 letters, digits, '-' or '_'. A retry with the same key and body within 24 hours returns the first "
    "request's session (200) instead of starting another."))]
SendKey = Annotated[str | None, Header(alias=HEADER, description=(
    "Optional: 1-128 letters, digits, '-' or '_'. A retry with the same key and content within 24 hours returns the "
    "session and sends nothing again."))]
