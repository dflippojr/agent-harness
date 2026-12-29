"""Event fan-out. Persisted events carry a `seq`; ephemeral ones (token deltas, queue moves) don't."""

from __future__ import annotations

import asyncio

from .db import Database


class Subscription:
    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        # Set when a persisted event didn't fit; the reader re-reads from the DB by seq.
        self.overflowed = False
        # Set when the session was deleted: the reader stops, and sends nothing of what still waits in the queue.
        self.ended = False


class EventBus:
    """Subscribers register per session id, or under "*" for every session (the session list, notifications)."""

    def __init__(self, db: Database):
        self.db = db
        self._subs: dict[str, set[Subscription]] = {}
        self._listeners: list = []

    def add_listener(self, fn) -> None:
        """fn(event) is called synchronously for every persisted event. It must not block."""
        self._listeners.append(fn)

    def emit(self, sid: str, type_: str, data: dict) -> dict:
        """Persist and publish. Inside a `db.write(fn)` transaction, subscribers and listeners hear of the event
        only after the commit, in the thread that called `write` (never on the writer thread)."""
        event = self.db.sessions.insert_event(sid, type_, data)
        self.db.after_commit(lambda: self._deliver(sid, event))
        return event

    async def aemit(self, sid: str, type_: str, data: dict) -> dict:
        """`emit` for the event loop: the insert runs on the writer thread while the loop keeps going. Publishes
        on the loop once committed, even if the caller is cancelled meanwhile."""
        return await self.db.for_session(sid).awrite(self.emit, sid, type_, data)

    def _deliver(self, sid: str, event: dict) -> None:
        self._publish(sid, event)
        for fn in self._listeners:
            fn(event)

    def ephemeral(self, sid: str, type_: str, data: dict) -> None:
        self._publish(sid, {"seq": None, "session_id": sid, "type": type_, "data": data})

    def _publish(self, sid: str, event: dict) -> None:
        subs = list(self._subs.get(sid, ()))
        if event["seq"] is not None or event["type"] == "queue":  # token deltas stay per-session
            subs += list(self._subs.get("*", ()))
        for sub in subs:
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                if event["seq"] is not None:
                    sub.overflowed = True

    def subscribe(self, sid: str) -> Subscription:
        sub = Subscription()
        self._subs.setdefault(sid, set()).add(sub)
        return sub

    def end(self, sid: str) -> None:
        """Session `sid` was deleted: end the streams that follow it. Call it on the event loop, which they run on."""
        for sub in self._subs.pop(sid, ()):
            sub.ended = True
            if sub.queue.empty():  # a reader waits only for an empty queue
                sub.queue.put_nowait(None)

    def unsubscribe(self, sid: str, sub: Subscription) -> None:
        self._subs.get(sid, set()).discard(sub)
