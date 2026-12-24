"""Versioned SQLite schema migrations (issue #256)."""
from __future__ import annotations

import hashlib
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import doctor, migrations
from harness.db import APP_SETTINGS_SCHEMA, SCHEMA, Database
from harness.migrations.baseline import BASELINE_VERSION, LEGACY_COLUMNS

_REAL_DISCOVER = migrations.discover


@pytest.fixture(autouse=True)
def _no_shipped_steps(monkeypatch):
    """These tests exercise the runner against the frozen baseline; shipped steps (0046+) have their own tests."""
    monkeypatch.setattr(migrations, "discover",
                        lambda package=migrations.__name__: [] if package == migrations.__name__ else _REAL_DISCOVER(package))


def _legacy_db(path: Path, skip: set[tuple[str, str]] = frozenset()) -> None:
    """What the pre-#256 `Database` built: SCHEMA plus every add-column entry, user_version left at 0."""
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.executescript(APP_SETTINGS_SCHEMA)
    for table, column, definition in LEGACY_COLUMNS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing and (table, column) not in skip:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    conn.commit()
    conn.close()


def _snapshot(path: Path) -> tuple:
    conn = sqlite3.connect(str(path))
    try:
        master = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        tables = [name for kind, name, _, _ in master if kind == "table"]
        info = {t: conn.execute(f"PRAGMA table_info('{t}')").fetchall() for t in tables}
        indexes = {t: sorted(conn.execute(f"PRAGMA index_list('{t}')").fetchall()) for t in tables}
        return master, info, indexes
    finally:
        conn.close()


