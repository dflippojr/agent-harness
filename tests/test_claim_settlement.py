"""A session claim lasts until the work started under it has ended, however the claimed block ends.

Each test blocks a worker thread started under a claim, ends the claimed block (one cancel, a second cancel, or an
error raised beside the worker) and checks that `Manager.operations` still holds the session until the worker is let
go. The worker signals the loop when it starts and waits on an event the test sets. `watch_releases` also notes any
release that happens while a worker runs, whenever that is, and `end_block` gives an early one time to happen. All
data is synthetic, under `tmp_path`.

Three tests are controls: they pass with or without claims that wait for their work, and say so.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from asyncio import to_thread as renamed_thread
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from harness import checkpointer, checkpoints, claims, cli_domains, namespace_audit
from harness.config import BackendConfig
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness.session_store import SessionStore

from host_git import needs_host_git
from test_checkpoints import later_work
from test_daemon import Script, events
from test_app_stores import _session
from test_maintenance_workspace_errors import _expired, _manager
from test_namespace_audit import _hosted, create, setup  # noqa: F401 - `setup` is a fixture
from test_phase3 import finished

WAIT = 30
GRACE = 0.05        # seconds an early release gets to show itself; too short can only miss one, never fail a test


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


class _Watched(dict):
    """`Manager.operations`, noting each claim given up while a worker of the test runs."""

    def __init__(self, held):
        super().__init__(held)
        self.early: list[str] = []

    def pop(self, sid, *default):
        if sid in self and any(w.started.is_set() and not w.ended.is_set() for w in Blocked.every):
            self.early.append(sid)
        return super().pop(sid, *default)


def watch_releases(m) -> list[str]:
    """The sessions whose claim `m` gives up while a worker still runs, from now on."""
    m.operations = m.maintenance.operations = _Watched(m.operations)
    return m.operations.early


async def settle_loop() -> None:
    """Let every callback and task that is ready now run."""
    for _ in range(50):
        await asyncio.sleep(0)


async def end_block(task: asyncio.Task, cancels: int) -> None:
    """Cancel `task` that often, then give it `GRACE` to end: if its claim did not wait for the worker, it ends at
    once, and this comes back."""
    for _ in range(cancels):
        task.cancel()
        await settle_loop()
    await asyncio.wait({task}, timeout=GRACE)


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
        worker, held, early = Blocked(), {}, watch_releases(m)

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
        assert worker.ended.is_set() and m.operations == {} and early == []
    try:
        run(body)
    finally:
        m.db.close()


def test_the_check_above_can_fail(tmp_path, monkeypatch):
    """Control (passes without claims that wait for their work, too) for the test above: with a pool the test owns in
    place of the loop's, the same steps end the other way round, so each check above is able to fail."""
    m = _manager(tmp_path, monkeypatch)

    async def body():
        _expired(m, "one")
        worker, early = Blocked(), watch_releases(m)
        with ThreadPoolExecutor(max_workers=1) as own:
            async def claimed():
                async with m._exclusive("one", "review", "busy"):
                    await asyncio.get_running_loop().run_in_executor(own, worker)
            task = asyncio.create_task(claimed())
            await asyncio.wait_for(worker.started.wait(), WAIT)
            await end_block(task, 1)
            assert not worker.ended.is_set()
            assert m.operations == {} and task.cancelled() and early == ["one"]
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
        dropping, early = Blocked(m.db.drop_app), watch_releases(m)
        monkeypatch.setattr(m.db, "drop_app", dropping)
        task = asyncio.create_task(m.erase_app(scope))
        await asyncio.wait_for(dropping.started.wait(), WAIT)
        await end_block(task, cancels)

        assert not dropping.ended.is_set() and m.db.store_path(scope).exists()
        assert m.operations == {sid: "erase"} and not task.done()
        dropping.go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert dropping.ended.is_set() and m.operations == {} and early == []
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
        restoring, early = Blocked(cp.restore), watch_releases(m)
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

        assert m.operations == {} and early == []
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


