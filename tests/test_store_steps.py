"""dflippojr/agent-harness-server opens the same stores as this repository, so a number must mean the same step in both
(docs/migrations.md, "One list of steps for two repositories"). A store with other steps under these numbers is refused,
and refused means that every byte stays, also in the WAL that a killed daemon left. Every store here is made up."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import doctor, migrations
from harness.app_stores import APP_STORE_FILE, WEB_APP_ID, SessionStores
from harness.db import Database
from harness.migrations.baseline import BASELINE_VERSION
from harness.session_store import approval_link_digest

OURS = migrations.discover()
LATEST = OURS[-1][0]


def _up_to(steps: list[migrations.Step], version: int) -> list[migrations.Step]:
    return [step for step in steps if step[0] <= version]


def _adds(column: str) -> migrations.Up:
    def up(conn: sqlite3.Connection) -> None:
        conn.execute(f"ALTER TABLE sessions ADD COLUMN {column} TEXT")
    return up


def _their_first_0066(conn: sqlite3.Connection) -> None:
    """agent-harness-server's step 0066 before both repositories kept one list: `used_at` came with it."""
    conn.execute("ALTER TABLE approvals ADD COLUMN binding TEXT NOT NULL DEFAULT '{}'")
    conn.execute("ALTER TABLE approvals ADD COLUMN used_at REAL")


def _their_0069(conn: sqlite3.Connection) -> None:
    """agent-harness-server's step 0069 on a store that has the column already."""
    conn.execute("UPDATE approvals SET used_at = COALESCE(decided_at, created_at) "
                 "WHERE status = 'approved' AND used_at IS NULL")


OURS_NEXT = [*OURS, (LATEST + 1, _adds("only_here"))]
THEIRS_NEXT = [*OURS, (LATEST + 1, _adds("only_there"))]
THEIRS_FIRST = [(number, {66: _their_first_0066, 69: _their_0069}.get(number, up)) for number, up in _up_to(OURS, 69)]
# Which steps wrote the store, which ones open it, and what the refusal names.
REFUSED = [
    pytest.param(THEIRS_NEXT, OURS_NEXT, "lacks column sessions.only_here", id="another step under the last number"),
    pytest.param(THEIRS_NEXT, [*OURS_NEXT, (LATEST + 2, _adds("later"))], "lacks column sessions.only_here",
                 id="another step under an earlier number"),
    # 68: this code tried it before the check, took 0068 and failed in 0069.
    *(pytest.param(_up_to(THEIRS_FIRST, version), OURS, "already has column approvals.used_at", id=f"first 0066 at {version}")
      for version in (66, 67, 68)),
]


def _rows(path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(str(path))) as conn:
        return conn.execute(sql).fetchall()


def _version(path: Path) -> int:
    return _rows(path, "PRAGMA user_version")[0][0]


def _schema(path: Path) -> list[tuple]:
    return _rows(path, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")


def _digests(folder: Path) -> dict[str, str]:
    """The SHA-256 of every file under `folder`. The `-shm` files are left out: SQLite makes them anew from the WAL."""
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file() and not p.name.endswith("-shm")}


