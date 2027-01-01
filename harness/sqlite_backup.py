"""Opening a store that is there, and consistent copies of one: shared by nightly backups and pre-migration snapshots."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path, PurePath
from typing import Callable
from urllib.parse import quote


class NoCopy(RuntimeError):
    """There is no copy of a store, because of the store: it isn't in its place, can't be read or is damaged. An error of
    writing the copy is another one."""


def store_uri(path: PurePath, how: str) -> str:
    """The address by which SQLite opens the store at the absolute `path`, with `how` as its query. It takes no server name
    there, so a Windows share stays in the path (`Path.as_uri()` would put it first)."""
    name = path.as_posix()      # on Windows it begins with a drive or a share
    return f"file://{'' if name.startswith('/') else '/'}{quote(os.fsencode(name))}?{how}"


def open_existing(path: Path, **kwargs) -> sqlite3.Connection:
    """A read-write connection to the store at `path`, which never makes a file there: sqlite3.OperationalError without one."""
    return sqlite3.connect(store_uri(path.absolute(), "mode=rw"), uri=True, **kwargs)


def keep_wal(conn: sqlite3.Connection, path: Path) -> None:
    """Closing the last connection to a store folds the WAL that a killed daemon left into the main file. After this,
    closing `conn` leaves both as they are. Nothing changes for a store without one, which closes with no file beside it.
    (A read-only connection would leave two there, and can't open a store with an interrupted write to roll back.)"""
    wal = Path(f"{path}-wal")
    if wal.is_file() and wal.stat().st_size:
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)


def write_copy(dest: Path, fill: Callable[[sqlite3.Connection], None]) -> None:
    """Make the file `dest`, let `fill` write a store into it, and verify its integrity."""
    with closing(sqlite3.connect(str(dest))) as target:
        fill(target)
        try:
            check = target.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.OperationalError:    # the disk, for example
            raise
        except sqlite3.DatabaseError as e:
            check = str(e)
    if check != "ok":
        raise NoCopy(f"backup copy failed its integrity check: {check}")


def backup_sqlite(source: Path, dest: Path, *, transform: Callable[[sqlite3.Connection], None] | None = None) -> None:
    """Copy `source` to `dest` with the online backup API and verify the copy's integrity."""
    def fill(target: sqlite3.Connection) -> None:
        if transform is None:
            src.backup(target)  # consistent snapshot while the daemon keeps writing (WAL)
            return
        # Transform and compact in memory before any snapshot pages reach disk.
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as staging:
            src.backup(staging)
            transform(staging)
            staging.execute("VACUUM")
            staging.backup(target)
    with closing(open_existing(source)) as src:
        write_copy(dest, fill)
