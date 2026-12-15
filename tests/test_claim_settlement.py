"""A session claim lasts until the work started under it has ended, however the claimed block ends.

Each test blocks a worker thread started under a claim, ends the claimed block (one cancel, a second cancel, or an
error raised beside the worker) and checks that `Manager.operations` still holds the session until the worker is let
go. Nothing here sleeps: the worker signals the loop when it starts and waits on an event the test sets. All data is
synthetic, under `tmp_path`.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from asyncio import to_thread as renamed_thread
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest

from harness import checkpointer, checkpoints
from harness.manager import HarnessError

from host_git import needs_host_git
from test_checkpoints import later_work
from test_daemon import events
from test_maintenance_workspace_errors import _expired, _manager
from test_namespace_audit import create, setup  # noqa: F401 - `setup` is a fixture

WAIT = 30


class Blocked:
    """A worker that tells the loop it has started, then waits (off the loop) until the test lets it go."""

    every: list["Blocked"] = []

    def __init__(self, then=None):
        Blocked.every.append(self)
        self.loop = asyncio.get_running_loop()
        self.started, self.go, self.ended = asyncio.Event(), threading.Event(), threading.Event()
        self.then = then

    def __call__(self, *args, **kwargs):
        self.loop.call_soon_threadsafe(self.started.set)
        try:
            assert self.go.wait(WAIT)
            return self.then(*args, **kwargs) if self.then else None
        finally:
            self.ended.set()


@pytest.fixture(autouse=True)
def no_worker_left_waiting():
    """A failed check must not leave its worker, and the loop that waits for it, blocked."""
    yield
    Blocked.every.clear()


def run(body) -> None:
    async def then_let_go():
        try:
            await body()
        finally:
            for worker in Blocked.every:
                worker.go.set()
    asyncio.run(then_let_go())


async def settle_loop() -> None:
    """Let every callback and task that is ready now run: a release that does not wait for the worker has happened
    by the end of this."""
    for _ in range(50):
        await asyncio.sleep(0)


async def end_block(task: asyncio.Task, cancels: int) -> None:
    for _ in range(cancels):
        task.cancel()
        await settle_loop()
    await settle_loop()


def default_pool(worker):
    return asyncio.to_thread(worker)


def loop_executor(worker):
    return asyncio.get_running_loop().run_in_executor(None, worker)


def renamed(worker):
    return renamed_thread(worker)


@contextlib.asynccontextmanager
async def direct(m):
    async with m._exclusive("one", "review", "busy"):
        yield {"one": "review"}


@contextlib.asynccontextmanager
async def stacked(m):
    """Several claims on one exit stack, as an erase of many sessions takes them."""
    async with contextlib.AsyncExitStack() as claims:
        for sid in ("one", "two"):
            await claims.enter_async_context(m._erase_claim(sid))
        yield {"one": "erase", "two": "erase"}


async def beside_an_error(job) -> None:
    async def fail():
        raise RuntimeError("the block failed")
    await asyncio.gather(job, fail())


@pytest.mark.parametrize("ending", ["cancel", "second cancel", "error"])
@pytest.mark.parametrize("start", [default_pool, loop_executor, renamed])
@pytest.mark.parametrize("claim", [direct, stacked])
def test_a_claim_is_held_until_the_thread_started_under_it_ends(tmp_path, monkeypatch, claim, start, ending):
    m = _manager(tmp_path, monkeypatch)

    async def body():
        for sid in ("one", "two"):
            _expired(m, sid)
        worker, held = Blocked(), {}

        async def claimed():
            async with claim(m) as expected:
                held.update(expected)
                job = start(worker)
                await (beside_an_error(job) if ending == "error" else job)
        task = asyncio.create_task(claimed())
        await asyncio.wait_for(worker.started.wait(), WAIT)
        await end_block(task, {"cancel": 1, "second cancel": 2, "error": 0}[ending])

        assert not worker.ended.is_set()
        assert m.operations == held and not task.done()     # still held: the worker runs
        with pytest.raises(HarnessError) as refused:
            await m.send("one", "carry on")
        assert refused.value.status == 409
        worker.go.set()
        with pytest.raises(RuntimeError if ending == "error" else asyncio.CancelledError):
            await task
        assert worker.ended.is_set() and m.operations == {}
    try:
        run(body)
    finally:
        m.db.close()


def test_the_check_above_can_fail(tmp_path, monkeypatch):
    """Control for the test above: with a pool the test owns in place of the loop's, the same steps end the other
    way round, so the check above is able to fail."""
    m = _manager(tmp_path, monkeypatch)

    async def body():
        _expired(m, "one")
        worker = Blocked()
        with ThreadPoolExecutor(max_workers=1) as own:
            async def claimed():
                async with m._exclusive("one", "review", "busy"):
                    await asyncio.get_running_loop().run_in_executor(own, worker)
            task = asyncio.create_task(claimed())
            await asyncio.wait_for(worker.started.wait(), WAIT)
            await end_block(task, 1)
            assert not worker.ended.is_set()
            assert m.operations == {} and task.cancelled()
            worker.go.set()
    try:
        run(body)
    finally:
        m.db.close()


@pytest.mark.parametrize("cancels", [1, 2])
def test_a_cancelled_app_erase_holds_its_sessions_until_the_store_is_dropped(setup, monkeypatch, cancels):  # noqa: F811
    m, client, _, apps, headers = setup
    scope = apps[0][0]["id"]
    sid = create(client, headers[0])
    monkeypatch.setattr("harness.cli_domains.drop_app_volumes", AsyncMock())
    m.db.credentials.revoke_api_key(scope)

    async def body():
        dropping = Blocked(m.db.drop_app)
        monkeypatch.setattr(m.db, "drop_app", dropping)
        task = asyncio.create_task(m.erase_app(scope))
        await asyncio.wait_for(dropping.started.wait(), WAIT)
        await end_block(task, cancels)

        assert not dropping.ended.is_set() and m.db.store_path(scope).exists()
        assert m.operations == {sid: "erase"} and not task.done()
        dropping.go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert dropping.ended.is_set() and m.operations == {}
        assert not m.db.store_path(scope).exists()
    run(body)


def undo_refs(m, sid: str) -> str:
    store = m.runner.checkpointer.store(m.db.sessions.get_session(sid))
    return store._git(None, None, "for-each-ref", checkpoints.UNDO_PREFIX).out


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("outcome", ["recorded", "undone", "unsettled"])
@needs_host_git
def test_a_rewind_cancelled_while_restoring_is_recorded_or_undone(tmp_path, monkeypatch, outcome, cancels):
    """A real checkpoint, cancelled while its files are being restored: the rewind still ends whole. Files and
    conversation agree (both rewound, or both as before), or the session refuses sends until a rewind succeeds;
    the workspace kept for the undo is released either way."""
    async def body():
        m, sid, ws, state = await later_work(tmp_path)
        before = state()
        cp = m.runner.checkpointer
        cp._unreclaimed.clear()
        restoring = Blocked(cp.restore)
        monkeypatch.setattr(cp, "restore", restoring)

        def failing_commit(*args):
            raise sqlite3.OperationalError("disk I/O error")

        def failing_put_back(*args):
            raise checkpoints.GitError("index.lock exists", 500)
        if outcome != "recorded":
            monkeypatch.setattr(cp, "commit_rewind", failing_commit)
        if outcome == "unsettled":
            monkeypatch.setattr(checkpointer, "put_git_state", failing_put_back)

        task = asyncio.create_task(m.rewind(sid, 1))
        await asyncio.wait_for(restoring.started.wait(), WAIT)
        await end_block(task, cancels)
        assert m.operations == {sid: "rewind"} and not task.done()
        restoring.go.set()
        with pytest.raises(asyncio.CancelledError if outcome == "recorded" else HarnessError):
            await task

        assert m.operations == {}
        assert undo_refs(m, sid) == ""
        row = m.db.sessions.get_session(sid)
        if outcome == "recorded":
            assert not (ws / "extra.txt").exists() and not (ws / "b.txt").exists()
            assert (ws / "app.py").read_text() == "VALUE = 2\n"
            assert row["turn_seq"] == 1 and len(events(m, sid, "rewound")) == 1
            assert row["context"] == cp.store(row).load_turn(1)[0]
            assert not m.unsettled
        elif outcome == "undone":
            assert state() == before and not m.unsettled
        else:
            assert sid in m.unsettled and checkpoints.UNSETTLED in row["run"]
            with pytest.raises(HarnessError) as refused:
                await m.send(sid, "on mismatched files")
            assert refused.value.status == 409 and "rewind" in str(refused.value)
    run(body)


def test_a_claim_refused_or_cancelled_while_it_is_taken_leaves_nothing_held(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)

    async def body():
        _expired(m, "one")
        async with m._exclusive("one", "review", "busy"):
            with pytest.raises(HarnessError) as refused:
                async with m._erase_claim("one"):
                    raise AssertionError("claimed twice")
            assert refused.value.status == 409 and m.operations == {"one": "review"}
        assert m.operations == {}

        async def claim():
            async with m._exclusive("one", "review", "busy"):
                raise AssertionError("a cancelled claim ran its block")
        task = asyncio.create_task(claim())
        task.cancel()                                      # before its write: the write may still land
        with pytest.raises(asyncio.CancelledError):
            await task
        assert m.operations == {}
    try:
        run(body)
    finally:
        m.db.close()


def test_a_run_started_under_a_claim_is_not_work_the_claim_waits_for(tmp_path, monkeypatch):
    """A fork starts its child's run while it holds the parent: the parent is free again when the fork is done,
    however long the child's threads go on."""
    m = _manager(tmp_path, monkeypatch)

    async def body():
        _expired(m, "one")
        worker = Blocked()
        async with m._exclusive("one", "fork", "busy"):
            m._spawn_task("child", asyncio.to_thread(worker))
            await asyncio.wait_for(worker.started.wait(), WAIT)
        assert m.operations == {} and not worker.ended.is_set()
        worker.go.set()
        await m.tasks["child"]
    try:
        run(body)
    finally:
        m.db.close()


def test_a_cancel_is_raised_once_failing_work_under_the_claim_has_ended(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)

    async def body():
        _expired(m, "one")

        def fail():
            raise OSError("no space left")
        worker = Blocked(fail)

        async def claimed():
            async with m._exclusive("one", "review", "busy"):
                await asyncio.to_thread(worker)
        task = asyncio.create_task(claimed())
        await asyncio.wait_for(worker.started.wait(), WAIT)
        await end_block(task, 2)
        assert m.operations == {"one": "review"}
        worker.go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert m.operations == {}
    try:
        run(body)
    finally:
        m.db.close()
