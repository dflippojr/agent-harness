"""A cancelled canary or backup loop ends, also when the step it was running fails (#1233).

The same fault as the maintenance loop's (#1226, tests/test_maintenance_cancel.py): `finish_then_cancel` raises its
step's own error in preference to the cancel, and a loop that catches the error and carries on sleeps until its next
slot. Each test holds a real store write in its thread at a gate, cancels the loop, and only then lets the write fail.
`asyncio.sleep` is faked for the loops' own waits, so nothing waits for a slot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from harness.canary import SILENT_SLOTS, Nightly
from harness.config import CanaryConfig

from test_canary_silence import DAY, NIGHT, BlockedSuite, Nights, _canary
from test_maintenance_cancel import LIMIT, FailingStep, _end
from test_module_backup import make

LOOPS = ("canary-nightly", "backup")


class LoopWaits:
    """Stands in for `asyncio.sleep`: a loop's first `passing` waits (of all loops together) end at once, and every
    later one parks its loop until it is cancelled. A sleep in any other task is a real one."""

    def __init__(self, monkeypatch, passing: int) -> None:
        self.passing, self.parked, self._real = passing, set(), asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", self.sleep)

    async def sleep(self, delay, result=None):
        task = asyncio.current_task()
        if task is None or task.get_name() not in LOOPS:
            return await self._real(delay, result)
        if self.passing:
            self.passing -= 1
            return await self._real(0, result)
        self.parked.add(task)
        await asyncio.Event().wait()

    async def settle(self) -> None:
        """Let the event loop deliver what is pending (a cancel, say)."""
        for _ in range(10):
            await self._real(0)

    async def ended(self, task: asyncio.Task, loop: asyncio.Task | None = None) -> bool:
        """Wait until `task` ends (True) or `loop` (`task` itself by default) parks at a wait first (False)."""
        async with asyncio.timeout(LIMIT):
            while not task.done() and (loop or task) not in self.parked:
                await self._real(0.005)
        return task.done()


class Case:
    """One loop with one failing step: `service` starts and stops it, `task()` is its task, `waits` how many of its
    waits come before the step, and `logged` the loop's own line for the error."""

    def __init__(self, service, task, waits: int, logged: str) -> None:
        self.service, self.task, self.waits, self.logged = service, task, waits, logged

    async def at_the_step(self, monkeypatch, step: FailingStep) -> LoopWaits:
        waits = LoopWaits(monkeypatch, self.waits)
        self.service.start()
        assert await asyncio.to_thread(step.started.wait, LIMIT)
        return waits


def _nightly(tmp_path: Path, monkeypatch, step, write: str, *, silent: bool) -> Case:
    clock = Nights()
    canary = _canary(tmp_path, BlockedSuite("the GPU queue was busy"), [], clock)
    for night in range(SILENT_SLOTS if silent else 0):
        canary.store.record_slot(clock.t, f"{night:040x}", "blocked", "the GPU queue was busy")
        clock.t += DAY
    monkeypatch.setattr(canary.store, write, step)
    nightly = Nightly(canary, CanaryConfig(enabled=True), sha=lambda: "a" * 40,
                      now=lambda: datetime.fromtimestamp(NIGHT) + timedelta(hours=1))
    return Case(nightly, lambda: nightly._task, 0 if silent else 1,
                "canary silence check failed" if silent else "nightly canary failed")


def _silence_check(tmp_path, monkeypatch, step) -> Case:
    """The check at the start of the loop: the alarm is sent and marking it as sent fails."""
    return _nightly(tmp_path, monkeypatch, step, "mark_slot_alerted", silent=True)


def _nightly_start(tmp_path, monkeypatch, step) -> Case:
    """The nightly run's first write."""
    return _nightly(tmp_path, monkeypatch, step, "open_slot", silent=False)


def _nightly_end(tmp_path, monkeypatch, step) -> Case:
    """The nightly run's last write."""
    return _nightly(tmp_path, monkeypatch, step, "record_slot", silent=False)


def _backup(tmp_path, monkeypatch, step) -> Case:
    """The scheduled backup's first write: the audit record of its start."""
    manager = make(tmp_path, enabled=True)
    monkeypatch.setattr(manager.db.accounts, "insert_audit", step)
    return Case(manager.backup, lambda: manager.backup._backup_task, 1, "backup failed")


def _status_error(tmp_path: Path) -> str:
    files = list(tmp_path.rglob("backup-status.json"))
    return json.loads(files[0].read_text(encoding="utf-8")).get("error", "") if files else ""


STEPS = [pytest.param(_silence_check, id="canary-silence-check"), pytest.param(_nightly_start, id="canary-run-start"),
         pytest.param(_nightly_end, id="canary-run-end"), pytest.param(_backup, id="backup")]


@pytest.mark.parametrize("make_case", STEPS)
def test_a_loop_cancelled_during_a_failing_step_ends_cancelled(tmp_path, monkeypatch, caplog, make_case):
    step = FailingStep()
    case = make_case(tmp_path, monkeypatch, step)

    async def scenario() -> None:
        waits = await case.at_the_step(monkeypatch, step)
        task = case.task()
        try:
            task.cancel()
            await waits.settle()
            assert not task.done()  # it waits for the running thread to finish first
            step.release.set()
            assert await waits.ended(task), "the loop outlived its cancel and sleeps until its next slot"
            assert task.cancelled()
        finally:
            step.release.set()
            await _end(task)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert case.logged in caplog.text  # the step's own error is still reported
    if make_case is _backup:
        assert "audit intent unavailable" in _status_error(tmp_path)