def _version(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def add_note_column(conn):
    conn.execute("ALTER TABLE sessions ADD COLUMN note TEXT NOT NULL DEFAULT ''")


def backfill_note(conn):
    conn.execute("UPDATE sessions SET note = 'title:' || title")


def index_note(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_note ON sessions(note)")


SYNTHETIC = [(46, add_note_column), (47, backfill_note), (48, index_note)]


def _seed_session(path: Path, sid: str = "s1") -> None:
    """A database at the baseline (v45) holding one session; no numbered step has run yet."""
    db = Database(path, migrations=[])
    db.sessions.insert_session({"id": sid, "title": "hello", "project": "p", "target": "t", "model": "m", "status": "idle",
                       "workspace": "w", "created_at": 1.0, "updated_at": 1.0, "context": []})
    db.close()


def test_baseline_is_frozen_at_45():
    assert BASELINE_VERSION == 45 and len(LEGACY_COLUMNS) == 45
    # the real steps are gap-free from the one after the baseline, however many have been added since
    versions = [n for n, _ in _REAL_DISCOVER()]
    assert versions and versions == list(range(BASELINE_VERSION + 1, BASELINE_VERSION + 1 + len(versions)))


def test_fresh_database_matches_pre_versioning_build(tmp_path):
    legacy, fresh = tmp_path / "legacy.db", tmp_path / "fresh.db"
    _legacy_db(legacy)
    Database(legacy, migrations=[]).close()
    Database(fresh, migrations=[]).close()
    assert _version(fresh) == BASELINE_VERSION
    assert _snapshot(fresh) == _snapshot(legacy)
    assert not (tmp_path / "pre-migration").exists()


def test_version_zero_database_is_stamped_and_repaired_without_backup(tmp_path):
    path = tmp_path / "old.db"
    _legacy_db(path, skip={("images", "provenance"), ("sessions", "effort")})
    conn = sqlite3.connect(str(path))
    conn.execute("INSERT INTO sessions (id, title, project, target, model, status, workspace, created_at,"
                 " updated_at, context) VALUES ('s1', 'kept', 'p', 't', 'm', 'idle', 'w', 1, 1, '[]')")
    conn.commit()
    conn.close()
    db = Database(path, migrations=[])
    assert db.sessions.get_session("s1")["title"] == "kept"
    cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(images)")}
    assert "provenance" in cols
    db.close()
    assert _version(path) == BASELINE_VERSION
    assert not (tmp_path / "pre-migration").exists()


def test_synthetic_migrations_apply_in_order_after_a_backup(tmp_path):
    path = tmp_path / "harness.db"
    _seed_session(path)
    db = Database(path, migrations=SYNTHETIC)
    assert db.sessions.get_session("s1")["note"] == "title:hello"
    assert "idx_sessions_note" in {r["name"] for r in db.conn.execute("PRAGMA index_list(sessions)")}
    db.close()
    assert _version(path) == 48
    backups = list((tmp_path / "pre-migration").glob("harness-v45-*.sqlite3"))
    assert len(backups) == 1
    # The snapshot was taken before the first step.
    assert _version(backups[0]) == 45
    with closing(sqlite3.connect(str(backups[0]))) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "note" not in cols
    # Reopening with nothing pending takes no further backup. Count backups only: opening one may leave
    # -wal/-shm sidecars until its connection is finalized, which coverage tracing delays.
    Database(path, migrations=SYNTHETIC).close()
    assert len(list((tmp_path / "pre-migration").glob("harness-v*.sqlite3"))) == 1


def test_fresh_database_runs_migrations_without_backup(tmp_path):
    path = tmp_path / "harness.db"
    Database(path, migrations=SYNTHETIC).close()
    assert _version(path) == 48
    assert not (tmp_path / "pre-migration").exists()


def test_version_zero_database_with_data_is_backed_up_before_numbered_steps(tmp_path):
    # An install from before #256 that upgrades straight to a release with 0046+ steps.
    path = tmp_path / "old.db"
    _legacy_db(path)
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute("INSERT INTO sessions (id, title, project, target, model, status, workspace, created_at,"
                     " updated_at, context) VALUES ('s1', 'kept', 'p', 't', 'm', 'idle', 'w', 1, 1, '[]')")
        conn.commit()
    db = Database(path, migrations=SYNTHETIC)
    assert db.sessions.get_session("s1")["note"] == "title:kept"
    db.close()
    backups = list((tmp_path / "pre-migration").glob("harness-v45-*.sqlite3"))
    assert len(backups) == 1
    with closing(sqlite3.connect(str(backups[0]))) as conn:
        assert conn.execute("SELECT title FROM sessions WHERE id = 's1'").fetchone()[0] == "kept"
        assert "note" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}


def test_failing_step_rolls_back_only_itself(tmp_path):
    path = tmp_path / "harness.db"
    _seed_session(path)

    def half_then_fail(conn):
        conn.execute("UPDATE sessions SET note = 'partial'")
        raise ValueError("boom")

    with pytest.raises(migrations.MigrationError) as err:
        Database(path, migrations=[(46, add_note_column), (47, half_then_fail), (48, index_note)])
    message = str(err.value)
    backups = list((tmp_path / "pre-migration").glob("*.sqlite3"))
    assert len(backups) == 1 and str(backups[0]) in message
    assert "0047" in message and "boom" in message
    assert _version(path) == 46
    conn = sqlite3.connect(str(path))
    assert conn.execute("SELECT note FROM sessions WHERE id = 's1'").fetchone()[0] == ""
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_sessions_note'").fetchone()
    conn.close()
    # The fixed code resumes from the failed step.
    Database(path, migrations=SYNTHETIC).close()
    assert _version(path) == 48


def test_too_new_database_is_refused_untouched_and_doctor_reports(tmp_path, capsys):
    path = tmp_path / "harness.db"
    Database(path).close()
    cfg = SimpleNamespace(db_path=path)

    r = doctor.Report()
    doctor.check_schema_version(r, cfg)
    latest = migrations.latest_version(migrations.discover())
    assert (r.failed, r.warned) == (0, 0) and f"v{latest}" in capsys.readouterr().out

    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    before = _digest(path)
    with pytest.raises(migrations.SchemaTooNewError) as err:
        Database(path)
    expected = migrations.too_new_message(99, latest)
    assert str(err.value) == expected
    assert _digest(path) == before

    r = doctor.Report()
    doctor.check_schema_version(r, cfg)
    assert r.failed == 1 and expected in capsys.readouterr().out
    assert _digest(path) == before

    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    r = doctor.Report()
    doctor.check_schema_version(r, cfg)
    assert (r.failed, r.warned) == (0, 1) and "will migrate" in capsys.readouterr().out


def test_doctor_reports_a_broken_migration_module_instead_of_crashing(tmp_path, monkeypatch, capsys):
    path = tmp_path / "harness.db"
    Database(path).close()

    def broken():
        raise NameError("name 'oops' is not defined")  # what a typo in a NNNN_*.py raises at import

    monkeypatch.setattr(migrations, "discover", broken)
    r = doctor.Report()
    doctor.check_schema_version(r, SimpleNamespace(db_path=path))
    out = capsys.readouterr().out
    assert r.failed == 1 and "could not load migrations: NameError" in out


def test_doctor_skips_missing_database(tmp_path, capsys):
    r = doctor.Report()
    doctor.check_schema_version(r, SimpleNamespace(db_path=tmp_path / "none.db"))
    assert (r.failed, r.warned) == (0, 0) and "skipped" in capsys.readouterr().out
    assert not (tmp_path / "none.db").exists()


@pytest.mark.parametrize("steps, fragment", [
    ([(46, add_note_column), (46, index_note)], "duplicate"),
    ([(46, add_note_column), (48, index_note)], "gap"),
    ([(47, add_note_column)], "gap"),
    ([(46, None)], "no callable up"),
])
def test_validate_rejects_bad_step_lists(steps, fragment):
    with pytest.raises(migrations.MigrationError, match=fragment):
        migrations.validate(steps)


def _package(root: Path, name: str, files: dict[str, str]) -> str:
    pkg = root / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for filename, body in files.items():
        (pkg / filename).write_text(body)
    return name


@pytest.mark.parametrize("files, fragment", [
    ({"0046_a.py": "def up(conn): pass\n", "0046_b.py": "def up(conn): pass\n"}, "duplicate"),
    ({"0046_a.py": "def up(conn): pass\n", "0048_c.py": "def up(conn): pass\n"}, "gap"),
    ({"0046_a.py": "x = 1\n"}, "no up"),
    ({"46_a.py": "def up(conn): pass\n"}, "NNNN_"),
])
def test_discover_rejects_bad_packages(tmp_path, monkeypatch, files, fragment):
    monkeypatch.syspath_prepend(str(tmp_path))
    name = _package(tmp_path, f"mig_bad_{abs(hash(tuple(files)))}", files)
    with pytest.raises(migrations.MigrationError, match=fragment):
        migrations.discover(name)
    sys.modules.pop(name, None)


def test_discover_loads_numbered_modules_in_order(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    name = _package(tmp_path, "mig_good", {
        "0047_second.py": "def up(conn):\n    conn.execute('CREATE TABLE b (x)')\n",
        "0046_first.py": "def up(conn):\n    conn.execute('CREATE TABLE a (x)')\n",
        "helpers.py": "",
    })
    steps = migrations.discover(name)
    assert [n for n, _ in steps] == [46, 47]
    path = tmp_path / "harness.db"
    Database(path, migrations=steps).close()
    assert _version(path) == 47


def test_baseline_plus_migrations_equals_fresh_build(tmp_path):
    migrated, fresh = tmp_path / "a" / "harness.db", tmp_path / "b" / "harness.db"
    _seed_session(migrated)
    Database(migrated, migrations=SYNTHETIC).close()
    Database(fresh, migrations=SYNTHETIC).close()
    assert _snapshot(migrated) == _snapshot(fresh)
    # And with the real migration set, a migrated pre-versioning DB equals a fresh one.
    legacy, fresh_real = tmp_path / "legacy.db", tmp_path / "fresh_real.db"
    _legacy_db(legacy)
    Database(legacy, migrations=_REAL_DISCOVER()).close()  # the autouse fixture hides shipped steps
    Database(fresh_real, migrations=_REAL_DISCOVER()).close()
    assert _snapshot(legacy) == _snapshot(fresh_real)
    assert _version(legacy) == _version(fresh_real) == migrations.latest_version(_REAL_DISCOVER())


def test_session_taint_migration_adds_column_to_existing_sessions(tmp_path):
    path = tmp_path / "harness.db"
    _seed_session(path)
    assert _version(path) == BASELINE_VERSION
    shipped = _REAL_DISCOVER()  # the autouse fixture hides shipped steps; this test needs them
    db = Database(path, migrations=shipped)
    assert db.sessions.get_session("s1")["taint"] == []
    assert db.conn.execute("SELECT taint FROM sessions WHERE id = 's1'").fetchone()[0] == "[]"
    db.close()
    assert _version(path) == migrations.latest_version(shipped)
    backups = list((tmp_path / "pre-migration").glob("harness-v45-*.sqlite3"))
    assert len(backups) == 1
    with closing(sqlite3.connect(str(backups[0]))) as conn:
        assert "taint" not in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}


@pytest.mark.parametrize("keys", [1, 3])
def test_key_listing_counts_each_keys_requests_through_the_key_index(tmp_path, keys):
    """#669: the key listing's request count (the endpoint module's query since #992) searches `endpoint_requests` by
    `key_id`, not scanning every row of the table, which is never pruned."""
    from harness_modules.endpoint.store import REQUEST_COUNTS
    db = Database(tmp_path / "harness.db", migrations=_REAL_DISCOVER())
    query = REQUEST_COUNTS.format(marks=",".join("?" * keys))
    plan = db.conn.execute("EXPLAIN QUERY PLAN " + query, [f"k-{i}" for i in range(keys)]).fetchall()
    db.close()
    details = [row[-1] for row in plan]
    assert any(d.startswith("SEARCH endpoint_requests USING") and "endpoint_requests_key (key_id=?)" in d
               for d in details), details
    assert not any(d.startswith("SCAN endpoint_requests") for d in details), details


_SESSION_INDEXES = {"sessions_list", "sessions_owner_status", "sessions_job"}


def _session_indexes(db: Database) -> set[str]:
    return {r["name"] for r in db.conn.execute("PRAGMA index_list(sessions)")} & _SESSION_INDEXES


@pytest.mark.parametrize("step,added", [(62, "sessions_owner_status"), (68, "sessions_job")])
def test_session_scan_indexes_reach_old_and_fresh_databases(tmp_path, step, added):
    """#668, #1169: a database from before an index's step gains it; a fresh one has every scan index."""
    shipped = _REAL_DISCOVER()
    old = tmp_path / "old" / "harness.db"
    old.parent.mkdir()
    _seed_session(old)
    before = Database(old, migrations=[s for s in shipped if s[0] < step])
    assert added not in _session_indexes(before)
    before.close()
    db = Database(old, migrations=shipped)
    assert _session_indexes(db) == _SESSION_INDEXES
    assert db.sessions.get_session("s1")["title"] == "hello"
    db.close()
    assert _version(old) == shipped[-1][0]
    fresh = Database(tmp_path / "fresh.db", migrations=shipped)
    assert _session_indexes(fresh) == _SESSION_INDEXES
    fresh.close()


def _plan(db: Database, sql: str, params: tuple) -> list[str]:
    return [row[-1] for row in db.conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _searches_an_index(details: list[str]) -> bool:
    return any(d.startswith("SEARCH sessions USING") and "INDEX" in d for d in details) and         not any(d.startswith("SCAN sessions") for d in details)


@pytest.mark.parametrize("owner_id", ["owner", None])
def test_session_list_searches_an_index(tmp_path, owner_id):
    """#668: the list's filter is answered by `sessions_list`, not a scan past each row's `context`."""
    from harness.session_store import _SESSION_LIST_COLUMNS, _session_filter
    db = Database(tmp_path / "harness.db", migrations=_REAL_DISCOVER())
    where, params = _session_filter(owner_id, "agent", None)
    details = _plan(db, _SESSION_LIST_COLUMNS + where + " ORDER BY created_at DESC, id DESC LIMIT ?", (*params, 51))
    db.close()
    assert _searches_an_index(details) and any("sessions_list" in d for d in details), details


@pytest.mark.parametrize("holding", [False, True])
def test_owner_session_count_searches_the_owner_status_index(tmp_path, holding):
    """#668: `count_sessions` (member account views, admission) reads `sessions_owner_status`, not each row."""
    db = Database(tmp_path / "harness.db", migrations=_REAL_DISCOVER())
    seen: list[str] = []
    db.conn.set_trace_callback(seen.append)  # the statement as run, its parameters bound
    # count_sessions' body on the traced writer; the public method runs on a pooled reader
    assert db.sessions._count_sessions("owner_id", "owner", ("running", "queued"), holding) == 0
    db.conn.set_trace_callback(None)
    [sql] = [s for s in seen if "COUNT(*)" in s]
    details = _plan(db, sql, ())
    db.close()
    assert _searches_an_index(details) and any("sessions_owner_status (owner_id=? AND status=?)" in d
                                               for d in details), details


def test_a_jobs_recent_runs_search_the_job_index_in_order(tmp_path):
    """#1169: `job_sessions` (once per job in `GET /jobs`) reads `sessions_job` newest first: no scan, no sort."""
    db = Database(tmp_path / "harness.db", migrations=_REAL_DISCOVER())
    seen: list[str] = []
    with db.reading() as conn:  # the method runs on the connection this thread holds
        conn.set_trace_callback(seen.append)  # the statement as run, its parameters bound
        assert db.sessions.job_sessions("j-1") == []
        conn.set_trace_callback(None)
    [sql] = [s for s in seen if "FROM sessions" in s]
    details = _plan(db, sql, ())
    db.close()
    assert details == ["SEARCH sessions USING INDEX sessions_job (job_id=?)"], details


def test_stables_registry_name_reaches_old_databases(tmp_path):
    """#334 stage (d): the reserved `app-web` row registered as "Agent Harness Web" is renamed; other rows are not."""
    shipped = _REAL_DISCOVER()
    old = tmp_path / "old" / "harness.db"
    old.parent.mkdir()
    db = Database(old, migrations=[step for step in shipped if step[0] < 63])
    insert = ("INSERT INTO api_keys (id, name, prefix, hash, created_at, scopes, kind, origins) "
              "VALUES (?, ?, '', ?, 0, '', ?, '[]')")
    db.conn.execute(insert, ("app-web", "Agent Harness Web", "h1", "web"))
    db.conn.execute(insert, ("k1", "Agent Harness Web", "h2", "owner"))
    db.conn.commit()
    db.close()
    db = Database(old, migrations=shipped)
    names = dict(db.conn.execute("SELECT id, name FROM api_keys").fetchall())
    db.close()
    assert names == {"app-web": "Stables", "k1": "Agent Harness Web"}
    fresh = Database(tmp_path / "fresh.db", migrations=shipped)
    fresh.credentials.ensure_web_app("app-web")
    assert fresh.conn.execute("SELECT name FROM api_keys WHERE id = 'app-web'").fetchone()[0] == "Stables"
    fresh.close()


def test_approval_links_in_old_databases_are_kept_as_digests_and_still_resolve(tmp_path):
    from harness.digests import sha256_hex
    shipped = _REAL_DISCOVER()
    old = tmp_path / "old" / "harness.db"
    old.parent.mkdir()
    db = Database(old, migrations=[step for step in shipped if step[0] < 67])
    db.sessions.insert_session({"id": "s1", "project": "scratch", "target": "tower", "model": "fake", "title": "s1",
                                "status": "done", "workspace": "", "created_at": 0.0, "updated_at": 0.0,
                                "context": []})
    insert = ("INSERT INTO approvals (id, session_id, tool_call_id, tool, args, reason, status, created_at, token) "
              "VALUES (?, 's1', 'c', 'write_file', '{}', '', 'pending', 0, ?)")
    legacy = "Lk3v9QxYp2Rz8TwN5mB7cD1fG4hJ6kLs"  # synthetic, the length token_urlsafe(24) gives
    db.conn.execute(insert, ("ap1", legacy))
    db.conn.execute(insert, ("ap2", ""))
    db.conn.commit()
    db.close()
    db = Database(old, migrations=shipped)
    tokens = dict(db.conn.execute("SELECT id, token FROM approvals").fetchall())
    assert tokens == {"ap1": sha256_hex(legacy), "ap2": ""}
    assert db.sessions.approval_by_token(legacy)["id"] == "ap1"
    assert db.sessions.approval_by_token(sha256_hex(legacy)) is None and db.sessions.approval_by_token("") is None
    db.close()


@pytest.mark.parametrize("version", [45, 66])
def test_approval_link_upgrade_finishes_snapshot_and_live_storage(tmp_path, version):
    from harness.digests import sha256_hex

    shipped = _REAL_DISCOVER()
    path = tmp_path / "harness.sqlite3"
    legacy = "SyntheticApprovalLink0123456789ab"
    hex_legacy = "a" * 64
    with closing(Database(path, migrations=[step for step in shipped if step[0] <= version])) as db:
        db.sessions.insert_session({"id": "s1", "project": "scratch", "target": "tower", "model": "fake",
                                    "title": "s1", "status": "waiting_approval", "workspace": "",
                                    "created_at": 0.0, "updated_at": 0.0, "context": []})
        for aid, token in [("ap1", legacy), ("ap2", hex_legacy), ("ap3", "")]:
            db.conn.execute("INSERT INTO approvals (id, session_id, tool_call_id, tool, args, reason, status, "
                            "created_at, token) VALUES (?, 's1', 'c', 'write_file', '{}', '', 'pending', 0, ?)",
                            (aid, token))
        # Leave an older copy on a freed page as well as in the current approval rows.
        db.conn.execute("PRAGMA secure_delete = OFF")
        db.conn.execute("CREATE TABLE retired_content (value TEXT)")
        db.conn.execute("INSERT INTO retired_content VALUES (?)", (legacy + "x" * 10000,))
        db.conn.execute("DROP TABLE retired_content")
    assert legacy.encode() in path.read_bytes()

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(legacy)["id"] == "ap1"
        assert db.sessions.approval_by_token(hex_legacy)["id"] == "ap2"
        assert db.sessions.approval_by_token(legacy + "x") is None
        assert db.sessions.approval_by_token(sha256_hex(legacy)) is None
        assert dict(db.conn.execute("SELECT id, token FROM approvals")) == {
            "ap1": sha256_hex(legacy), "ap2": sha256_hex(hex_legacy), "ap3": ""}
        snapshots = list((tmp_path / "pre-migration").glob("*.sqlite3"))
        assert len(snapshots) == 1
        assert _version(snapshots[0]) == version
        with closing(sqlite3.connect(str(snapshots[0]))) as snapshot:
            assert dict(snapshot.execute("SELECT id, token FROM approvals")) == {
                "ap1": "", "ap2": "", "ap3": ""}
            assert snapshot.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # Inspect every primary file and sidecar while the upgraded database is still open.
        for stored_file in tmp_path.rglob("*"):
            if stored_file.is_file():
                data = stored_file.read_bytes()
                assert legacy.encode() not in data, stored_file
                assert hex_legacy.encode() not in data, stored_file

    restored_path = tmp_path / "restored" / "harness.sqlite3"
    restored_path.parent.mkdir()
    restored_path.write_bytes(snapshots[0].read_bytes())
    with closing(Database(restored_path, migrations=shipped)) as restored:
        assert restored.sessions.approval_by_token(legacy) is None
        assert restored.sessions.get_approval("ap1")["status"] == "pending"
        new_link = restored.sessions.issue_approval_link("ap1")
        assert new_link and restored.sessions.approval_by_token(new_link)["id"] == "ap1"


def _store_with_link(path: Path, steps, link: str, *, delete: bool = False) -> None:
    with closing(Database(path, migrations=steps)) as db:
        db.conn.execute("PRAGMA secure_delete = OFF")
        db.conn.execute("INSERT INTO approvals (id, session_id, tool_call_id, tool, args, reason, status, "
                        "created_at, token) VALUES ('ap1', 's1', 'c', 'write_file', '{}', '', 'pending', 0, ?)",
                        (link,))
        if delete:
            db.conn.execute("DELETE FROM approvals")


def test_approval_link_upgrade_blanks_links_in_earlier_snapshots_and_copies(tmp_path):
    """Snapshots an earlier upgrade or store move left beside the store lose their link text too; each stays a
    restorable copy at its own version, whose approval is still pending and can get a new link."""
    shipped = _REAL_DISCOVER()
    path = tmp_path / "harness.sqlite3"
    link = "SyntheticApprovalLinkInOldCopies1"
    _store_with_link(path, [step for step in shipped if step[0] <= 65], link)
    with closing(Database(path, migrations=[step for step in shipped if step[0] <= 66])):
        pass
    folder = tmp_path / "pre-migration"
    older = list(folder.glob("harness-v65-*.sqlite3"))
    assert len(older) == 1 and link.encode() in older[0].read_bytes()
    for name in ("harness-web-store-20250101T000000.sqlite3", "harness-app-stores-20250101T000000.sqlite3"):
        (folder / name).write_bytes(older[0].read_bytes())
    (folder / "notes.txt").write_text(link)  # not a snapshot: left alone
    junk = folder / "garbage.sqlite3"
    junk.write_bytes(b"not a database " + link.encode())  # skipped with a warning; it does not block startup

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link)["id"] == "ap1"
        copies = sorted(p for p in folder.glob("*.sqlite3") if p != junk)
        assert len(copies) == 4  # three earlier copies and the one this upgrade wrote
        for copy in copies:
            assert link.encode() not in copy.read_bytes(), copy
            with closing(sqlite3.connect(str(copy))) as snapshot:
                assert snapshot.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert dict(snapshot.execute("SELECT id, token FROM approvals")) == {"ap1": ""}
        assert sorted(_version(copy) for copy in copies) == [65, 65, 65, 66]
        assert sorted(p.name for p in folder.iterdir()) == sorted([c.name for c in copies] + ["notes.txt", junk.name])
        assert junk.read_bytes() == b"not a database " + link.encode()

    restored = tmp_path / "restored" / "harness.sqlite3"
    restored.parent.mkdir()
    restored.write_bytes(older[0].read_bytes())
    with closing(Database(restored, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link) is None
        assert db.sessions.get_approval("ap1")["status"] == "pending"
        new_link = db.sessions.issue_approval_link("ap1")
        assert new_link and db.sessions.approval_by_token(new_link)["id"] == "ap1"


def test_approval_link_upgrade_compacts_a_store_whose_linked_rows_were_deleted(tmp_path):
    """A store holding no link any more is still compacted, so no link text stays in its freed pages."""
    shipped = _REAL_DISCOVER()
    path = tmp_path / "harness.sqlite3"
    link = "SyntheticApprovalLinkOnFreedPage1"
    _store_with_link(path, [step for step in shipped if step[0] < 67], link, delete=True)
    assert link.encode() in path.read_bytes()
    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link) is None
        for stored_file in tmp_path.rglob("*"):
            if stored_file.is_file():
                assert link.encode() not in stored_file.read_bytes(), stored_file


def _through_link_digests() -> list:
    """The shipped steps up to 0067. A start that 0067's cleanup cut short is at version 67 already, so a later step
    would add a snapshot of its own (which holds digests, as the live store does) to the ones these tests check."""
    return [step for step in _REAL_DISCOVER() if step[0] <= 67]


def _cleanup_marker(path: Path):
    with closing(sqlite3.connect(str(path))) as conn:
        return conn.execute("SELECT value FROM meta WHERE key = 'approval_link_storage_cleanup'").fetchone()


def test_approval_link_upgrade_retries_a_snapshot_another_reader_holds_open(tmp_path):
    """While another connection reads an earlier snapshot, its compacted copy cannot replace the main file, so
    startup stops and keeps the cleanup pending; the next start, after the reader closes, finishes it."""
    shipped = _through_link_digests()
    path = tmp_path / "harness.sqlite3"
    link = "SyntheticApprovalLinkInHeldCopy01"
    _store_with_link(path, [step for step in shipped if step[0] <= 65], link)
    with closing(Database(path, migrations=[step for step in shipped if step[0] <= 66])):
        pass
    folder = tmp_path / "pre-migration"
    (older,) = folder.glob("harness-v65-*.sqlite3")
    assert link.encode() in older.read_bytes()

    # A read-only reader cannot checkpoint when it closes, so only the next start can finish the snapshot.
    reader = sqlite3.connect(f"{older.as_uri()}?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM approvals").fetchall()
        with pytest.raises(migrations.MigrationError, match="waiting for other database readers"):
            Database(path, migrations=shipped)
        assert _cleanup_marker(path) == ("1",)
    finally:
        reader.close()
    assert link.encode() in older.read_bytes()

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link)["id"] == "ap1"
        assert not db.conn.execute("SELECT 1 FROM meta WHERE key = 'approval_link_storage_cleanup'").fetchone()
        for copy in folder.glob("*.sqlite3"):
            assert link.encode() not in copy.read_bytes(), copy
            wal = copy.with_name(copy.name + "-wal")
            assert not wal.exists() or wal.stat().st_size == 0, wal
            with closing(sqlite3.connect(str(copy))) as snapshot:
                assert dict(snapshot.execute("SELECT id, token FROM approvals")) == {"ap1": ""}
    assert _cleanup_marker(path) is None


