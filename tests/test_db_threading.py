"""SQLite off the event loop (#294): one writer thread, a pool of read-only WAL connections, awaitable API."""

import asyncio
import contextlib
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from harness import metrics
from harness.bus import EventBus
from harness.db import Database
from harness_modules.skills.store import SkillRecordStore
from waits import scaled


def _session(sid: str) -> dict:
    now = time.time()
    return {"id": sid, "project": "scratch", "target": "local", "model": "fake", "title": sid, "status": "running",
            "workspace": "/w", "created_at": now, "updated_at": now, "context": "[]"}


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    d.sessions.insert_session(_session("s1"))
    yield d
    d.close()


def test_writes_run_on_the_writer_thread_and_reads_on_a_read_only_connection(db):
    seen = {}

    def probe():
        seen["write_thread"] = threading.current_thread().name
        seen["write_conn_is_writer"] = db.conn is db._wconn
    db.write(probe)
    assert seen == {"write_thread": "harness-db-writer", "write_conn_is_writer": True}
    with db.reading() as conn:
        assert conn is not db._wconn
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM sessions")
    assert db.sessions.get_session("s1")["status"] == "running"


def test_write_is_one_transaction_and_rolls_back_on_error(db):
    def fail():
        db.sessions.update_session("s1", status="done")
        db.sessions.insert_event("s1", "status", {"status": "done"})
        raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        db.write(fail)
    assert db.sessions.get_session("s1")["status"] == "running"
    assert db.sessions.events("s1") == []


def test_nested_write_joins_the_outer_transaction(db):
    def inner():
        db.sessions.update_session("s1", status="queued")

    def outer():
        db.write(inner)
        assert db.in_transaction()
        raise RuntimeError("undo both")
    with pytest.raises(RuntimeError):
        db.write(outer)
    assert db.sessions.get_session("s1")["status"] == "running"


def test_reads_inside_a_write_see_its_uncommitted_changes(db):
    def change_and_read():
        db.sessions.update_session("s1", status="queued")
        return db.sessions.get_session("s1")["status"]
    assert db.write(change_and_read) == "queued"


def test_emit_inside_a_transaction_publishes_after_commit_in_the_caller_thread(db):
    bus = EventBus(db)
    heard = []
    bus.add_listener(lambda e: heard.append((e["type"], threading.current_thread().name,
                                             db.sessions.get_session("s1")["status"])))

    def change():
        db.sessions.update_session("s1", status="done")
        bus.emit("s1", "status", {"status": "done"})
        assert heard == []  # not before the commit
    db.write(change)
    assert heard == [("status", threading.current_thread().name, "done")]


def test_emit_is_dropped_with_a_rolled_back_transaction(db):
    bus = EventBus(db)
    heard = []
    bus.add_listener(heard.append)

    def change():
        bus.emit("s1", "status", {"status": "done"})
        raise RuntimeError("abort")
    with pytest.raises(RuntimeError):
        db.write(change)
    assert heard == [] and db.sessions.events("s1") == []


def test_a_slow_write_does_not_block_reads_or_the_event_loop(db):
    async def run():
        started, release, released = threading.Event(), threading.Event(), []

        def slow():
            started.set()
            db.sessions.update_session("s1", status="done")
            released.append(release.wait(scaled(30)))  # the transaction stays open until the loop has read

        write = asyncio.create_task(db.awrite(slow))
        assert await asyncio.to_thread(started.wait, scaled(10))
        for _ in range(5):  # the loop keeps turning while the writer is busy
            await asyncio.sleep(0)
        status = (await asyncio.wait_for(db.sessions.aio.get_session("s1"), scaled(10)))["status"]
        still_writing = not write.done()
        release.set()
        await write
        return status, still_writing, released

    status, still_writing, released = asyncio.run(run())
    assert status == "running"  # the reader sees the last commit, not the open transaction
    assert still_writing and released == [True]


