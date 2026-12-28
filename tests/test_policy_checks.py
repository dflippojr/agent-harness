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
import gc
import os
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path

import pytest

from harness import pattern_search
from harness.policy import ALLOW, DENY, Policy
from harness.policy_checks import PolicyChecks
from test_find_time_limit import SLOW_PATTERN, SLOW_TEXT
from waits import scaled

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


async def _until_state(state, expected, seconds: float = 5.0):
    """Wait, without blocking the event loop, until state() == expected; fail naming both if it never is."""
    deadline = time.monotonic() + seconds
    while (actual := state()) != expected and time.monotonic() < deadline:
        await asyncio.sleep(0.005)
    assert actual == expected, f"after {seconds:.0f}s the state was {actual!r}, not {expected!r}"


def _held_work():
    """Work that holds its worker until the gate is set, and the event it sets once a worker is running it."""
    started, gate = threading.Event(), threading.Event()

    def held(budget):
        started.set()
        gate.wait(10)
        return fast(budget)

    return held, started, gate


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
        # the 2 past the session's 4 are refused at once; tasks start in order, so the 4 before them have been queued
        await _until_state(lambda: sum(t.done() for t in slow_ones) >= 2, True)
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


def test_a_full_queue_denies_with_the_reason():
    # the default time limit: the 32 must still hold their places when the next one comes, however slow the machine
    checks = PolicyChecks(workers=1)
    held, started, gate = _held_work()

    async def body():
        held_ones = [asyncio.create_task(checks.decide(f"session-{i}", held)) for i in range(32)]
        try:
            await _until_state(lambda: (started.is_set(), checks.outstanding), (True, 32))
            return await checks.decide("one-more", fast)
        finally:
            gate.set()
            await asyncio.gather(*held_ones)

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


# Fixed workers, admission tokens and the pool's lifecycle -------------------------------------------------------------
def _policy_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("policy-check") and t.is_alive()]


def _until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def test_the_workers_start_with_the_pool_and_no_thread_starts_on_submit(monkeypatch):
    checks = PolicyChecks(workers=2)
    try:
        threads = checks._current[0].threads
        assert len(threads) == 2 and all(t.is_alive() for t in threads), "the workers did not start with the pool"

        def no_start(self):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(threading.Thread, "start", no_start)
        decisions = asyncio.run(_gather(*(checks.decide(f"session-{i}", fast) for i in range(6))))
        assert all(d.action == ALLOW for d in decisions), decisions
        assert checks.outstanding == 0
    finally:
        monkeypatch.undo()
        checks.close()


async def _gather(*aws):
    return await asyncio.gather(*aws)


def test_a_caller_that_sees_its_decision_also_sees_its_token_given_back(monkeypatch):
    # the worker holds the decision's token for a while after the result is ready; by the time the caller has the
    # decision, the token must already be back
    checks = PolicyChecks(workers=1)
    release = checks._release

    def late_release(sid):
        time.sleep(0.3)
        release(sid)

    monkeypatch.setattr(checks, "_release", late_release)
    try:
        decision = asyncio.run(checks.decide("session-a", fast))
        assert decision.action == ALLOW, decision
        assert checks.outstanding == 0
    finally:
        monkeypatch.undo()
        checks.close()


def test_the_caps_hold_under_load_and_every_token_comes_back():
    # the default time limit: the 32 must still hold their places when the next ones come, however slow the machine
    checks = PolicyChecks(workers=1)
    held, started, gate = _held_work()

    async def body():
        mine = [asyncio.create_task(checks.decide("session-a", held)) for _ in range(4)]
        others = [asyncio.create_task(checks.decide(f"session-{i}", held)) for i in range(28)]
        try:
            await _until_state(lambda: (started.is_set(), checks.outstanding), (True, 32))
            fifth = await checks.decide("session-a", fast)
            thirty_third = await checks.decide("session-z", fast)
            at_peak = checks.outstanding
        finally:
            gate.set()
            await asyncio.gather(*mine, *others)
        return fifth, thirty_third, at_peak

    try:
        fifth, thirty_third, at_peak = asyncio.run(body())
        assert "busy" in fifth.reason and "busy" in thirty_third.reason, (fifth, thirty_third)
        assert at_peak == 32
        assert _until(lambda: checks.outstanding == 0), "a token was not given back after its decision"
    finally:
        checks.close()


def test_a_token_comes_back_when_the_work_raises():
    checks = PolicyChecks(workers=1)

    def broken(_budget):
        raise ValueError("synthetic failure")

    try:
        with pytest.raises(ValueError):
            asyncio.run(checks.decide("session-a", broken))
        assert _until(lambda: checks.outstanding == 0)
        assert asyncio.run(checks.decide("session-a", fast)).action == ALLOW
    finally:
        checks.close()


