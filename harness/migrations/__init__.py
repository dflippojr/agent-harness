"""Ordered, versioned SQLite schema migrations (issue #256).

`PRAGMA user_version` records the last applied step. Version 0 is any pre-versioning database: `Database`
bootstraps it with `SCHEMA` and the frozen `baseline.LEGACY_COLUMNS`, then stamps `BASELINE_VERSION`.
Every later change is a module `NNNN_<name>.py` in this package (4 digits, gap-free from 0046) exposing
`up(conn)`. `up` uses `conn.execute` only, never `executescript` (it commits) and never its own
transaction: each step runs inside `BEGIN IMMEDIATE` ... `COMMIT` together with its `user_version` bump.
See docs/migrations.md.
"""
from __future__ import annotations

import functools
import importlib
import pkgutil
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

from ..sqlite_backup import backup_sqlite
from .baseline import BASELINE_VERSION

Up = Callable[[sqlite3.Connection], None]
Step = tuple[int, Up]


@dataclass(frozen=True)
class StorageRewrite:
    """A step with an in-memory snapshot transform and resumable post-commit storage cleanup."""

    migrate: Up
    sanitize_backup: Up
    finish: Up

    def __call__(self, conn: sqlite3.Connection) -> None:
        self.migrate(conn)


# The last step from before dflippojr/agent-harness-server split from this repository. The steps after it are one list
# that both keep (docs/migrations.md), which `check_same_steps` holds a store to.
LAST_STEP_BEFORE_SPLIT = 64
_MODULE_NAME = re.compile(r"^(\d+)_\w+$")
_VALID_NAME = re.compile(r"^\d{4}_[a-z0-9_]+$")


class MigrationError(RuntimeError):
    """A migration or storage cleanup failed; committed steps stay applied."""


class SchemaTooNewError(RuntimeError):
    """The database was migrated by a newer harness than this code."""


class SchemaMismatchError(RuntimeError):
    """The database does not hold what this code's steps up to its version make: other steps had the same numbers."""


def validate(steps: Iterable[Step]) -> list[Step]:
    """Sort `steps` by number and fail fast on duplicates, gaps, or a missing/non-callable `up`."""
    ordered = sorted(steps, key=lambda s: s[0])
    expected = BASELINE_VERSION + 1
    for number, up in ordered:
        if not isinstance(number, int) or isinstance(number, bool):
            raise MigrationError(f"migration number {number!r} is not an integer")
        if number < expected:
            raise MigrationError(f"duplicate or out-of-range migration number {number:04d}"
                                 f" (next expected {expected:04d})")
        if number > expected:
            raise MigrationError(f"migration numbers have a gap: {expected:04d} is missing before {number:04d}")
        if not callable(up):
            raise MigrationError(f"migration {number:04d} has no callable up(conn)")
        expected += 1
    return ordered


def discover(package: str = __name__) -> list[Step]:
    """Import every `NNNN_<name>` module of `package`, validated and sorted by number."""
    pkg = importlib.import_module(package)
    steps: list[Step] = []
    for info in pkgutil.iter_modules(pkg.__path__):
        match = _MODULE_NAME.match(info.name)
        if not match:
            continue
        if not _VALID_NAME.match(info.name):
            raise MigrationError(f"migration module {info.name!r} must be named NNNN_<lowercase_name>")
        module = importlib.import_module(f"{package}.{info.name}")
        up = getattr(module, "up", None)
        if not callable(up):
            raise MigrationError(f"migration module {info.name!r} has no up(conn) function")
        steps.append((int(match.group(1)), up))
    return validate(steps)


def latest_version(steps: Sequence[Step]) -> int:
    return steps[-1][0] if steps else BASELINE_VERSION


def too_new_message(current: int, latest: int) -> str:
    return (f"database is at schema v{current}, this code knows up to v{latest}: "
            "upgrade the harness or restore a backup")


def user_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def check_not_too_new(current: int, steps: Sequence[Step]) -> None:
    latest = latest_version(steps)
    if current > latest:
        raise SchemaTooNewError(too_new_message(current, latest))


def keep_wal(conn: sqlite3.Connection, path: Path) -> None:
    """Closing the last connection to a store folds the WAL that a killed daemon left into the main file. After this,
    closing `conn` leaves both as they are. Nothing changes for a store without one, which closes with no file beside it.
    (A read-only connection would leave two there, and can't open a store with an interrupted write to roll back.)"""
    wal = Path(f"{path}-wal")
    if wal.is_file() and wal.stat().st_size:
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)


def _parts(conn: sqlite3.Connection) -> frozenset[str]:
    """The names of a store's tables, columns, indexes and triggers. No column of a virtual table: listing those loads
    the search index, which can be damaged and is built again after the open."""
    parts = {f"{kind} {name}" for kind, name in conn.execute(
        "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    return frozenset(parts | {f"column {table}.{column}" for table, column in conn.execute(
        "SELECT t.name, c.name FROM sqlite_master t, pragma_table_info(t.name) c "
        "WHERE t.type = 'table' AND t.sql NOT LIKE 'CREATE VIRTUAL%'")})


