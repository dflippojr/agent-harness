"""Consistent SQLite file copies, shared by nightly backups and pre-migration snapshots."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable


def backup_sqlite(source: Path, dest: Path, *, transform: Callable[[sqlite3.Connection], None] | None = None) -> None:
    """Copy `source` to `dest` with the online backup API and verify the copy's integrity."""
    src = sqlite3.connect(str(source))
    target = sqlite3.connect(str(dest))
    try:
        if transform is None:
            src.backup(target)  # consistent snapshot while the daemon keeps writing (WAL)
        else:
            # Transform and compact in memory before any snapshot pages reach disk.
            with closing(sqlite3.connect(":memory:", isolation_level=None)) as staging:
                src.backup(staging)
                transform(staging)
                staging.execute("VACUUM")
                staging.backup(target)
        check = target.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        target.close()
        src.close()
    if check != "ok":
        raise RuntimeError(f"backup copy failed its integrity check: {check}")
