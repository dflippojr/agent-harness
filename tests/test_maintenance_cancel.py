"""A cancelled maintenance loop ends, also when the sweep step it was running fails (#1226).

`finish_then_cancel` waits for its thread and raises the thread's own error in preference to the cancel. A cancel is
delivered once, so a handler that catches that error and carries on loses it: the loop went back to sleep for
`cleanup.interval_minutes`. Each test holds a real sweep step in its thread at a gate, cancels the loop, and only then
lets the step fail. `asyncio.sleep` is faked for the loop's own two waits, so nothing waits for an interval.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

import pytest

from harness import maintenance as maintenance_mod
from harness.db import finish_then_cancel, raise_pending_cancel
from harness.llm import Completion
from harness.manager import Manager

from test_app_stores import _session
from test_daemon import Script, make_cfg

DAY = 86400
STARTUP_SECONDS = 120
LIMIT = 30  # seconds before a gate or a wait gives up; never reached unless the test fails


class FailingStep:
    """A sweep step that runs in a thread, waits there for `release`, and fails. `calls` counts the items reached."""

    def __init__(self) -> None:
        self.started, self.release, self.calls = threading.Event(), threading.Event(), 0

    def __call__(self, *_args, **_kwargs):
        self.calls += 1
        self.started.set()
        self.release.wait(LIMIT)
        raise RuntimeError("synthetic step failure")


class LoopClock:
    """Stands in for `asyncio.sleep`: the first startup wait passes at once, and any later startup wait and every
    interval wait park until cancelled. `parked` is set when a loop reaches its interval wait."""

    def __init__(self, monkeypatch, interval_seconds: float) -> None:
        self.parked, self.startups, self._real = asyncio.Event(), 0, asyncio.sleep
        self._interval = interval_seconds
        assert interval_seconds != STARTUP_SECONDS  # the two waits are told apart by their length
        monkeypatch.setattr(asyncio, "sleep", self.sleep)

    async def sleep(self, delay, result=None):
        if delay == STARTUP_SECONDS:
            self.startups += 1
            if self.startups == 1:
                return await self._real(0, result)
        elif delay == self._interval:
            self.parked.set()
        else:
            return await self._real(delay, result)
        await asyncio.Event().wait()

    async def settle(self) -> None:
        """Let the event loop deliver what is pending (a cancel, say)."""
        for _ in range(10):
            await self._real(0)

    async def ended_or_parked(self, task: asyncio.Task) -> bool:
        """Wait until `task` ends (True) or a maintenance loop goes to sleep for its interval first (False)."""
        parked = asyncio.ensure_future(self.parked.wait())
        try:
            await asyncio.wait({task, parked}, timeout=LIMIT, return_when=asyncio.FIRST_COMPLETED)
            return task.done()
        finally:
            parked.cancel()


@pytest.fixture
def manager(tmp_path: Path, monkeypatch):
    async def no_docker(args, timeout=60, input_=None):
        return 0, "", ""
    monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)  # the container sweep finds no containers
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    yield m
    m.db.close()


def _due_apps(m: Manager, monkeypatch, step) -> None:
    """Two revoked Apps whose grace is over; dropping an App's store is the failing step."""
    main = m.db.main
    for name in ("app-a", "app-b"):
        key, _ = m.db.credentials.create_api_key(name, "sessions", "app")
        assert m.db.credentials.revoke_api_key(key["id"])
        main.write(lambda kid=key["id"]: main.conn.execute(
            "UPDATE api_keys SET erase_after = ? WHERE id = ?", (time.time() - DAY, kid)))
    monkeypatch.setattr(m.db, "drop_app", step)


def _due_sessions(m: Manager, monkeypatch, step) -> None:
    """Two Apps with a session past its retention each; erasing a session's files is the failing step."""
    then = time.time() - 10 * DAY
    for name in ("app-a", "app-b"):
        key, _ = m.db.credentials.create_api_key(name, "sessions", "app")
        m.db.sessions.insert_session(_session(f"s-{name}", key["id"], created_at=then, updated_at=then,
                                              retention_days=1))
    monkeypatch.setattr(m, "_erase_files", step)


def _failing_pass(m: Manager, monkeypatch, step) -> None:
    """The first cleanup pass is the failing step, so `_pass` is what catches its error."""
    async def containers(now, report):
        await finish_then_cancel(asyncio.to_thread(step))
    monkeypatch.setattr(m.maintenance, "_containers", containers)


def _failing_app_sweep(m: Manager, monkeypatch, step) -> None:
    """The App sweep itself fails outside its per-item handlers, so `cleanup` is what catches its error."""
    async def sweep(now):
        await finish_then_cancel(asyncio.to_thread(step))
    monkeypatch.setattr(m.maintenance, "app_sweep", sweep)


SWEEP_STEPS = [pytest.param(_due_apps, "App erasure incomplete", id="revoked-app"),
               pytest.param(_due_sessions, "expired session erasure incomplete", id="expired-session")]
