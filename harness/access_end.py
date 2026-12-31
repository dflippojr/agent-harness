"""Ends the work of a household member who is switched off, and of an App or device whose key is revoked.

The record in the main store (`enabled`, `revoked_at`) decides, and comes first: from its commit on, nothing of theirs
is created, starts, resumes or takes a place in the queue (`runner.access_ended`), also after a restart. Then their
active sessions are cancelled, and only then come the steps that are slow or can fail. A step that fails is logged and
named, and the others go on; ending the access once more finishes what is left.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable

from . import audit_context
from .principal import OWNER_USER_ID, session_user_id
from .runner import ACTIVE, access_ended

__all__ = ["AccessEnd", "access_ended"]

log = logging.getLogger("harness.access_end")

WORK_STEP = "stopping their work"
END_SECONDS = 30.0      # how long an answer waits for cancelled runs to finish their end, which goes on without it


class AccessEnd:
    def __init__(self, manager):
        self.m = manager
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._unfinished: set[str] = set()      # Apps whose last try left a step undone
        self._unrecorded: dict[str, set[str]] = {}      # cancelled sessions without their row in the log, by member

    def lock(self, who: str) -> asyncio.Lock:
        """Held while the access of a member (their user id) or an App (its id) is taken or given back."""
        return self._locks.setdefault(who, asyncio.Lock())

    async def member(self, user_id: str, actor_id: str = OWNER_USER_ID) -> list[str]:
        """End the work of a member who is switched off, and what gives them access. Returns the steps that failed."""
        m, failed = self.m, []
        self._unrecorded.setdefault(user_id, set()).update(await self._cancel(user_id=user_id))
        await self._step(failed, "closing their live streams", _soon, m.revoke_member_streams, user_id)
        await self._step(failed, "ending their web sign-ins", asyncio.to_thread, m.google_signin.member_disabled, user_id)
        await self._step(failed, "stopping their clones", asyncio.to_thread, m.member_clones.kill, user_id)
        await self._step(failed, "stopping their GitHub access", asyncio.to_thread, m.github_auth.member_disabled, user_id)
        await self._step(failed, "removing their stored keys", asyncio.to_thread, m.member_keys.purge, user_id)
        await self._ended(failed, user_id=user_id)
        await self._containers_ended(failed, user_id=user_id)
        await self._step(failed, "the audit record", asyncio.to_thread, self._record_stopped, actor_id, user_id)
        if WORK_STEP not in failed:     # it waits for their hosted runs, which may never end then
            await self._step(failed, "removing their CLI state", m.drop_owed_member_state, user_id)
        return failed

    def _record_stopped(self, actor_id: str, user_id: str) -> None:
        """One row for each cancelled session that has stopped. One that hasn't gets its row from a later try."""
        waiting = self._unrecorded.get(user_id, set())
        for sid in sorted(waiting):
            s = self.m.db.sessions.get_session(sid)
            if s is not None and s["status"] in ACTIVE:
                continue
            if s is not None:
                self.m.db.accounts.insert_audit(actor_id, user_id, "cancel", "ok")
            waiting.discard(sid)
        if not waiting:
            self._unrecorded.pop(user_id, None)

    async def app(self, app_id: str) -> tuple[int, list[str]]:
        """End the work of an App or device whose key is revoked. Returns how many sessions that were, and the steps
        that failed. Its data stays until its erasure."""
        failed: list[str] = []
        work = await self._cancel(app_id=app_id)
        await self._step(failed, "ending the sign-ins of its users", asyncio.to_thread,
                         self.m.end_user_logins.cancel_app, app_id)
        await self._ended(failed, app_id=app_id)
        await self._containers_ended(failed, app_id=app_id)
        retried = app_id in self._unfinished
        (self._unfinished.add if failed else self._unfinished.discard)(app_id)
        return len(work) or int(retried), failed

    async def leftovers(self, *, user_id: str = "", app_id: str = "") -> list[str]:
        """Before access is given back: cancel what is still active, so that it doesn't go on. A container that is still
        to be removed doesn't hold it up: the session's next run waits for that (`HostedRuns._take_over_stops`)."""
        failed: list[str] = []
        work = await self._cancel(user_id=user_id, app_id=app_id)
        if user_id:
            self._unrecorded.setdefault(user_id, set()).update(work)
        await self._ended(failed, user_id=user_id, app_id=app_id)
        if user_id:
            await self._step([], "the audit record", asyncio.to_thread, self._record_stopped, OWNER_USER_ID, user_id)
        return failed

    async def finish_members(self) -> None:
        """At the start of the server: what an earlier end of a member's access left. Their sessions end as they are
        resumed (`Runner._run`), and those of a revoked App too."""
        for account in self.m.db.accounts.list_accounts():
            user_id = account["user_id"]
            async with self.lock(user_id):
                current = self.m.db.accounts.account_by_id(user_id)
                if current is not None and not current.get("enabled", 1):
                    await self.member(user_id, audit_context.SYSTEM.actor_id)

    @staticmethod
    async def _step(failed: list[str], name: str, call: Callable[..., Awaitable], *args) -> None:
        try:
            await call(*args)
        except Exception:  # noqa: BLE001 - whatever ended one step, the others go on
            log.exception("ending an access: %s failed", name)
            if name not in failed:
                failed.append(name)

    def _active(self, user_id: str, app_id: str) -> list[str]:
        db = self.m.db
        if user_id:
            return [s["id"] for s in db.sessions.sessions_with_status(*ACTIVE, user_id=user_id)]
        if db.unread(app_id):       # nothing can be recorded about them: only a run that is still there can be ended
            return [sid for sid in db.app_session_ids(app_id) if sid in self.m.tasks]
        return [sid for sid in db.app_session_ids(app_id)
                if (s := db.sessions.get_session(sid)) is not None and s["status"] in ACTIVE]

    async def _cancel(self, *, user_id: str = "", app_id: str = "") -> list[str]:
        """Cancel every active session; returns their ids. The sessions are in another store than the record that ends
        the access: a write that read the record before is in that store's queue, so an empty write behind it comes
        first. Nothing waits between the look and the cancels."""
        db = self.m.db
        try:
            if not app_id or (not db.unread(app_id) and db.store_path(app_id).is_file()):
                await db.for_app(app_id).awrite(_nothing)
        except Exception:  # noqa: BLE001 - cancel what is known all the same; `_ended` looks again
            log.exception("ending an access: could not wait for the writes before it")
        try:
            work = self._active(user_id, app_id)
        except Exception:  # noqa: BLE001 - `_ended` names it
            log.exception("ending an access: could not list the sessions")
            return []
        for sid in work:
            self._cancel_one(sid)
        return work

    def _live(self, user_id: str, app_id: str) -> list[asyncio.Task]:
        """The runs of theirs that are not over: also one that saw the end of the access itself, and is ending."""
        live = []
        for sid, task in list(self.m.tasks.items()):
            s = self.m.db.whose(sid)
            if s is not None and _theirs(s, user_id, app_id):
                live.append(task)
        return live

    async def _containers_ended(self, failed: list[str], *, user_id: str = "", app_id: str = "") -> None:
        """A session is `cancelled` before the container of its hosted CLI or its sandbox has gone. Names the work as not
        stopped while one may still run. The server goes on trying to remove a CLI's; a sandbox's is tried here."""
        try:
            left = await self.m.runner.not_ended(lambda s: _theirs(s, user_id, app_id), self.m.db.whose)
        except Exception:  # noqa: BLE001 - not known to be stopped
            log.exception("ending an access: could not look at the containers")
            left = ["unknown"]
        if left:
            log.error("ending an access: a container of %d sessions may still run", len(left))
            if WORK_STEP not in failed:
                failed.append(WORK_STEP)

    def _cancel_one(self, sid: str) -> None:
        m = self.m
        task = m.tasks.get(sid)
        if task is None or task.done():
            m._spawn_task(sid, m.runner.cancel_idle(sid))
            return
        m.runner.user_cancelled.add(sid)
        task.cancel()

    async def _ended(self, failed: list[str], *, user_id: str = "", app_id: str = "") -> None:
        """Wait for the cancelled runs, and cancel once more what is active still: a run that was cancelled before its
        first step has recorded nothing."""
        for last in (False, True):
            try:
                if tasks := self._live(user_id, app_id):
                    await asyncio.wait(tasks, timeout=END_SECONDS)
                work = self._active(user_id, app_id)
            except Exception:  # noqa: BLE001 - not known to be stopped
                log.exception("ending an access: could not look at the sessions")
                failed.append(WORK_STEP)
                return
            if not work:
                return
            if not last:
                for sid in work:
                    self._cancel_one(sid)
        log.error("ending an access: %d sessions are still active", len(work))
        failed.append(WORK_STEP)


def _theirs(s: dict, user_id: str, app_id: str) -> bool:
    return session_user_id(s) == user_id if user_id else s.get("app_id") == app_id


def _nothing() -> None:
    """The empty write of `_cancel`."""


async def _soon(call: Callable, *args) -> None:
    call(*args)
