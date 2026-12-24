"""Claims that last as long as the work started under them.

An operation that needs a session to itself (a rewind, a review, an erase) claims it for a block of code. Part of that
block runs in threads, and a thread goes on running when the task that waits for it is cancelled or fails. So the
claim keeps its own account of that work: every job handed to the event loop's default thread pool while a claim is
held (`asyncio.to_thread`, `loop.run_in_executor(None, ...)`, under any name, from any module, in the claiming task
or one it started) is recorded on the claim, and `held` releases the claim only when all of them have ended. That
holds however the block ends (normally, with an error, with one cancel or several) and however the claim was entered
(`async with`, or several on an `AsyncExitStack`).

The account is of the loop's default thread pool. A task that is meant to outlive the operation that starts it (a
session's run) is started in `outside()`, so that its threads are not the claim's.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
import weakref
from concurrent.futures import Future, ThreadPoolExecutor

_HELD: contextvars.ContextVar[tuple["_Work", ...]] = contextvars.ContextVar("harness_claims_held", default=())
_TRACKED_LOOPS: weakref.WeakSet = weakref.WeakSet()


class _Work:
    """The thread jobs started under one claim that have not ended yet."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: set[Future] = set()

    def add(self, job: Future) -> None:
        with self._lock:
            self._jobs.add(job)
        job.add_done_callback(self._drop)  # on the worker thread (or here, if the job is already over)

    def _drop(self, job: Future) -> None:
        with self._lock:
            self._jobs.discard(job)

    def running(self) -> list[Future]:
        with self._lock:
            return [job for job in self._jobs if not job.done()]

    async def ended(self) -> bool:
        """Wait until every job is over, through any cancel of the waiting task; True if there was one."""
        cancelled = False
        while jobs := self.running():
            waiter = asyncio.gather(*(asyncio.wrap_future(job) for job in jobs), return_exceptions=True)
            while not waiter.done():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    cancelled = True
        return cancelled


class _Pool(ThreadPoolExecutor):
    """The loop's default thread pool, which records each job on the claims held where it was submitted."""

    def submit(self, fn, /, *args, **kwargs):
        job = super().submit(fn, *args, **kwargs)
        for work in _HELD.get():
            work.add(job)
        return job


def _track_default_pool() -> None:
    loop = asyncio.get_running_loop()
    if loop not in _TRACKED_LOOPS:
        earlier = getattr(loop, "_default_executor", None)  # asyncio has no public way to read it
        loop.set_default_executor(_Pool(thread_name_prefix="asyncio"))
        _TRACKED_LOOPS.add(loop)
        if earlier is not None:
            earlier.shutdown(wait=False)  # its jobs, queued ones too, still finish; its idle threads end (#1184)


def outside() -> contextvars.Context:
    """A copy of the current context that holds no claim: the context for a task that goes on after the operation
    that starts it, which no claim of that operation should wait for."""
    context = contextvars.copy_context()
    context.run(_HELD.set, ())
    return context


@contextlib.asynccontextmanager
async def held(take, release):
    """Hold a claim for the block. `await take()` claims (or raises its refusal); `release()` gives the claim up, and
    is called exactly once, after every thread job started under the claim has ended. `release` is called even when
    `take` raised, because a cancelled `take` may still have claimed: it must be a no-op then if it did not.

    A cancel that arrives while the claim waits for its work is raised once the claim is released (an error from the
    block itself wins over it)."""
    _track_default_pool()
    work = _Work()
    cancelled = False
    try:
        await take()
        _HELD.set(_HELD.get() + (work,))
        try:
            yield
        finally:
            _HELD.set(tuple(w for w in _HELD.get() if w is not work))
            cancelled = await work.ended()
    finally:
        release()
    if cancelled:
        raise asyncio.CancelledError