async def cut_off_while_restoring(tmp_path, monkeypatch):
    """Start a rewind and come back while its files are being restored: the loop then ends around it."""
    m, sid, ws, _ = await later_work(tmp_path)
    cp = m.runner.checkpointer
    cp._unreclaimed.clear()
    restoring = Blocked(cp.restore)
    monkeypatch.setattr(cp, "restore", restoring)
    rewinding = asyncio.create_task(m.rewind(sid, 1))
    await asyncio.wait_for(restoring.started.wait(), WAIT)
    return m, sid, ws, rewinding                    # the caller keeps the task, so that it is not collected


async def restarted(old, sid: str, check) -> None:
    """A daemon started on the data `old` left, for `check`."""
    m = Manager(old.cfg, chat=Script([Completion(content="done")] * 4))
    await m.start(maintenance=False)
    try:
        await check(m, m.db.sessions.get_session(sid))
    finally:
        await m.stop()
        m.db.close()


async def refuses_sends_until_a_rewind(m, sid: str, ws) -> None:
    with pytest.raises(HarnessError) as refused:
        await m.send(sid, "on mismatched files")
    assert refused.value.status == 409 and "rewind" in str(refused.value)
    await m.rewind(sid, 1)
    assert (ws / "app.py").read_text() == "VALUE = 2\n" and not (ws / "b.txt").exists()
    await m.send(sid, "after the rewind")
    assert {"role": "user", "content": "after the rewind"} in (await finished(m, sid))["context"]


@needs_host_git
def test_a_rewind_cut_off_by_shutdown_is_settled_at_the_next_start(tmp_path, monkeypatch):
    """The loop ends while the files are being restored, so nothing records or undoes the rewind: the next start
    finds files and conversation apart, and refuses sends until a rewind succeeds."""
    left = {}

    async def body():
        left["m"], left["sid"], left["ws"], left["rewinding"] = await cut_off_while_restoring(tmp_path, monkeypatch)
    run(body)
    m, sid, ws = left["m"], left["sid"], left["ws"]
    row = m.db.sessions.get_session(sid)
    assert not (ws / "b.txt").exists() and row["turn_seq"] == 2 and not events(m, sid, "rewound")    # half done
    assert undo_refs(m, sid) and checkpoints.UNSETTLED not in row["run"]
    m.db.close()

    async def check(m, row):
        assert undo_refs(m, sid) == ""
        assert checkpoints.UNSETTLED in row["run"] and m.operations == {}
        await refuses_sends_until_a_rewind(m, sid, ws)
    asyncio.run(restarted(m, sid, check))


@pytest.mark.parametrize("packed", [False, True])
@needs_host_git
def test_a_rewind_recorded_but_not_released_goes_on_at_the_next_start(tmp_path, monkeypatch, packed):
    """The daemon ends between the record and the release: files and conversation agree, so nothing is refused."""
    left = {}

    async def body():
        m, sid, _, _ = await later_work(tmp_path)
        monkeypatch.setattr(m.runner.checkpointer, "release", lambda done: None)
        left["m"], left["sid"] = m, sid
        await m.rewind(sid, 1)
        assert undo_refs(m, sid)
        if packed:
            m.runner.checkpointer.store(m.db.sessions.get_session(sid))._git(None, None, "pack-refs", "--all")
    run(body)
    m, sid = left["m"], left["sid"]
    m.db.close()

    async def check(m, row):
        assert undo_refs(m, sid) == ""
        assert not m.unsettled and checkpoints.UNSETTLED not in row["run"] and row["turn_seq"] == 1
        await m.send(sid, "after the restart")
        assert {"role": "user", "content": "after the restart"} in (await finished(m, sid))["context"]
    asyncio.run(restarted(m, sid, check))


