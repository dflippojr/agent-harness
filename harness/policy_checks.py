"""Policy decisions run on a small pool of their own, with bounded admission and one deadline each.

Deciding a tool call can match the owner's rule patterns against text the model chose, which may take up to the
decision's time limit (pattern_search). That work runs here rather than on the event loop or its default executor:

- at most `workers` threads (min(4, CPU count)), so the default executor's work is never queued behind it;
- at most `total` (32) decisions outstanding at once, and `per_session` (4) for one session; past either the call is
  denied at once, as busy;
- one deadline per decision, from the moment it is submitted, covering its wait in the queue, preparing patterns
  and matching them (pattern_search.Deadline); past it the call is denied with the time limit error;
- a decision keeps its place until its thread has really finished: cancelling the wait does not stop a thread that
  is already matching, so its place is given back only when that thread ends.

Every refusal is an undecided DENY (Decision.undecided), never an ALLOW.
"""
from __future__ import annotations

import asyncio
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

from .pattern_search import Budget, Deadline, SearchTimeLimit
from .policy import DENY, Decision

WORKERS = min(4, os.cpu_count() or 1)
TOTAL = 32
PER_SESSION = 4
UNDECIDED = "a policy rule could not be decided: "
BUSY = UNDECIDED + "policy checks are busy; try again shortly"


def undecided(reason: str) -> Decision:
    return Decision(DENY, reason, undecided=True)


class PolicyChecks:
    def __init__(self, workers: int | None = None, total: int = TOTAL, per_session: int = PER_SESSION):
        self.workers = workers or WORKERS
        self.total, self.per_session = total, per_session
        self._pool: ThreadPoolExecutor | None = None  # started on first use, again after close()
        self._lock = threading.Lock()
        self._by_session: dict[str, int] = {}
        self.outstanding = 0

    def _admit(self, sid: str) -> bool:
        with self._lock:
            if self.outstanding >= self.total or self._by_session.get(sid, 0) >= self.per_session:
                return False
            self.outstanding += 1
            self._by_session[sid] = self._by_session.get(sid, 0) + 1
            return True

    def _release(self, sid: str) -> None:
        with self._lock:
            self.outstanding -= 1
            left = self._by_session[sid] - 1
            if left:
                self._by_session[sid] = left
            else:
                del self._by_session[sid]

    async def decide(self, sid: str, work: Callable[[Budget], Decision]) -> Decision:
        """`work(budget)` on the pool, under one deadline from now; an undecided DENY when the queue is full, the
        deadline passes or a rule pattern is refused."""
        deadline = Deadline()
        if not self._admit(sid):
            return undecided(BUSY)
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(self.workers, thread_name_prefix="policy-check")
            pool = self._pool
        try:
            future: Future[Decision] = pool.submit(_run, work, deadline)
        except RuntimeError:  # closed between the two steps: the daemon is stopping
            self._release(sid)
            return undecided(BUSY)
        future.add_done_callback(lambda _f: self._release(sid))  # when the thread is done, or the job never started
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=deadline.remaining())
        except TimeoutError:  # a queued job is cancelled; a running one keeps its place until it ends
            return undecided(UNDECIDED + str(deadline.expired()))
        except (SearchTimeLimit, re.error) as e:
            return undecided(UNDECIDED + str(e))

    def close(self) -> None:
        """Stop the workers (a running match ends at its deadline); a later decision starts new ones."""
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


def _run(work: Callable[[Budget], Decision], deadline: Deadline) -> Decision:
    deadline.check()  # it waited in the queue past its deadline
    return work(deadline)