def _wal_size(path: Path) -> int:
    wal = path.with_name(path.name + "-wal")
    return wal.stat().st_size if wal.exists() else 0


def _hold_open(path: Path) -> sqlite3.Connection:
    """A read-only reader inside a read transaction: it cannot checkpoint the snapshot when it closes."""
    reader = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM approvals").fetchall()
    return reader


def _assert_snapshots_clean(folder: Path, link: str) -> None:
    for copy in folder.glob("*.sqlite3"):
        assert link.encode() not in copy.read_bytes(), copy
        assert _wal_size(copy) == 0, copy
        with closing(sqlite3.connect(str(copy))) as snapshot:
            assert dict(snapshot.execute("SELECT id, token FROM approvals")) == {"ap1": ""}


def test_approval_link_upgrade_writes_nothing_more_to_a_held_snapshot_on_later_starts(tmp_path):
    """Each start that finds a snapshot still held open stops before writing to it, so repeated restarts do not
    add to its WAL; once the reader closes, the next start finishes the cleanup."""
    shipped = _through_link_digests()
    path = tmp_path / "harness.sqlite3"
    link = "SyntheticApprovalLinkHeldTwice001"
    _store_with_link(path, [step for step in shipped if step[0] <= 65], link)
    with closing(Database(path, migrations=[step for step in shipped if step[0] <= 66])):
        pass
    folder = tmp_path / "pre-migration"
    (older,) = folder.glob("harness-v65-*.sqlite3")

    reader = _hold_open(older)
    try:
        sizes = []
        for _ in range(2):
            with pytest.raises(migrations.MigrationError, match="waiting for other database readers"):
                Database(path, migrations=shipped)
            assert _cleanup_marker(path) == ("1",)
            sizes.append(_wal_size(older))
        assert sizes[1] == sizes[0], sizes
    finally:
        reader.close()

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link)["id"] == "ap1"
    assert _cleanup_marker(path) is None
    _assert_snapshots_clean(folder, link)


