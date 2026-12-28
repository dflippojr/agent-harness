"""Deadlines for tests that wait on a session, scaled for slow runners (issue #312).

A wait returns as soon as its condition holds, so a generous deadline costs nothing on a fast machine. The deadline
only decides how long a broken run takes to fail. Hosted CI runners and coverage runs are several times slower than
a dev box, so the deadline grows there. Set HARNESS_TEST_TIMEOUT_SCALE to override the factor.

The product often looks again by itself, whether or not it was signalled. A wait that outlasts such a look passes
although the signal was lost, so before you scale a wait, find out what it sits on. Then either
- keep the limit below the next look, at four times its length too: a test that decides an approval waits `scaled(5)`; or,
  where that would be too short for a busy computer,
- put the look off for the length of the test (LOOKS_NO_MORE), so that only the event can end the wait.

What looks again by itself, and after how long:
- 2 s: a model load at /health (`HEALTH_POLL_SECONDS`), the GPU guard while it pauses or resumes, and the wait for the
  model after an image batch;
- 5 s: `GpuScheduler.wait_eligible`, `InferenceGate` (its timers wake every waiter, `acquire_exclusive` too), work that
  waits for memory, an image batch during a GPU hold, and a call on a Mac Runner;
- 6 s: the status of a module (`STATUS_TIMEOUT`), which ends then;
- 10 s: `wait` of the images service;
- 15 s: the skill review loop, a call that waits for its App, and the next try to stop a CLI;
- 30 s: an approval, the deadline watch, and the egress proxy (a request's head, and its look at a tunnel);
- 45 s: the stop of a CLI's MCP relay, which ends then.
"""

from __future__ import annotations

import asyncio
import os
import sys


def _coverage_active() -> bool:
    coverage = sys.modules.get("coverage")
    return bool(coverage and coverage.Coverage.current())


def timeout_scale() -> float:
    override = os.environ.get("HARNESS_TEST_TIMEOUT_SCALE")
    if override:
        return float(override)
    return 4.0 if os.environ.get("CI") or _coverage_active() else 1.0


def scaled(seconds: float) -> float:
    """The deadline for a wait that takes well under `seconds` on an idle dev box."""
    return seconds * timeout_scale()


LOOKS_NO_MORE = 3600.0  # seconds until the product's next look by itself: longer than any test


class _NoLookAgain:
    """`asyncio`, except that a wait_for with a limit gets LOOKS_NO_MORE."""

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    @staticmethod
    async def wait_for(awaitable, timeout: float | None):
        return await asyncio.wait_for(awaitable, None if timeout is None else LOOKS_NO_MORE)


def looks_no_more(monkeypatch, module) -> None:
    """For this test, no `asyncio.wait_for` in the product's `module` ends by its own limit. For a look again whose
    interval has no name to patch. Only the module's own name `asyncio` changes: the test's limits still count."""
    assert module.asyncio is asyncio
    monkeypatch.setattr(module, "asyncio", _NoLookAgain())
