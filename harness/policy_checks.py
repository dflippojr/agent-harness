"""Policy decisions run on a small pool of their own, with bounded admission and one deadline each.

Deciding a tool call can match the owner's rule patterns against text the model chose, which may take up to the
decision's time limit (pattern_search). That work runs here rather than on the event loop or its default executor:

- a fixed set of `workers` threads (min(4, CPU count)), started when the pool opens; submitting never starts one;
- a decision takes its admission tokens before it is queued: at most `total` (32) outstanding at once and
  `per_session` (4) for one session, past either the call is denied at once, as busy. The worker that takes it off
  the queue gives them back when it is done with it, whether it ran, raised or was cancelled first, and before the
  outcome is handed to the waiting decision;
- one deadline per decision, from the moment it is submitted, covering its wait in the queue and its matching
  (pattern_search.Deadline); past it the call is denied with the time limit error. Cancelling the wait does not
  stop a thread that is already matching, so its tokens stay taken until that thread ends;
- given the policy, a decision whose rule set has not been loaded yet, or has patterns due to be prepared again
  (Prepared.due), first loads it (Policy.load) as a job of its own, under the load limit, so the decision itself
  only matches;
- close() refuses new work at once (stopped) and lets the workers exit; open() starts new workers only once every
  old one has exited. If they are still running when its timeout passes, decisions stay refused and one background
  thread opens the pool once they have exited (unless close() is called again first); a decision never starts a
  thread. Close and open run one at a time, so no more than `workers` decisions ever run at once, across pools.

Every refusal is an undecided DENY (Decision.undecided), never an ALLOW.
"""
from __future__ import annotations

import asyncio
import itertools
import os
import queue
import re
import threading
import weakref
from collections.abc import Callable
from typing import Any
from concurrent.futures import Future
from functools import partial

from .pattern_search import Budget, Deadline, SearchTimeLimit
from . import policy as policy_module
from .policy import DENY, UNDECIDED, Decision

WORKERS = min(4, os.cpu_count() or 1)
TOTAL = 32
PER_SESSION = 4
JOIN_SECONDS = 5.0  # how long open() waits for the previous workers to exit
BUSY = UNDECIDED + "policy checks are busy; try again shortly"
STOPPED = UNDECIDED + "policy checks are stopped while the daemon stops or restarts"
PREPARING = UNDECIDED + "the policy's rule patterns are still being prepared; try again shortly"

_generations = itertools.count(1)


def undecided(reason: str) -> Decision:
    return Decision(DENY, reason, undecided=True)


class _Workers:
    """One generation of worker threads and its queue. An idle thread holds only the queue, so a dropped pool's
    finalizer can stop it."""

    def __init__(self, workers: int):
        # Not a queue.Queue: the finalizer may run on a worker that is inside get(), and its put() would wait for the
        # lock that worker holds. The admission tokens bound the length.
        self.queue: queue.SimpleQueue = queue.SimpleQueue()
        self.closed = False
        n = next(_generations)
        self.threads = [threading.Thread(target=_work, args=(self.queue,), name=f"policy-check-{n}-{i}", daemon=True)
                        for i in range(workers)]
        for thread in self.threads:
            thread.start()

    def close(self) -> None:
        """Refuse what is still queued (each item's tokens come back) and let every worker exit."""
        if not self.closed:
            self.closed = True
            for _ in self.threads:
                self.queue.put_nowait(None)

    def alive(self) -> bool:
        return any(t.is_alive() for t in self.threads)


def _work(q: queue.SimpleQueue) -> None:
    while True:
        item = q.get()
        if item is None:
            return
        future, work, deadline, workers, release = item
        deliver = None  # the outcome, handed to the waiting decision only after its token is back
        try:
            if workers.closed:
                deliver = future.cancel
            elif future.set_running_or_notify_cancel():  # else cancelled while queued: its wait ended
                try:
                    deadline.check()  # it waited in the queue past its deadline
                    deliver = partial(future.set_result, work(deadline))
                except BaseException as e:  # noqa: BLE001 - handed to the waiting decision
                    deliver = partial(future.set_exception, e)
        finally:
            release()  # before deliver: a caller that wakes on the outcome also sees the count
        if deliver is not None:
            deliver()
        # `release` refers to the pool: kept while waiting for the next item, it would keep a dropped pool alive.
        del item, future, work, deadline, workers, release, deliver


def _close_all(holder: list[_Workers]) -> None:
    for workers in holder:
        workers.close()