def test_approval_link_upgrade_keeps_cleanup_pending_until_every_snapshot_is_clean(tmp_path):
    """With one snapshot held open and another still holding link text, startup stops and the cleanup stays
    pending; after the reader closes, the next start cleans both."""
    shipped = _through_link_digests()
    path = tmp_path / "harness.sqlite3"
    link = "SyntheticApprovalLinkTwoCopies001"
    _store_with_link(path, [step for step in shipped if step[0] <= 65], link)
    with closing(Database(path, migrations=[step for step in shipped if step[0] <= 66])):
        pass
    folder = tmp_path / "pre-migration"
    (older,) = folder.glob("harness-v65-*.sqlite3")
    held = folder / "harness-app-stores-20250101T000000.sqlite3"  # sorts before the other snapshot
    held.write_bytes(older.read_bytes())
    assert link.encode() in held.read_bytes() and link.encode() in older.read_bytes()

    reader = _hold_open(held)
    try:
        with pytest.raises(migrations.MigrationError, match="waiting for other database readers"):
            Database(path, migrations=shipped)
        assert _cleanup_marker(path) == ("1",)
    finally:
        reader.close()
    assert link.encode() in older.read_bytes()

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link)["id"] == "ap1"
    assert _cleanup_marker(path) is None
    assert len(list(folder.glob("*.sqlite3"))) == 3
    _assert_snapshots_clean(folder, link)