def test_stop_then_start_while_slow_decisions_run_never_exceeds_the_worker_ceiling(short_limit):
    workers = 2
    checks = PolicyChecks(workers=workers)
    lock, running, peak = threading.Lock(), [0], [0]

    def counted(seconds):
        def work(budget):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            try:
                time.sleep(seconds)
                return fast(budget)
            finally:
                with lock:
                    running[0] -= 1
        return work

    stuck = counted(4 * LIMIT_SECONDS)  # stands in for work that outlives its deadline

    async def body():
        first = [asyncio.create_task(checks.decide(f"session-{i}", stuck)) for i in range(workers + 2)]
        await _until_state(lambda: running[0], workers)  # every worker is inside a slow decision
        for task in first:  # the daemon stopping cancels the runs that wait on them
            task.cancel()
        checks.close()
        after_close = await checks.decide("session-x", fast)
        reopened = await asyncio.to_thread(checks.open, 0.05)
        while_draining = await checks.decide("session-x", stuck)
        deadline = time.monotonic() + 10
        later = []
        while time.monotonic() < deadline:
            later.append(await checks.decide(f"session-y{len(later) % 3}", counted(0.01)))
            if later[-1].action == ALLOW:
                break
            await asyncio.sleep(0.05)
        return after_close, reopened, while_draining, later

    try:
        after_close, reopened, while_draining, later = asyncio.run(body())
    finally:
        checks.close()
    assert after_close.action == DENY and after_close.undecided and "stopped" in after_close.reason, after_close
    assert reopened is False, "a new pool opened while the old one's workers were still running"
    assert "stopped" in while_draining.reason, while_draining
    assert later and later[-1].action == ALLOW, "the pool never opened again once the old workers had exited"
    assert peak[0] <= workers, f"{peak[0]} policy decisions ran at once across the stop and start"


def test_pools_that_are_dropped_do_not_leave_threads_behind():
    before = len(_policy_threads())
    for _ in range(10):
        PolicyChecks(workers=2)
    gc.collect()
    assert _until(lambda: len(_policy_threads()) <= before), f"{len(_policy_threads()) - before} threads left behind"


async def _decide_in_time(checks, sid, work):
    """As `decide`, with a limit that a process that stalls for some seconds does not pass."""
    return await checks._run(sid, work, pattern_search.Deadline(scaled(30)))


async def _decided(checks):
    assert (await _decide_in_time(checks, "session-a", fast)).action == ALLOW


async def _raised(checks):
    def broken(_budget):
        raise ValueError("synthetic failure")

    with pytest.raises(ValueError):
        await _decide_in_time(checks, "session-a", broken)


async def _cancelled_in_the_queue(checks):
    held, started, gate = _held_work()
    running = asyncio.create_task(_decide_in_time(checks, "session-a", held))
    await _until_state(started.is_set, True, scaled(5))
    queued = asyncio.create_task(_decide_in_time(checks, "session-b", fast))
    await _until_state(lambda: checks.outstanding, 2, scaled(5))
    queued.cancel()
    await asyncio.gather(queued, return_exceptions=True)
    gate.set()
    assert (await running).action == ALLOW


async def _past_its_limit(checks):
    def stuck(budget):
        time.sleep(3 * LIMIT_SECONDS)  # its worker is still busy with it when the pool is dropped
        return fast(budget)

    decision = await checks._run("session-a", stuck, pattern_search.Deadline(LIMIT_SECONDS))
    assert decision.undecided and "time limit" in decision.reason, decision


def _gone(threads) -> bool:
    gc.collect()  # each time: a worker may let go of its last decision a moment after the caller has it
    return not any(t.is_alive() for t in threads)


@pytest.mark.parametrize("use", [_decided, _raised, _cancelled_in_the_queue, _past_its_limit])
def test_a_pool_that_was_used_and_is_dropped_leaves_no_threads(use):
    checks = PolicyChecks(workers=1)
    threads = checks._current[0].threads
    asyncio.run(use(checks))
    del checks
    assert _until(lambda: _gone(threads), scaled(5)), "a worker still keeps the pool it belongs to"


def test_a_pool_dropped_while_it_decides_ends_only_after_what_it_has_accepted():
    checks = PolicyChecks(workers=1)
    threads, dropped = checks._current[0].threads, weakref.ref(checks)
    held, started, gate = _held_work()
    running = checks._submit("session-a", held, pattern_search.Deadline(scaled(30)))
    queued = checks._submit("session-b", fast, pattern_search.Deadline(scaled(30)))
    assert started.wait(scaled(5))
    del checks
    gc.collect()
    kept = dropped() is not None
    gate.set()
    assert kept, "the pool was collected while its worker ran a decision"
    assert running.result(scaled(5)).action == ALLOW
    assert queued.result(scaled(5)).action == ALLOW
    assert _until(lambda: _gone(threads), scaled(5)), "a worker still keeps the pool it belongs to"


