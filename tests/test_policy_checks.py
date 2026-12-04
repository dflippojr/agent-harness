"""Policy decisions run on their own few worker threads, with bounded admission and one deadline each.

Matching a rule pattern against model-chosen text can take up to the decision's time limit. Decisions therefore run
on a small pool of their own (harness/policy_checks.py), not the event loop's default executor, so other work there
is never queued behind them. At most 32 decisions are outstanding at once, and at most 4 per session. One deadline
covers each decision's wait in the queue as well as its matching. A full queue or a passed deadline denies the call,
with the reason. A decision whose thread is still matching keeps its place until that thread has really finished.
Synthetic data only.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from harness import pattern_search
from harness.policy import ALLOW, DENY, Policy
from harness.policy_checks import PolicyChecks
from test_find_time_limit import SLOW_PATTERN, SLOW_TEXT

LIMIT_SECONDS = 0.3
SLACK_SECONDS = 0.25

SLOW_POLICY = Policy([{"tool": "write_file", "args": {"content": SLOW_PATTERN}, "action": "deny"}])
FAST_POLICY = Policy([{"tool": "write_file", "args": {"content": "^never$"}, "action": "deny"}])


@pytest.fixture
def short_limit(monkeypatch):
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", LIMIT_SECONDS)


def slow(budget):
    return SLOW_POLICY.decide("write_file", {"path": "a.txt", "content": SLOW_TEXT}, budget)


def fast(budget):
    return FAST_POLICY.decide("write_file", {"path": "a.txt", "content": "hello"}, budget)


def test_the_pool_has_at_most_four_workers():
    checks = PolicyChecks()
    try:
        assert 1 <= checks.workers <= 4
        assert (checks.total, checks.per_session) == (32, 4)
    finally:
        checks.close()


def test_slow_decisions_do_not_hold_up_another_sessions_decision_or_the_default_executor(short_limit):
    checks = PolicyChecks(workers=2)

    async def body():
        slow_ones = [asyncio.create_task(checks.decide("session-a", slow)) for _ in range(6)]
        await asyncio.sleep(0.02)
        started = time.monotonic()
        other = await checks.decide("session-b", fast)
        other_seconds = time.monotonic() - started
        started = time.monotonic()
        await asyncio.to_thread(lambda: None)  # unrelated work on the default executor
        default_seconds = time.monotonic() - started
        return await asyncio.gather(*slow_ones), other, other_seconds, default_seconds

    try:
        slow_decisions, other, other_seconds, default_seconds = asyncio.run(body())
    finally:
        checks.close()
    assert all(d.action == DENY and d.undecided for d in slow_decisions)
    busy = [d for d in slow_decisions if "busy" in d.reason]
    assert len(busy) == 2, [d.reason for d in slow_decisions]  # past the session's 4
    assert other_seconds < LIMIT_SECONDS + SLACK_SECONDS, f"the other session waited {other_seconds:.2f}s"
    assert other.action == ALLOW or (other.undecided and "time limit" in other.reason), other
    assert default_seconds < 0.1, f"the default executor was held up for {default_seconds:.2f}s"


def test_a_full_queue_denies_with_the_reason(short_limit):
    checks = PolicyChecks(workers=1)

    async def body():
        held = [asyncio.create_task(checks.decide(f"session-{i}", slow)) for i in range(32)]
        await asyncio.sleep(0.02)
        refused = await checks.decide("one-more", fast)
        await asyncio.gather(*held)
        return refused

    try:
        refused = asyncio.run(body())
    finally:
        checks.close()
    assert refused.action == DENY and refused.undecided and "busy" in refused.reason, refused


def test_a_decision_past_its_deadline_keeps_its_place_until_its_thread_has_finished(short_limit):
    checks = PolicyChecks(workers=1)

    def stuck(budget):
        time.sleep(3 * LIMIT_SECONDS)  # stands in for work that ignores the deadline
        return fast(budget)

    async def body():
        decision = await checks.decide("session-a", stuck)
        held_after_deadline = checks.outstanding
        deadline = time.monotonic() + 5
        while checks.outstanding and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        return decision, held_after_deadline, checks.outstanding

    try:
        decision, held_after_deadline, finally_held = asyncio.run(body())
    finally:
        checks.close()
    assert decision.action == DENY and decision.undecided and "time limit" in decision.reason, decision
    assert held_after_deadline == 1, "a decision gave up its place while its thread was still running"
    assert finally_held == 0