def test_a_link_cleanup_cut_short_is_finished_before_the_later_steps_run(tmp_path):
    """The next start finishes 0067's cleanup, then applies the steps after it. Their snapshot, at version 67, holds the
    link's digest as the live store does; no file keeps the link itself."""
    from harness.digests import sha256_hex
    shipped = _REAL_DISCOVER()
    path = tmp_path / "harness.sqlite3"
    link = "SyntheticApprovalLinkBeforeLater1"
    _store_with_link(path, [step for step in shipped if step[0] <= 65], link)
    with closing(Database(path, migrations=[step for step in shipped if step[0] <= 66])):
        pass
    folder = tmp_path / "pre-migration"
    (older,) = folder.glob("harness-v65-*.sqlite3")
    reader = _hold_open(older)
    try:
        with pytest.raises(migrations.MigrationError, match="waiting for other database readers"):
            Database(path, migrations=shipped)
    finally:
        reader.close()
    assert _version(path) == 67 and _cleanup_marker(path) == ("1",)

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link)["id"] == "ap1"
    assert _version(path) == shipped[-1][0] and _cleanup_marker(path) is None
    tokens = {}
    for copy in folder.glob("*.sqlite3"):
        with closing(sqlite3.connect(str(copy))) as snapshot:
            tokens[_version(copy)] = dict(snapshot.execute("SELECT id, token FROM approvals"))
    assert tokens == {65: {"ap1": ""}, 66: {"ap1": ""}, 67: {"ap1": sha256_hex(link)}}
    for stored_file in tmp_path.rglob("*"):
        if stored_file.is_file():
            assert link.encode() not in stored_file.read_bytes(), stored_file


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_approval_link_upgrade_leaves_linked_files_outside_its_folder_alone(tmp_path, kind, caplog):
    """A symbolic link in the snapshot folder is skipped with a warning: the file it points to is not changed."""
    shipped = _REAL_DISCOVER()
    path = tmp_path / "store" / "harness.sqlite3"
    path.parent.mkdir()
    link = "SyntheticApprovalLinkOutsideCopy1"
    _store_with_link(path, [step for step in shipped if step[0] < 67], link)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    target = outside / "kept.sqlite3"
    _store_with_link(target, [step for step in shipped if step[0] < 67], link)
    before = target.read_bytes()
    assert link.encode() in before
    folder = path.parent / "pre-migration"
    folder.mkdir()
    entry = folder / "linked.sqlite3"
    try:
        entry.symlink_to(target if kind == "file" else outside, target_is_directory=kind == "directory")
    except OSError as e:  # pragma: no cover - hosts without symbolic link support
        pytest.skip(f"symbolic links unavailable: {e}")

    with caplog.at_level("WARNING", logger="harness.migrations"), closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(link)["id"] == "ap1"
        assert not db.conn.execute("SELECT 1 FROM meta WHERE key = 'approval_link_storage_cleanup'").fetchone()
    assert entry.is_symlink()
    assert target.read_bytes() == before
    assert sorted(p.name for p in outside.iterdir()) == ["kept.sqlite3"]
    assert any("linked.sqlite3" in r.getMessage() and "symbolic link" in r.getMessage() for r in caplog.records)
    for copy in folder.glob("harness-v*.sqlite3"):
        assert link.encode() not in copy.read_bytes(), copy