@functools.lru_cache(maxsize=8)
def _parts_since_split(steps: tuple[Step, ...], current: int) -> tuple[frozenset[str], frozenset[str]]:
    """What the steps after the split add to a store: those up to `current`, and those after it. From a run of all of
    them on an empty store in memory."""
    from ..db import bootstrap  # it imports this package

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        bootstrap(conn)
        at_split = at_current = frozenset[str]()
        for number, up in steps:
            up(conn)
            if number == LAST_STEP_BEFORE_SPLIT:
                at_split = _parts(conn)
            if number == current:
                at_current = _parts(conn)
        return at_current - at_split, _parts(conn) - at_current


def check_same_steps(current: int, found: frozenset[str], steps: Sequence[Step]) -> None:
    """Raise unless a store at version `current` with the parts `found` holds what the steps after the split up to there
    add, and nothing yet of what the steps after `current` add (they would fail on it halfway). The version alone does
    not tell when this repository and agent-harness-server gave one number to two steps. It compares the names of tables,
    columns, indexes and triggers, not what they are made of. `current` is not above the last of `steps`."""
    if current <= LAST_STEP_BEFORE_SPLIT:
        return
    added, still_to_add = _parts_since_split(tuple(steps), current)
    wrong = [f"{what} {', '.join(sorted(parts))}{where}" for what, parts, where in (
        ("lacks", added - found, ""),
        ("already has", still_to_add & found, ", which only a later step adds")) if parts]
    if wrong:
        raise SchemaMismatchError(
            f"database is at schema v{current} but {' and '.join(wrong)}: its steps are not this code's, although the "
            "numbers are the same. It was left as it was; open it with the harness that wrote it "
            '(docs/migrations.md, "One list of steps for two repositories")')


def check_store(conn: sqlite3.Connection, steps: Sequence[Step]) -> int:
    """The store's version. Raises if a newer harness or other steps wrote it. Reads only.

    One read transaction holds the version and the parts together: another start may migrate the store meanwhile, and its
    parts from after a step would not fit its version from before. It ends before the comparison, so that no other start
    waits for it."""
    conn.execute("BEGIN")
    try:
        current = user_version(conn)
        check_not_too_new(current, steps)
        found = _parts(conn) if current > LAST_STEP_BEFORE_SPLIT else frozenset[str]()
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    check_same_steps(current, found, steps)
    return current


def backup_path(db_path: Path, version: int) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    return db_path.parent / "pre-migration" / f"harness-v{version}-{stamp}.sqlite3"


def apply_pending(conn: sqlite3.Connection, db_path: Path, steps: Sequence[Step], *,
                  backup: bool = True) -> Path | None:
    """Apply every step above the current `user_version`, one transaction each.

    `conn` must be in autocommit mode (`isolation_level=None`). With `backup`, a database at or past the
    baseline gets a snapshot under `<db dir>/pre-migration/` before the first step; the caller passes
    `backup=False` only for a fresh, empty database it just bootstrapped (a pre-versioning file that already
    held tables is still backed up). Returns the backup path, if any.
    """
    current = user_version(conn)
    check_not_too_new(current, steps)
    # A committed step may still need its storage cleanup after an interrupted start.
    for number, up in steps:
        if number <= current and isinstance(up, StorageRewrite):
            try:
                up.finish(conn)
            except Exception as e:
                raise MigrationError(f"schema migration {number:04d} storage cleanup failed: {e}") from e
    pending = [(number, up) for number, up in steps if number > current]
    if not pending:
        return None
    snapshot = None
    if backup and current >= BASELINE_VERSION:
        snapshot = backup_path(db_path, current)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        rewrites = [up for _, up in pending if isinstance(up, StorageRewrite)]
        if rewrites:
            def transform(staging: sqlite3.Connection) -> None:
                for rewrite in rewrites:
                    rewrite.sanitize_backup(staging)
            backup_sqlite(db_path, snapshot, transform=transform)
        else:
            backup_sqlite(db_path, snapshot)
    for number, up in pending:
        conn.execute("BEGIN IMMEDIATE")
        try:
            up(conn)
            conn.execute(f"PRAGMA user_version = {int(number)}")
            conn.execute("COMMIT")
            if isinstance(up, StorageRewrite):
                up.finish(conn)
        except BaseException as e:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if not isinstance(e, Exception):
                raise
            where = snapshot or "none (database was bootstrapped in this start)"
            raise MigrationError(f"schema migration {number:04d} failed ({type(e).__name__}: {e});"
                                 f" database left at v{user_version(conn)}; pre-migration backup: {where}") from e
    return snapshot