def test_aio_methods_and_aemit(db):
    bus = EventBus(db)
    sub = bus.subscribe("s1")

    async def run():
        event = await bus.aemit("s1", "user_message", {"content": "parser cache"})
        await db.sessions.aio.update_session("s1", status="done")
        return event, await db.sessions.aio.get_session("s1"), sub.queue.get_nowait()

    event, s, published = asyncio.run(run())
    assert s["status"] == "done"
    assert published["seq"] == event["seq"] == db.sessions.last_event_seq("s1")


def test_awrite_returns_the_callable_result(db):
    async def run():
        return await db.awrite(lambda: db.sessions.insert_event("s1", "note", {"text": "x"})["seq"])
    assert asyncio.run(run()) == db.sessions.last_event_seq("s1")


def test_cancelling_an_awrite_still_delivers_its_events_once(db):
    """The commit happens on the writer whether or not its awaiter is still there, so its events must too."""
    bus = EventBus(db)
    heard = []
    bus.add_listener(lambda e: heard.append((e["type"], db.sessions.get_session("s1")["status"])))
    release = threading.Event()

    def finish():
        release.wait(5)
        db.sessions.update_session("s1", status="done")
        bus.emit("s1", "status", {"status": "done"})

    async def run():
        write = asyncio.create_task(db.awrite(finish))
        await asyncio.sleep(0.05)  # the writer holds the transaction open
        write.cancel()
        await asyncio.sleep(0.05)
        assert not write.done()  # the cancel waits for the commit, as a blocking write would
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await write
        assert heard == [("status", "done")]  # delivered before the cancel surfaced
        await db.awrite(lambda: None)

    asyncio.run(run())
    assert heard == [("status", "done")]
    assert [e["type"] for e in db.sessions.events("s1")] == ["status"]


def test_cancelling_aemit_still_publishes_the_event(db):
    bus = EventBus(db)
    sub = bus.subscribe("s1")
    release = threading.Event()

    async def run():
        blocker = asyncio.create_task(db.awrite(lambda: release.wait(5)))
        emit = asyncio.create_task(bus.aemit("s1", "run_finished", {"status": "done"}))
        await asyncio.sleep(0.05)
        emit.cancel()
        release.set()
        await blocker
        await asyncio.gather(emit, return_exceptions=True)
        return emit.cancelled(), sub.queue.get_nowait()

    cancelled, published = asyncio.run(run())
    assert cancelled
    assert published["type"] == "run_finished" and published["seq"] == db.sessions.last_event_seq("s1")
    assert sub.queue.empty()


def test_close_stops_the_writer_and_refuses_new_work(tmp_path):
    d = Database(tmp_path / "c.db")
    writer = d._writer
    d.close()
    assert not writer.is_alive()
    with pytest.raises(sqlite3.ProgrammingError):
        d.sessions.insert_session(_session("s2"))
    d.close()  # idempotent


def test_metrics_aggregates_run_on_a_read_connection_and_are_cached(db, monkeypatch):
    monkeypatch.setattr(metrics, "CORE_CACHE_SECONDS", 10.0)
    calls = []
    real = metrics._core_rows

    def counting(d):
        calls.append(d.conn is not d._wconn and threading.current_thread().name != "harness-db-writer")
        return real(d)
    monkeypatch.setattr(metrics, "_core_rows", counting)
    with db.reading():
        metrics._cached_core_rows(db)
        db.sessions.insert_event("s1", "error", {"message": "x"})
        rows = metrics._cached_core_rows(db)
    assert calls == [True]
    assert rows["kinds"].get("error", 0) == 0  # served from the cache
    monkeypatch.setattr(metrics, "CORE_CACHE_SECONDS", 0.0)
    with db.reading():
        assert metrics._cached_core_rows(db)["kinds"]["error"] == 1
    assert len(calls) == 2