class PolicyChecks:
    def __init__(self, workers: int | None = None, total: int = TOTAL, per_session: int = PER_SESSION):
        self.workers = workers or WORKERS
        self.total, self.per_session = total, per_session
        self._lock = threading.Lock()  # tokens, and the current generation
        self._transition = threading.Lock()  # close and open, one at a time
        self._by_session: dict[str, int] = {}
        self.outstanding = 0
        self._current: list[_Workers] = [_Workers(self.workers)]  # the open generation, or the closed one
        self._reopen = False  # open() was asked for while the closed generation's workers were still running
        weakref.finalize(self, _close_all, self._current)

    def _release(self, sid: str) -> None:
        with self._lock:
            self.outstanding -= 1
            left = self._by_session[sid] - 1
            if left:
                self._by_session[sid] = left
            else:
                del self._by_session[sid]

    def _submit(self, sid: str, work: Callable[[Budget], Any], deadline: Deadline) -> Future | Decision:
        """Take the tokens and queue the decision, or the refusal; both under one lock, so close() cannot slip in
        between and leave a queued item no worker will take."""
        with self._lock:
            workers = self._current[0]
            if workers.closed:
                return undecided(STOPPED)
            if self.outstanding >= self.total or self._by_session.get(sid, 0) >= self.per_session:
                return undecided(BUSY)
            self.outstanding += 1
            self._by_session[sid] = self._by_session.get(sid, 0) + 1
            future: Future = Future()
            workers.queue.put_nowait((future, work, deadline, workers, lambda: self._release(sid)))
            return future

    async def decide(self, sid: str, work: Callable[[Budget], Decision], policy=None) -> Decision:
        """`work(budget)` on the pool, under one deadline from now; an undecided DENY when the pool is stopped or
        full, the deadline passes or a rule pattern is refused. With `policy`, its rule set is loaded first if no
        load has prepared it yet (see load)."""
        refused = await self.load(sid, policy) if policy is not None else None
        if refused is not None:
            return refused
        return await self._run(sid, work, Deadline())

    async def load(self, sid: str, policy) -> Decision | None:
        """Prepare `policy`'s rule patterns on the pool, as a job of its own, unless a load has already and none of
        them is due to be prepared again (Policy.loaded). None when they are ready; an undecided DENY when the pool
        refuses the job or the load does not finish in time (it goes on, and what it prepares is kept for the next
        decision)."""
        loaded = getattr(policy, "loaded", None)
        if loaded is None or loaded() is not None:
            return None

        def load(_budget: Budget) -> None:
            policy.load()

        outcome = await self._run(sid, load, Deadline(policy_module.LOAD_SECONDS + 1.0))
        if outcome is None:
            return None
        return outcome if outcome.reason in (BUSY, STOPPED) else undecided(PREPARING)

    async def _run(self, sid: str, work: Callable[[Budget], Any], deadline: Deadline) -> Any:
        submitted = self._submit(sid, work, deadline)
        if isinstance(submitted, Decision):
            return submitted
        try:
            return await asyncio.wait_for(asyncio.wrap_future(submitted), timeout=deadline.remaining())
        except TimeoutError:  # a queued decision is cancelled; a running one keeps its tokens until it ends
            return undecided(UNDECIDED + str(deadline.expired()))
        except (SearchTimeLimit, re.error) as e:
            return undecided(UNDECIDED + str(e))

    def close(self) -> None:
        """Refuse new decisions from now on and let the workers exit (a running match ends at its deadline)."""
        with self._transition:
            with self._lock:
                self._reopen = False
                self._current[0].close()

    def open(self, timeout: float = JOIN_SECONDS) -> bool:
        """Accept decisions again on new workers, once the closed pool's workers have exited (waiting up to
        `timeout`). False if some are still running: decisions stay refused, and the pool opens as soon as a
        decision finds them all gone. A pool that is open already stays as it is."""
        with self._transition:
            old = self._current[0]
            if not old.closed:
                return True
            for thread in old.threads:
                thread.join(max(0.0, timeout))
            if old.alive():
                if not self._reopen:
                    self._reopen = True
                    threading.Thread(target=self._reopen_when_gone, args=(old,), name="policy-check-reopen",
                                     daemon=True).start()
                return False
            self._start_fresh()
            return True

    def _start_fresh(self) -> None:
        fresh = _Workers(self.workers)
        with self._lock:
            self._current[0] = fresh
            self._reopen = False

    def _reopen_when_gone(self, old: _Workers) -> None:
        """Open the pool once the closed generation's workers have exited, unless close() came again first."""
        for thread in old.threads:
            thread.join()
        with self._transition:
            if self._reopen and self._current[0] is old:
                self._start_fresh()