@needs_host_git
def test_a_cut_off_rewind_stays_held_until_it_is_recorded_as_unsettled(tmp_path, monkeypatch):
    """While the mark cannot be written, sends are refused from memory and the hold is kept, so a later start still
    finds the session."""
    left = {}

    async def body():
        left["m"], left["sid"], left["ws"], left["rewinding"] = await cut_off_while_restoring(tmp_path, monkeypatch)
    run(body)
    m, sid, ws = left["m"], left["sid"], left["ws"]
    m.db.close()
    patch_run = SessionStore.patch_run

    def failing_mark(self, sid, /, **fields):
        if checkpoints.UNSETTLED in fields:
            raise sqlite3.OperationalError("disk I/O error")
        return patch_run(self, sid, **fields)

    async def unrecorded(m, row):
        assert checkpoints.UNSETTLED not in row["run"] and undo_refs(m, sid)
        with pytest.raises(HarnessError) as refused:
            await m.send(sid, "on mismatched files")
        assert refused.value.status == 409
    with monkeypatch.context() as failing:
        failing.setattr(SessionStore, "patch_run", failing_mark)
        asyncio.run(restarted(m, sid, unrecorded))

    async def recorded(m, row):
        assert checkpoints.UNSETTLED in row["run"] and undo_refs(m, sid) == ""
        await refuses_sends_until_a_rewind(m, sid, ws)
    asyncio.run(restarted(m, sid, recorded))


@pytest.mark.parametrize("recorded", [True, False])
@needs_host_git
def test_files_a_failed_rewind_could_not_put_back_refuse_sends(tmp_path, monkeypatch, recorded):
    """The restore fails halfway and so does putting the workspace back: sends are refused at once, and after a
    restart, where the hold stands in for a mark that could not be recorded."""
    left = {}
    patch_run = SessionStore.patch_run

    def failing(*args):
        raise checkpoints.GitError("index.lock exists", 500)

    def failing_mark(self, sid, /, **fields):
        if checkpoints.UNSETTLED in fields:
            raise sqlite3.OperationalError("disk I/O error")
        return patch_run(self, sid, **fields)

    async def body():
        m, sid, left["ws"], _ = await later_work(tmp_path)
        left["m"], left["sid"] = m, sid
        remove = checkpoints.Store._remove

        def remove_one(workspace, rel):     # b.txt is later than any checkpoint
            return [f"{rel}: in use"] if rel == "b.txt" else remove(workspace, rel)
        with monkeypatch.context() as broken:
            broken.setattr(checkpoints.Store, "_remove", staticmethod(remove_one))
            broken.setattr(checkpointer, "put_git_state", failing)
            if not recorded:
                broken.setattr(SessionStore, "patch_run", failing_mark)
            with pytest.raises(HarnessError) as failed:
                await m.rewind(sid, 1)
        assert "could not be put back" in str(failed.value)
        with pytest.raises(HarnessError) as refused:
            await m.send(sid, "on mismatched files")
        assert refused.value.status == 409 and "rewind" in str(refused.value)
        assert (undo_refs(m, sid) == "") is recorded
        assert (checkpoints.UNSETTLED in m.db.sessions.get_session(sid)["run"]) is recorded
    run(body)
    left["m"].db.close()

    async def check(m, row):
        assert checkpoints.UNSETTLED in row["run"] and undo_refs(m, left["sid"]) == ""
        await refuses_sends_until_a_rewind(m, left["sid"], left["ws"])
    asyncio.run(restarted(left["m"], left["sid"], check))