COLLECTED_BY_ITS_OWN_WORKER = '''
import gc
import queue
import sys
import threading
import time
from harness.pattern_search import Deadline
from harness.policy import ALLOW, Decision
from harness.policy_checks import PolicyChecks

started, dropped = threading.Event(), threading.Event()


def decide(_budget):
    started.set()
    dropped.wait(30)
    return Decision(ALLOW, "")


def collect_while_it_waits(frame, _event, _arg):
    """Garbage collection can come at any point. Here it comes while the worker holds the lock of a queue.Queue."""
    if dropped.is_set() and frame.f_code is queue.Queue.get.__code__ and frame.f_locals["self"].mutex.locked():
        gc.collect()
    return collect_while_it_waits


class Owner:
    pass


gc.disable()  # only where this script asks for it
threading.settrace(collect_while_it_waits)
owner = Owner()
owner.itself = owner  # a cycle, so that only garbage collection ends the pool
owner.checks = PolicyChecks(workers=1)
threading.settrace(None)
worker = owner.checks._current[0].threads[0]
decision = owner.checks._submit("s", decide, Deadline(60))
assert started.wait(30)
del owner
dropped.set()
assert decision.result(30).action == ALLOW
deadline = time.monotonic() + 20
while worker.is_alive() and time.monotonic() < deadline:
    gc.collect()
    time.sleep(0.01)
sys.exit("the worker did not end" if worker.is_alive() else 0)
'''


def test_a_worker_that_collects_its_own_pool_while_it_waits_for_work_still_ends():
    """In a process of its own: a worker that waits for itself also stops garbage collection for the whole process."""
    root = Path(__file__).resolve().parent.parent
    run = subprocess.run([sys.executable, "-c", COLLECTED_BY_ITS_OWN_WORKER], cwd=root, capture_output=True, text=True,
                         timeout=300)
    assert run.returncode == 0, run.stdout + run.stderr


def test_the_daemon_stopping_refuses_policy_decisions_and_starting_again_accepts_them(tmp_path, monkeypatch):
    from harness.manager import Manager
    from test_daemon import make_cfg
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", scaled(30))  # a process that stalls does not pass it

    async def body():
        m = Manager(make_cfg(tmp_path))
        await m.start()
        try:
            running = await m.runner.policy_checks.decide("session-a", fast)
            await m.stop()
            stopped = await m.runner.policy_checks.decide("session-a", fast)
            await m.start()
            started = await m.runner.policy_checks.decide("session-a", fast)
        finally:
            await m.stop()
            m.db.close()
        return running, stopped, started

    running, stopped, started = asyncio.run(body())
    assert running.action == ALLOW and started.action == ALLOW, (running, started)
    assert stopped.action == DENY and "stopped" in stopped.reason, stopped


def test_a_pool_waiting_for_its_old_workers_reopens_off_the_event_loop(short_limit, monkeypatch):
    """When open() cannot wait for the old workers, the new ones start once those have exited, but never from a
    decision being submitted (on the event loop)."""
    from harness import policy_checks
    checks = PolicyChecks(workers=1)
    submitting, started_on_submit = threading.local(), []
    real_workers, real_submit = policy_checks._Workers, PolicyChecks._submit

    def workers(*args, **kwargs):
        if getattr(submitting, "on", False):
            started_on_submit.append(threading.current_thread().name)
        return real_workers(*args, **kwargs)

    def submit(self, *args, **kwargs):
        submitting.on = True
        try:
            return real_submit(self, *args, **kwargs)
        finally:
            submitting.on = False

    monkeypatch.setattr(policy_checks, "_Workers", workers)
    monkeypatch.setattr(PolicyChecks, "_submit", submit)

    def stuck(budget):
        time.sleep(3 * LIMIT_SECONDS)
        return fast(budget)

    async def body():
        await checks.decide("session-a", stuck)
        checks.close()
        reopened = checks.open(0.01)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            decision = await checks.decide("session-b", fast)
            if decision.action == ALLOW:
                return reopened, decision
            await asyncio.sleep(0.02)
        return reopened, None

    try:
        reopened, decision = asyncio.run(body())
    finally:
        checks.close()
    assert reopened is False
    assert decision is not None, "the pool never opened again once the old worker had exited"
    assert started_on_submit == [], f"workers were started while a decision was submitted: {started_on_submit}"


LEAVES_A_POOL_OPEN = '''
import asyncio
import threading
import time
from harness.policy import ALLOW, Decision
from harness.policy_checks import PolicyChecks


KEPT = []  # as a Manager that something still refers to: only closing it ends its workers


def workers():
    return [t.name for t in threading.enumerate() if t.name.startswith("policy-check")]


def test_first():
    checks = PolicyChecks(workers=2)
    KEPT.append(checks)
    assert asyncio.run(checks.decide("s", lambda budget: Decision(ALLOW, ""))).action == ALLOW
    assert len(workers()) == 2


def test_second():
    deadline = time.monotonic() + 20
    while workers() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert workers() == []
'''


def test_the_workers_of_a_pool_that_a_test_leaves_open_end_with_that_test(tmp_path):
    """Most tests make a Manager and never stop it. The idle workers of a few hundred of those slow the tests that
    measure how long the event loop is held, so tests/conftest.py closes each test's pools after it."""
    (tmp_path / "test_inner.py").write_text(LEAVES_A_POOL_OPEN, encoding="utf-8")
    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root / "tests"), str(root)]), "PYTEST_ADDOPTS": ""}
    run = subprocess.run([sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:xdist", "-p", "no:cacheprovider",
                          "-q", f"--basetemp={tmp_path / 'inner'}", str(tmp_path / "test_inner.py")],
                         cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout + run.stderr