@pytest.mark.parametrize("make_case", STEPS)
def test_stop_returns_once_the_failing_step_is_over(tmp_path, monkeypatch, make_case):
    step = FailingStep()
    case = make_case(tmp_path, monkeypatch, step)

    async def scenario() -> None:
        waits = await case.at_the_step(monkeypatch, step)
        task = case.task()
        stopping = asyncio.create_task(case.service.stop())
        try:
            await waits.settle()
            assert not stopping.done()
            step.release.set()
            assert await waits.ended(stopping, loop=task), "stop() waits for the next slot"
            assert task.cancelled() and case.task() is None
        finally:
            step.release.set()
            await _end(task, stopping)
    asyncio.run(scenario())


@pytest.mark.parametrize("make_case", STEPS)
def test_without_a_cancel_a_failing_step_is_logged_and_the_loop_goes_on(tmp_path, monkeypatch, caplog, make_case):
    step = FailingStep()
    step.release.set()
    case = make_case(tmp_path, monkeypatch, step)

    async def scenario() -> None:
        waits = await case.at_the_step(monkeypatch, step)
        task = case.task()
        try:
            assert not await waits.ended(task)  # it sleeps until its next slot
        finally:
            await _end(task)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert case.logged in caplog.text
    if make_case is _backup:
        assert "audit intent unavailable" in _status_error(tmp_path)


def test_after_reschedule_backup_only_the_new_loop_runs(tmp_path, monkeypatch):
    step = FailingStep()
    case = _backup(tmp_path, monkeypatch, step)

    async def scenario() -> None:
        waits = await case.at_the_step(monkeypatch, step)
        old = case.task()
        case.service.reschedule_backup()
        new = case.task()
        try:
            await waits.settle()
            step.release.set()
            assert await waits.ended(old), "the old loop goes on beside the new one"
            assert [t for t in asyncio.all_tasks() if t.get_name() == "backup"] == [new]
        finally:
            step.release.set()
            await _end(old, new)
    asyncio.run(scenario())


def test_a_failed_backup_cancelled_while_its_audit_record_is_written_still_reports_its_error(
        tmp_path, monkeypatch, caplog):
    """The other order: the backup has failed already, and the cancel comes while the failure's audit record is
    written. The cancel is raised then, and the backup's error must not be lost with it."""
    step = FailingStep()
    manager = make(tmp_path, enabled=True)
    service, insert = manager.backup, manager.db.accounts.insert_audit

    def insert_audit(actor, target, action, outcome, **kwargs):
        return insert(actor, target, action, outcome, **kwargs) if outcome == "started" else step()

    def backup_sync(now):
        raise OSError("synthetic full disk")
    monkeypatch.setattr(manager.db.accounts, "insert_audit", insert_audit)
    monkeypatch.setattr(service, "_backup_sync", backup_sync)
    case = Case(service, lambda: service._backup_task, 1, "backup failed")

    async def scenario() -> None:
        waits = await case.at_the_step(monkeypatch, step)
        task = case.task()
        try:
            task.cancel()
            await waits.settle()
            step.release.set()
            assert await waits.ended(task) and task.cancelled()
        finally:
            step.release.set()
            await _end(task)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "backup failed" in caplog.text
    assert _status_error(tmp_path) == "OSError: synthetic full disk"


def test_a_failed_canary_suite_cancelled_while_its_result_is_written_still_logs_its_error(
        tmp_path, monkeypatch, caplog):
    """The same order for the canary: the suite has failed already, and the cancel comes while the commit's row is
    being finished."""
    gate = threading.Event()
    started = threading.Event()
    case = _nightly(tmp_path, monkeypatch, FailingStep(), "first_run", silent=False)  # first_run is never reached
    canary = case.service.canary
    finish = canary.store.finish

    async def suite(sha, only):
        raise OSError("synthetic suite failure")

    def slow_finish(*args):
        started.set()
        gate.wait(LIMIT)
        return finish(*args)
    monkeypatch.setattr(canary, "run_suite", suite)
    monkeypatch.setattr(canary.store, "finish", slow_finish)

    async def scenario() -> None:
        waits = LoopWaits(monkeypatch, case.waits)
        case.service.start()
        task = case.task()
        try:
            assert await asyncio.to_thread(started.wait, LIMIT)
            task.cancel()
            await waits.settle()
            gate.set()
            assert await waits.ended(task) and task.cancelled()
        finally:
            gate.set()
            await _end(task)

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "nightly canary failed" in caplog.text and "synthetic suite failure" in caplog.text
    assert canary.store.get("a" * 40)["status"] == "blocked"  # and the row is finished


@pytest.mark.parametrize("make_case", [pytest.param(_nightly_start, id="canary"), pytest.param(_backup, id="backup")])
def test_the_loop_ends_even_when_its_run_swallows_the_cancel(tmp_path, monkeypatch, make_case):
    """The loop's own check: whatever a run does with the cancel, the loop never sleeps on after it."""
    case = make_case(tmp_path, monkeypatch, FailingStep())

    async def scenario() -> None:
        started = asyncio.Event()

        async def swallow(*_args):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return None
        owner, name = (case.service, "backup") if make_case is _backup else (case.service.canary, "nightly")
        monkeypatch.setattr(owner, name, swallow)
        waits = LoopWaits(monkeypatch, 1)
        case.service.start()
        task = case.task()
        await started.wait()
        try:
            task.cancel()
            assert await waits.ended(task) and task.cancelled()
        finally:
            await _end(task)
    asyncio.run(scenario())