@pytest.mark.parametrize("fault", ["restore", "undo", "undo after the record", "hold"])
@needs_host_git
def test_a_rewind_that_ends_in_an_unexpected_error_refuses_sends(tmp_path, monkeypatch, fault):
    """Files are already changed when the restore, or putting them back, raises an error nobody planned for, or when
    the hold cannot be read after both failed: sends are refused until a rewind succeeds."""
    calls, restore = [], checkpoints.Store.restore

    def unexpected() -> None:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    def failing_restore(store, workspace, sha, plan=None):
        calls.append(sha)
        if fault == "undo after the record" and len(calls) == 1:
            return restore(store, workspace, sha, plan)
        (workspace / "b.txt").unlink(missing_ok=True)
        if fault == "hold" or (fault == "undo" and len(calls) == 1):
            return ["extra.txt: in use"]
        return unexpected()

    def failing_commit(*args):
        raise sqlite3.OperationalError("disk I/O error")

    def unreadable(store, sid):
        raise PermissionError(13, "Permission denied")

    async def body():
        m, sid, ws, _ = await later_work(tmp_path)
        with monkeypatch.context() as broken:
            broken.setattr(checkpoints.Store, "restore", failing_restore)
            if fault == "undo after the record":
                broken.setattr(m.runner.checkpointer, "commit_rewind", failing_commit)
            if fault == "hold":
                broken.setattr(checkpoints.Store, "holds", unreadable)
            with pytest.raises(HarnessError if fault == "hold" else UnicodeDecodeError) as failed:
                await m.rewind(sid, 1)
        assert fault != "hold" or "could not be put back" in str(failed.value)
        assert len(calls) == (1 if fault == "restore" else 2)
        row = m.db.sessions.get_session(sid)
        assert not (ws / "b.txt").exists() and row["turn_seq"] == 2 and m.operations == {}       # half done
        with pytest.raises(HarnessError) as refused:
            await m.send(sid, "on mismatched files")
        assert refused.value.status == 409 and "rewind" in str(refused.value)
        assert checkpoints.UNSETTLED in row["run"]
        assert (undo_refs(m, sid) != "") is (fault == "hold")       # released once recorded, if known to be held
        await refuses_sends_until_a_rewind(m, sid, ws)
        assert undo_refs(m, sid) == "" and not m.unsettled
    run(body)


@pytest.mark.parametrize("fault", ["lookup", "store"])
@needs_host_git
def test_a_start_up_scan_settles_the_other_sessions_when_one_cannot_be_read(tmp_path, monkeypatch, fault):
    """Two sessions are held at the start, and the row or the store of one cannot be read then: the other is settled
    as ever, and the unread one refuses sends too, keeping its hold for the next start."""
    left = {}

    async def body():
        m, left["sid"], left["ws"], left["rewinding"] = await cut_off_while_restoring(tmp_path, monkeypatch)
        left["m"] = m
        m.db.sessions.insert_session(_session("unread", workspace=str(tmp_path / "unread")))
        store = m.runner.checkpointer.store(m.db.sessions.get_session("unread"))
        store.init()
        store.hold("unread", store._git(None, None, "mktree", input_="").out.strip())
    run(body)
    m, sid = left["m"], left["sid"]
    m.db.close()
    get_session, holds = SessionStore.get_session, checkpoints.Store.holds

    def unread_row(self, sid):
        if sid == "unread":
            raise sqlite3.DatabaseError("database disk image is malformed")
        return get_session(self, sid)

    def unread_store(store, sid):
        if sid == "unread":
            raise PermissionError(13, "Permission denied")
        return holds(store, sid)

    with monkeypatch.context() as broken:
        if fault == "lookup":
            broken.setattr(SessionStore, "get_session", unread_row)
        else:
            broken.setattr(checkpoints.Store, "holds", unread_store)

        async def check(m, row):
            broken.undo()                                       # only the start-up could not read it
            assert checkpoints.UNSETTLED in row["run"] and undo_refs(m, sid) == ""
            await refuses_sends_until_a_rewind(m, sid, left["ws"])
            with pytest.raises(HarnessError) as refused:
                await m.send("unread", "on files nobody looked at")
            assert refused.value.status == 409 and "rewind" in str(refused.value)
            assert undo_refs(m, "unread")
            assert checkpoints.UNSETTLED not in m.db.sessions.get_session("unread")["run"]
        asyncio.run(restarted(m, sid, check))