def _observe_between_statements(db, marker: str, look):
    """Each time the writer starts a statement containing `marker`, run look() on a pooled reader in another
    thread (as a concurrent API request would) and record what it saw. Earlier statements of the same write
    have run by then; a reader must see none of them until the whole write commits."""
    seen: list = []

    def trace(sql: str) -> None:
        if marker in sql:
            t = threading.Thread(target=lambda: seen.append(db.read(look)))
            t.start()
            t.join(timeout=10)
    db.write(lambda: db._wconn.set_trace_callback(trace))
    return seen


def test_a_reader_never_sees_an_event_without_its_search_index_row(db):
    def look():
        return (len(db.sessions.events("s1")),
                db.conn.execute("SELECT COUNT(*) FROM search_index WHERE session_id = 's1'").fetchone()[0])
    seen = _observe_between_statements(db, "INSERT INTO search_index", look)
    db.sessions.insert_event("s1", "tool_result", {"name": "run_cmd", "output": "needle"})
    assert seen == [(0, 0)]  # not (1, 0): the event and its index row commit together
    assert db.read(look) == (1, 1) and [h["seq"] for h in db.sessions.search_events("needle")]
    asyncio.run(db.sessions.aio.insert_event("s1", "tool_result", {"name": "run_cmd", "output": "haystack"}))
    assert seen == [(0, 0), (1, 1)] and db.read(look) == (2, 2)  # the awaitable path is atomic too


def test_a_reader_never_sees_an_empty_allowlist_mid_save(db):
    """A module store's multi-statement write is one transaction on the core writer, as a Database method's is."""
    skills = SkillRecordStore(db)
    skills.set_skill_allowlist("commit-style", ["alpha", "beta"])
    seen = _observe_between_statements(db, "INSERT INTO skill_project_allowlist",
                                       lambda: skills.skill_allowlist("commit-style"))
    skills.set_skill_allowlist("commit-style", ["alpha", "beta", "gamma"])
    assert seen and all(s == ["alpha", "beta"] for s in seen)  # never [] or part-way between DELETE and INSERTs
    assert skills.skill_allowlist("commit-style") == ["alpha", "beta", "gamma"]


def _reads_at_once(db: Database, count: int = 6) -> list[int]:
    """`count` reads while one connection is held: more are made, or they wait for that one."""
    found: list[int] = []

    def read():
        found.append(db.read(lambda: db.conn.execute("SELECT count(*) FROM sessions").fetchone()[0]))
    threads = [threading.Thread(target=read, daemon=True) for _ in range(count)]
    with db.reading():
        for thread in threads:
            thread.start()
        threads[0].join(timeout=0.3)
    for thread in threads:
        thread.join(timeout=scaled(10))
    return found


@pytest.mark.parametrize("name", ["t.db", "a b%20c#d é.db", "a link"])
def test_more_read_connections_are_made_to_the_same_file(tmp_path, name):
    path = tmp_path / name
    if name == "a link":
        try:
            path.symlink_to(tmp_path / "real.db")
        except OSError:     # Windows, without the right to make one
            name = "t.db"
            path = tmp_path / name
    with contextlib.closing(Database(path)) as db:
        db.sessions.insert_session(_session("s1"))
        assert _reads_at_once(db) == [1] * 6 and len(db._readers) > 1
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted({name, "real.db"} if name == "a link" else {name})