def _store(path: Path, steps: list[migrations.Step]) -> None:
    """A closed store that `steps` built, with a session and three approvals: used, waiting and denied."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(Database(path, migrations=steps)) as db:
        db.conn.execute("INSERT INTO sessions (id, project, target, model, title, status, workspace, created_at, updated_at,"
                        " context) VALUES ('s-1', 'p', 'tower', 'm', 'made up', 'done', '', 1.0, 1.0, '[]')")
        has = {row[1] for row in db.conn.execute("PRAGMA table_info(approvals)")}
        for aid, status in (("a-used", "approved"), ("a-open", "pending"), ("a-denied", "denied")):
            row = {"id": aid, "session_id": "s-1", "tool_call_id": f"c-{aid}", "tool": "write_file",
                   "args": json.dumps({"path": f"{aid}.txt"}), "reason": "asks", "status": status, "created_at": 10.0,
                   "decided_at": None if status == "pending" else 20.0, "token": approval_link_digest(f"link-{aid}"),
                   "run_id": "r1", "used_at": 30.0 if status == "approved" else None}
            row = {column: value for column, value in row.items() if column in has}
            db.conn.execute(f"INSERT INTO approvals ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                            tuple(row.values()))


def _killed(path: Path, made: Path, steps: list[migrations.Step], *, shm: bool) -> None:
    """Put a store at `path` as a killed daemon leaves it: its last write is in the WAL only. It is built at `made`."""
    _store(made, steps)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(made), isolation_level=None)) as conn:
        conn.execute("UPDATE sessions SET title = 'only in the WAL'")
        for suffix in ("", "-wal", "-shm") if shm else ("", "-wal"):
            shutil.copyfile(f"{made}{suffix}", f"{path}{suffix}")
    assert Path(f"{path}-wal").stat().st_size and b"only in the WAL" not in path.read_bytes()


# refused --------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("wrote, reads, names", REFUSED)
def test_a_store_with_other_steps_is_refused_and_left_as_it_was(tmp_path, wrote, reads, names):
    folder = tmp_path / "data"
    path = folder / "harness.sqlite3"
    _store(path, wrote)
    before = _digests(folder)
    with pytest.raises(migrations.SchemaMismatchError) as refused:
        Database(path, migrations=reads)
    assert _digests(folder) == before and set(before) == {path.name}, f"changed, then: {refused.value}"
    said = str(refused.value)
    assert names in said and f"v{wrote[-1][0]}" in said and "docs/migrations.md" in said


@pytest.mark.parametrize("shm", [True, False], ids=["with -shm", "without -shm"])
@pytest.mark.parametrize("wrote, reads, names", [
    *REFUSED, pytest.param(OURS_NEXT, OURS, f"knows up to v{LATEST}", id="a step ahead")])
def test_a_refused_store_keeps_the_wal_that_a_killed_daemon_left(tmp_path, wrote, reads, names, shm):
    folder = tmp_path / "data"
    path = folder / "harness.sqlite3"
    _killed(path, tmp_path / "made" / path.name, wrote, shm=shm)
    before = _digests(folder)
    with pytest.raises(RuntimeError) as refused:
        Database(path, migrations=reads)
    assert _digests(folder) == before and set(before) == {path.name, f"{path.name}-wal"}, f"changed, then: {refused.value}"
    assert names in str(refused.value)
    Database(path, migrations=wrote).close()  # the steps that wrote it still find its last write
    assert _rows(path, "SELECT title FROM sessions") == [("only in the WAL",)]


@pytest.mark.parametrize("app_id", [WEB_APP_ID, "k-app"])
def test_a_refused_app_store_keeps_its_wal_through_the_start(tmp_path, app_id):
    """The start reads the ids in every App's store before it opens one. It opens Stables' store at once."""
    data = tmp_path / "data"
    folder = data / "apps" / app_id
    _killed(folder / APP_STORE_FILE, tmp_path / "made" / APP_STORE_FILE, _up_to(THEIRS_FIRST, 67), shm=False)
    before = _digests(folder)
    with closing(Database(data / "harness.sqlite3")) as main:
        with pytest.raises(migrations.SchemaMismatchError, match="already has column approvals.used_at"):
            with closing(SessionStores(main, data / "apps")) as stores:
                stores.sessions.get_session("s-1")
    assert _digests(folder) == before


# opened ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("version", range(BASELINE_VERSION, LATEST + 1))
def test_a_store_of_every_released_version_still_opens(tmp_path, version):
    """Also one with a WAL to take in. It ends with the schema of a new store."""
    path, new = tmp_path / "data" / "harness.sqlite3", tmp_path / "new.sqlite3"
    _killed(path, tmp_path / "made" / path.name, _up_to(OURS, version), shm=False)
    assert _version(path) == version
    Database(path).close()
    Database(new).close()
    assert _version(path) == LATEST and _schema(path) == _schema(new)
    assert _rows(path, "SELECT title FROM sessions") == [("only in the WAL",)]
    assert _rows(path, "SELECT id, status FROM approvals ORDER BY id") == [
        ("a-denied", "denied"), ("a-open", "pending"), ("a-used", "approved")]


def test_a_store_with_the_first_0066_opens_once_agent_harness_server_brought_it_up_to_date(tmp_path):
    """Its own step 0069 takes the column in; from there on the store is the same as one made here."""
    path, ours = tmp_path / "theirs.sqlite3", tmp_path / "ours.sqlite3"
    _store(path, _up_to(THEIRS_FIRST, 67))
    Database(path, migrations=THEIRS_FIRST).close()
    _store(ours, _up_to(OURS, 69))
    assert _schema(path) == _schema(ours)
    marks = _rows(path, "SELECT id, used_at FROM approvals ORDER BY id")
    Database(path).close()
    assert _version(path) == LATEST
    assert _rows(path, "SELECT id, used_at FROM approvals ORDER BY id") == marks == [
        ("a-denied", None), ("a-open", None), ("a-used", 30.0)]


def _other_start_after_the_version_read(monkeypatch, path: Path) -> list[int]:
    """The next read of the version is followed at once by a whole other start on `path`. Returns the versions it left."""
    read, left = migrations.user_version, []

    def user_version(conn: sqlite3.Connection) -> int:
        current = read(conn)
        monkeypatch.setattr(migrations, "user_version", read)
        Database(path).close()
        left.append(_version(path))
        return current
    monkeypatch.setattr(migrations, "user_version", user_version)
    return left


@pytest.mark.parametrize("version", [67, 68])
def test_a_store_that_another_start_migrates_meanwhile_opens(tmp_path, monkeypatch, version):
    """Its version from before the other start does not fit its schema from after it."""
    path = tmp_path / "harness.sqlite3"
    _store(path, _up_to(OURS, version))
    left = _other_start_after_the_version_read(monkeypatch, path)
    Database(path).close()
    assert left == [LATEST] and _version(path) == LATEST


# the doctor -----------------------------------------------------------------------------------------------------------
def _doctor(path: Path, capsys) -> tuple[doctor.Report, str]:
    report = doctor.Report()
    doctor.check_schema_version(report, SimpleNamespace(db_path=path))
    return report, capsys.readouterr().out


@pytest.mark.parametrize("wrote, reads, names", REFUSED)
def test_the_doctor_reports_a_store_with_other_steps_and_changes_nothing(tmp_path, monkeypatch, capsys, wrote, reads, names):
    path = tmp_path / "data" / "harness.sqlite3"
    _killed(path, tmp_path / "made" / path.name, wrote, shm=False)
    before = _digests(path.parent)
    monkeypatch.setattr(migrations, "discover", lambda: reads)
    report, said = _doctor(path, capsys)
    assert report.failed == 1 and names in said
    assert _digests(path.parent) == before


def test_the_doctor_looks_at_every_store(tmp_path, capsys):
    main, app = tmp_path / "harness.sqlite3", tmp_path / "apps" / "k-app" / APP_STORE_FILE
    _store(main, OURS)
    _store(app, _up_to(OURS, 67))
    report, said = _doctor(main, capsys)
    assert (report.failed, report.warned) == (0, 0)
    assert f"v{LATEST} (current); 1 App store too" in said and "k-app: v67" in said
    _store(tmp_path / "apps" / WEB_APP_ID / APP_STORE_FILE, _up_to(THEIRS_FIRST, 67))
    report, said = _doctor(main, capsys)
    assert report.failed == 1 and f"store of {WEB_APP_ID}: database is at schema v67" in said
    assert "already has column approvals.used_at" in said


@pytest.mark.parametrize("version", [67, 68])
def test_the_doctor_accepts_a_store_that_a_start_migrates_meanwhile(tmp_path, monkeypatch, capsys, version):
    path = tmp_path / "harness.sqlite3"
    _store(path, _up_to(OURS, version))
    left = _other_start_after_the_version_read(monkeypatch, path)
    report, said = _doctor(path, capsys)
    assert left == [LATEST] and report.failed == 0, said