def test_unfinished_rewinds_are_found_for_every_account(tmp_path, monkeypatch):
    """The owner's, a member's and an App's checkpoint folders are all looked through."""
    m = _manager(tmp_path, monkeypatch)
    cp = m.runner.checkpointer
    try:
        rows = {"own": {}, "member": {"owner_id": "u-1"}, "app": {"app_id": "ha-test"}}
        for sid, extra in rows.items():
            m.db.sessions.insert_session(_session(sid, workspace=str(tmp_path / sid), **extra))
            store = cp.store(m.db.sessions.get_session(sid))
            store.init()
            store.hold(sid, store._git(None, None, "mktree", input_="").out.strip())
        assert len({cp.store(m.db.sessions.get_session(sid)).base.parent for sid in rows}) == 3
        def look() -> tuple[set[str], list[str]]:
            found, unread = cp.unfinished_rewinds()
            return {s["id"] for s, _ in found}, unread
        assert look() == (set(rows), [])
        holds, iterdir = checkpoints.Store.holds, Path.iterdir
        own_root = cp.store(m.db.sessions.get_session("own")).base.parent

        def unreadable(store, sid):
            if sid == "own":
                raise PermissionError(13, "Permission denied")
            return holds(store, sid)

        def unlisted(path):
            if path == own_root:
                raise PermissionError(13, "Permission denied")
            return iterdir(path)
        with monkeypatch.context() as broken:                   # one that cannot be read does not hide the others
            broken.setattr(checkpoints.Store, "holds", unreadable)
            assert look() == ({"member", "app"}, ["own"])
        with monkeypatch.context() as broken:                   # nor does a folder that cannot be listed
            broken.setattr(Path, "iterdir", unlisted)
            assert look() == ({"member", "app"}, [])
        for s, store in cp.unfinished_rewinds()[0]:
            store.release(s["id"])
        assert look() == (set(), [])
    finally:
        m.db.close()


def failing_drop(m, monkeypatch) -> None:
    async def drop(sid, context=None):
        raise HarnessError(502, "the discard failed")
    monkeypatch.setattr(m, "_compare_drop", drop)