@pytest.mark.parametrize("then", ["nothing", "another one"])
@pytest.mark.parametrize("when", ["before", "between the look and the opening", "right after the opening"])
def test_no_read_connection_is_made_to_another_file(tmp_path, monkeypatch, then, when):
    """Reads use one that is open. No file appears, and the other store stays as it is."""
    path, away, other = tmp_path / "t.db", tmp_path / "away.db", tmp_path / "other.db"
    with contextlib.closing(Database(other)) as db:
        for number in range(50):
            db.sessions.insert_session(_session(f"other{number}"))
    whole, real, moved = other.read_bytes(), sqlite3.connect, []
    with contextlib.closing(Database(path)) as db:
        db.sessions.insert_session(_session("s1"))
        try:
            os.replace(path, away)
            os.replace(away, path)
        except PermissionError:     # on Windows nobody can move it while it is open
            if sys.platform != "win32":
                raise
            return

        def exchange():
            if not moved:
                moved.append(True)
                os.replace(path, away)
                if then == "another one":
                    os.replace(other, path)

        def connect(*args, **kwargs):
            if when == "between the look and the opening":
                exchange()
            conn = real(*args, **kwargs)
            exchange()
            return conn
        if when == "before":
            exchange()
        monkeypatch.setattr(sqlite3, "connect", connect)
        if when == "between the look and the opening" and then == "nothing":
            with db.reading():
                failed = []

                def read():
                    try:
                        db.sessions.get_session("s1")
                    except sqlite3.OperationalError as e:
                        failed.append(str(e))
                thread = threading.Thread(target=read, daemon=True)
                thread.start()
                thread.join(timeout=1)
            thread.join(timeout=scaled(10))
            assert failed == ["unable to open database file"]
        assert _reads_at_once(db) == [1] * 6 and len(db._readers) == 1 and moved
        db.sessions.insert_session(_session("s2"))
        assert _reads_at_once(db) == [2] * 6
    assert path.exists() == (then == "another one") and (then == "nothing" or path.read_bytes() == whole)


def _handles(path) -> int:
    """How many file handles this process has on `path`, where that can be told."""
    folder = "/proc/self/fd"
    names = os.listdir(folder) if os.path.isdir(folder) else []
    return sum(os.path.realpath(os.path.join(folder, name)) == os.path.realpath(path) for name in names)


@pytest.mark.parametrize("statement", ["PRAGMA query_only", "SELECT 1 FROM sqlite_master LIMIT"])
def test_a_read_connection_that_fails_after_its_opening_is_closed(tmp_path, monkeypatch, statement):
    path, real, made, failing = tmp_path / "t.db", sqlite3.connect, [], [False]

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args):
            if failing[0] and sql.startswith(statement):
                raise sqlite3.OperationalError("unable to open database file")
            return super().execute(sql, *args)

    def connect(*args, **kwargs):
        if not kwargs.get("uri"):       # the writer's
            return real(*args, **kwargs)
        made.append(real(*args, factory=Connection, **kwargs))
        return made[-1]

    def closed(conn) -> bool:
        try:
            conn.cursor()
        except sqlite3.ProgrammingError:
            return True
        return False
    monkeypatch.setattr(sqlite3, "connect", connect)
    with contextlib.closing(Database(path)) as db, ThreadPoolExecutor(1) as other:
        db.sessions.insert_session(_session("s1"))
        before = _handles(path)
        with db.reading():
            failing[0] = True
            for _ in range(5):
                with pytest.raises(sqlite3.OperationalError, match="unable to open"):
                    other.submit(db.sessions.get_session, "s1").result(timeout=scaled(10))
            assert len(made) == 6 and all(closed(conn) for conn in made[1:]) and len(db._readers) == 1
            assert _handles(path) <= before + 1     # SQLite keeps one for its next connection to the file
            failing[0] = False
            assert other.submit(db.sessions.get_session, "s1").result(timeout=scaled(10))["id"] == "s1"
            assert len(db._readers) == 2
    failing[0] = True
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        Database(path)
    assert closed(made[-1]) and _handles(path) == 0


def test_a_closed_database_makes_no_read_connection(db, monkeypatch):
    """Also for a read that began just before: it gets a connection that is closed."""
    said: list[Exception] = []

    def read():
        try:
            db.sessions.get_session("s1")
        except Exception as e:  # noqa: BLE001 - looked at below
            said.append(e)
    thread = threading.Thread(target=read, daemon=True)
    with db.reading():
        db.close()
        monkeypatch.setattr(db, "_closed", False)       # it had looked before the end
        monkeypatch.setattr(sqlite3, "connect", None)
        thread.start()
        thread.join(timeout=0.3)
    thread.join(timeout=scaled(10))
    assert [type(e) for e in said] == [sqlite3.ProgrammingError] and db._readers == []
    monkeypatch.undo()