@pytest.mark.parametrize("blocked", [False, True])
def test_approval_link_upgrade_resumes_storage_cleanup(tmp_path, blocked):
    shipped = _through_link_digests()
    path = tmp_path / "harness.sqlite3"
    legacy = "SyntheticApprovalLinkForRestart01"
    with closing(Database(path, migrations=[step for step in shipped if step[0] < 67])) as db:
        db.conn.execute("INSERT INTO approvals (id, session_id, tool_call_id, tool, args, reason, status, "
                        "created_at, token) VALUES ('ap1', 's1', 'c', 'write_file', '{}', '', 'pending', 0, ?)",
                        (legacy,))
    rewrite = next(up for number, up in shipped if number == 67)
    assert isinstance(rewrite, migrations.StorageRewrite)

    def interrupted(conn):
        raise RuntimeError("interrupted storage cleanup")

    reader = sqlite3.connect(str(path))
    try:
        if blocked:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM approvals").fetchall()
            failing_steps = shipped
            message = "waiting for other database readers"
        else:
            failing_steps = [(number, replace(rewrite, finish=interrupted) if number == 67 else up)
                             for number, up in shipped]
            message = "interrupted storage cleanup"
        with pytest.raises(migrations.MigrationError, match=message):
            Database(path, migrations=failing_steps)
        assert _version(path) == 67
        assert reader.execute("SELECT value FROM meta WHERE key = 'approval_link_storage_cleanup'").fetchone() == (
            None if blocked else ("1",))
    finally:
        reader.close()

    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(legacy)["id"] == "ap1"
        assert not db.conn.execute("SELECT 1 FROM meta WHERE key = 'approval_link_storage_cleanup'").fetchone()
        for stored_file in tmp_path.rglob("*"):
            if stored_file.is_file():
                assert legacy.encode() not in stored_file.read_bytes(), stored_file

    # Subsequent opens need no further backup or compaction.
    with closing(Database(path, migrations=shipped)) as db:
        assert db.sessions.approval_by_token(legacy)["id"] == "ap1"
    assert len(list((tmp_path / "pre-migration").glob("*.sqlite3"))) == 1