def test_a_compare_rollback_holds_the_member_whose_workspace_it_removes(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    failing_drop(m, monkeypatch)

    async def body():
        ws = _expired(m, "one", compare_group="g")
        removing, early = Blocked(m.maintenance.remove_workspace), watch_releases(m)
        monkeypatch.setattr(m.maintenance, "remove_workspace", removing)
        task = asyncio.create_task(m._compare_rollback([{"id": "one"}]))
        await asyncio.wait_for(removing.started.wait(), WAIT)
        await end_block(task, 2)
        assert m.operations == {"one": "review"} and not task.done()
        with pytest.raises(HarnessError) as refused:
            await m.send("one", "carry on")
        assert refused.value.status == 409
        removing.go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert m.operations == {} and early == [] and not ws.exists()
    try:
        run(body)
    finally:
        m.db.close()


@pytest.mark.parametrize("busy", ["held", "running"])
def test_a_compare_rollback_keeps_a_member_that_is_busy(tmp_path, monkeypatch, busy):
    m = _manager(tmp_path, monkeypatch)
    failing_drop(m, monkeypatch)

    async def body():
        ws = _expired(m, "one", compare_group="g")
        if busy == "held":
            async with m._exclusive("one", "review", "busy"):
                await m._compare_rollback([{"id": "one"}])
                assert m.operations == {"one": "review"}
        else:
            m.db.sessions.update_session("one", status="running")
            await m._compare_rollback([{"id": "one"}])
        row = m.db.sessions.get_session("one")
        assert ws.exists() and not row["workspace_removed"] and row["review"] == ""
        assert row["compare_group"] == ""                       # reachable as a session of its own
        assert m.operations == {}
    try:
        run(body)
    finally:
        m.db.close()


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("during", ["run", "version"])
def test_a_cancelled_erase_holds_its_session_until_the_eraser_container_is_removed(setup, monkeypatch, cancels,  # noqa: F811
                                                                                   during):
    """Cancelled while its CLI history eraser runs, or while that eraser is being confirmed gone: ending the waiting
    client does not end the container, so the claim lasts until it is removed. Its name is recorded, and the next
    erase confirms that it is gone before it starts another."""
    m, client, _, apps, headers = setup
    scope, sid = apps[0][0]["id"], create(client, headers[0])
    m.cfg.backends["claude"] = BackendConfig(enabled=True)
    _hosted(m, sid)
    calls = []

    async def body():
        reached, removing, removed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def docker(command, **_kwargs):
            calls.append(command[1])
            if command[1] == "volume":  # the session's volume exists
                return 0, "[{}]", ""
            if command[1] == during and calls.count(during) == 1:
                reached.set()
                await asyncio.Event().wait()                    # until it is cancelled
            if command[1] == "rm":
                removing.set()
                await removed.wait()
            return {"run": (124, "", "timed out"), "version": (0, "28.0.0", ""), "rm": (0, "", "")}.get(
                command[1], (1, "", f"Error: No such container: {command[-1]}"))
        monkeypatch.setattr(cli_domains, "run_cmd", docker)
        task = asyncio.create_task(m.erase_session(sid))
        await asyncio.wait_for(reached.wait(), WAIT)
        task.cancel()
        await settle_loop()
        assert removing.is_set() and not task.done()            # red before: the erase is over, the container is not
        await end_block(task, cancels - 1)
        assert m.operations == {sid: "erase"} and not task.done()
        with pytest.raises(HarnessError) as refused:
            await m.send(sid, "carry on")
        assert refused.value.status == 409
        removed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert m.operations == {} and m.db.sessions.get_session(sid) is not None
        assert calls[-3:] == ["version", "rm", "inspect"]
        assert len(namespace_audit.pending_erasers(m.db, scope)) == 1
    run(body)

    async def erased(*args, **kwargs):
        calls.append("erase")
    monkeypatch.setattr(cli_domains, "erase_history", erased)
    calls.clear()

    async def docker_again(command, **_kwargs):
        calls.append(command[1])
        if command[1] == "volume":  # the session's volume exists
            return 0, "[{}]", ""
        return {"version": (0, "28.0.0", ""), "rm": (0, "", "")}.get(
            command[1], (1, "", f"Error: No such container: {command[-1]}"))
    monkeypatch.setattr(cli_domains, "run_cmd", docker_again)
    assert asyncio.run(m.erase_session(sid))
    assert calls == ["version", "rm", "inspect", "erase"] and m.db.sessions.get_session(sid) is None
    assert namespace_audit.pending_erasers(m.db, scope) == []


def test_a_cancelled_erase_whose_eraser_may_still_run_blocks_the_next_one(setup, monkeypatch):  # noqa: F811
    """Docker cannot be reached when the erase is cancelled: the recorded name refuses every later erase of the
    namespace until Docker answers."""
    m, client, _, apps, headers = setup
    scope, sid = apps[0][0]["id"], create(client, headers[0])
    m.cfg.backends["claude"] = BackendConfig(enabled=True)
    _hosted(m, sid)
    started = []

    async def body():
        running = asyncio.Event()

        async def docker(command, **_kwargs):
            if command[1] == "volume":  # the session's volume exists
                return 0, "[{}]", ""
            if command[1] == "run":
                started.append(command[command.index("--name") + 1])
                running.set()
                await asyncio.Event().wait()
            return 1, "", "Cannot connect to the Docker daemon"
        monkeypatch.setattr(cli_domains, "run_cmd", docker)
        task = asyncio.create_task(m.erase_session(sid))
        await asyncio.wait_for(running.wait(), WAIT)
        await end_block(task, 1)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [p["eraser"] for p in namespace_audit.pending_erasers(m.db, scope)] == started
        with pytest.raises(HarnessError) as refused:
            await m.erase_session(sid)
        assert refused.value.code == "erase_unconfirmed" and len(started) == 1
    run(body)
    assert m.db.sessions.get_session(sid) is not None


@pytest.mark.parametrize("cancels", [1, 2])
def test_a_cancelled_erase_of_an_owner_session_holds_it_until_its_files_are_gone(tmp_path, monkeypatch, cancels):
    m = _manager(tmp_path, monkeypatch)

    async def body():
        ws = _expired(m, "one")
        async with m._exclusive("one", "review", "busy"):
            with pytest.raises(HarnessError) as refused:
                await m.erase_session("one")
            assert refused.value.status == 409 and ws.exists()
        erasing, early = Blocked(m._erase_files), watch_releases(m)
        monkeypatch.setattr(m, "_erase_files", erasing)
        task = asyncio.create_task(m.erase_session("one"))
        await asyncio.wait_for(erasing.started.wait(), WAIT)
        await end_block(task, cancels)
        assert m.operations == {"one": "erase"} and not task.done()
        erasing.go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert m.operations == {} and early == [] and not ws.exists()
    try:
        run(body)
    finally:
        m.db.close()


def test_a_claim_refused_or_cancelled_while_it_is_taken_leaves_nothing_held(tmp_path, monkeypatch):
    """Control (passes without claims that wait for their work, too): how a claim is refused did not change."""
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
    however long the child's threads go on. Control (passes without claims that wait for their work, too): it keeps
    that waiting from reaching too far."""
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
        worker, early = Blocked(fail), watch_releases(m)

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
        assert m.operations == {} and early == []
    try:
        run(body)
    finally:
        m.db.close()


# The loop's earlier default executor, replaced by the pool that records a claim's work (#1184)
@contextlib.asynccontextmanager
async def _claimed():
    async def take():
        pass
    async with claims.held(take, lambda: None):
        yield


def test_the_first_claim_shuts_the_loops_earlier_executor_down():
    async def body():
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: None)
        earlier = loop._default_executor
        threads = list(earlier._threads)
        async with _claimed():
            assert loop._default_executor is not earlier
        with pytest.raises(RuntimeError):
            earlier.submit(lambda: None)
        for thread in threads:  # its idle threads end, and nothing waited for them
            await asyncio.to_thread(thread.join, WAIT)
            assert not thread.is_alive()
    asyncio.run(body())


def test_jobs_running_and_queued_on_the_earlier_executor_still_finish():
    async def body():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        worker = Blocked(then=lambda: "running")
        running = loop.run_in_executor(None, worker)
        await worker.started.wait()
        queued = loop.run_in_executor(None, lambda: "queued")
        async with _claimed():
            assert not running.done() and not queued.done()  # the claim did not wait for them
            assert await asyncio.to_thread(lambda: "claimed") == "claimed"
        worker.go.set()
        assert await asyncio.wait_for(asyncio.gather(running, queued), WAIT) == ["running", "queued"]
    run(body)


@pytest.mark.parametrize("attribute", [True, False], ids=["no-executor-yet", "no-such-attribute"])
def test_a_loop_without_an_earlier_executor_gets_one_pool_for_every_claim(attribute):
    async def body():
        loop = asyncio.get_running_loop()
        if not attribute:  # a loop that is not asyncio's own may not have the private name
            del loop._default_executor
        async with _claimed():
            pool = loop._default_executor
            assert await asyncio.to_thread(lambda: 1) == 1
        async with _claimed():
            assert loop._default_executor is pool
            assert await asyncio.to_thread(lambda: 2) == 2
    asyncio.run(body())