STEPS = [*SWEEP_STEPS, pytest.param(_failing_app_sweep, "App data sweep failed", id="app-sweep"),
         pytest.param(_failing_pass, "cleanup pass containers failed", id="cleanup-pass")]


async def _at_the_step(m: Manager, monkeypatch, step: FailingStep) -> LoopClock:
    clock = LoopClock(monkeypatch, m.cfg.cleanup.interval_minutes * 60)
    m.maintenance.start()
    assert await asyncio.to_thread(step.started.wait, LIMIT)
    return clock


async def _end(*tasks: asyncio.Task) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize(("due", "logged"), STEPS)
def test_a_loop_cancelled_during_a_failing_step_ends_cancelled(manager, monkeypatch, caplog, due, logged):
    step = FailingStep()
    due(manager, monkeypatch, step)
    later_passes = []
    monkeypatch.setattr(manager.maintenance, "_workspaces", lambda now, report: later_passes.append(now))

    async def scenario() -> None:
        clock = await _at_the_step(manager, monkeypatch, step)
        task = manager.maintenance._task
        try:
            task.cancel()
            await clock.settle()
            assert not task.done()  # it waits for the running thread to finish first
            step.release.set()
            assert await clock.ended_or_parked(task), "the loop outlived its cancel and sleeps for the interval"
            assert task.cancelled()
        finally:
            step.release.set()
            await _end(task)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert logged in caplog.text  # the step's own error is still reported
    assert step.calls == 1 and later_passes == []  # neither the next item nor the next pass starts


@pytest.mark.parametrize("due", [pytest.param(p.values[0], id=p.id) for p in STEPS])
def test_stop_returns_once_the_failing_step_is_over(manager, monkeypatch, due):
    step = FailingStep()
    due(manager, monkeypatch, step)

    async def scenario() -> None:
        clock = await _at_the_step(manager, monkeypatch, step)
        task = manager.maintenance._task
        stopping = asyncio.create_task(manager.maintenance.stop())
        try:
            await clock.settle()
            assert not stopping.done()
            step.release.set()
            assert await clock.ended_or_parked(stopping), "stop() waits for the whole interval"
            assert task.cancelled() and manager.maintenance._task is None
        finally:
            step.release.set()
            await _end(task, stopping)
    asyncio.run(scenario())


@pytest.mark.parametrize("due", [pytest.param(p.values[0], id=p.id) for p in STEPS])
def test_after_reschedule_only_the_new_loop_runs(manager, monkeypatch, due):
    step = FailingStep()
    due(manager, monkeypatch, step)

    async def scenario() -> None:
        clock = await _at_the_step(manager, monkeypatch, step)
        old = manager.maintenance._task
        manager.maintenance.reschedule()
        new = manager.maintenance._task
        try:
            await clock.settle()
            step.release.set()
            assert await clock.ended_or_parked(old), "the old loop goes on beside the new one"
            assert [t for t in asyncio.all_tasks() if t.get_name() == "maintenance"] == [new]
        finally:
            step.release.set()
            await _end(old, new)
    asyncio.run(scenario())


@pytest.mark.parametrize(("due", "logged"), SWEEP_STEPS)
def test_without_a_cancel_a_failing_step_is_logged_and_the_sweep_goes_on(manager, monkeypatch, caplog, due, logged):
    step = FailingStep()
    step.release.set()
    due(manager, monkeypatch, step)
    later_passes = []
    monkeypatch.setattr(manager.maintenance, "_workspaces", lambda now, report: later_passes.append(now))

    async def scenario() -> None:
        clock = await _at_the_step(manager, monkeypatch, step)
        task = manager.maintenance._task
        try:
            assert not await clock.ended_or_parked(task)  # the sweep is over and the loop sleeps until the next one
        finally:
            await _end(task)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert step.calls == 2 and caplog.text.count(logged) == 2  # both items were tried, each failure logged
    assert len(later_passes) == 1


def test_the_loop_ends_even_when_a_sweep_swallows_the_cancel(manager, monkeypatch):
    """The loop's own check: whatever a cleanup does with the cancel, the loop never sleeps on after it."""
    async def scenario() -> None:
        clock = LoopClock(monkeypatch, manager.cfg.cleanup.interval_minutes * 60)
        started = asyncio.Event()

        async def cleanup():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {}
        monkeypatch.setattr(manager.maintenance, "cleanup", cleanup)
        manager.maintenance.start()
        task = manager.maintenance._task
        await started.wait()
        try:
            task.cancel()
            assert await clock.ended_or_parked(task) and task.cancelled()
        finally:
            await _end(task)
    asyncio.run(scenario())


def test_raise_pending_cancel_chains_the_error_and_does_nothing_without_a_cancel():
    async def scenario() -> None:
        error = RuntimeError("synthetic step failure")
        raise_pending_cancel(error)  # no cancel was requested: nothing is raised

        async def cancelled() -> None:
            asyncio.current_task().cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                pass
            with pytest.raises(asyncio.CancelledError) as caught:
                raise_pending_cancel(error)
            assert caught.value.__cause__ is error
        await asyncio.create_task(cancelled())
    asyncio.run(scenario())
