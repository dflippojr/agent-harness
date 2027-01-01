"""What a backup lacks. `INCOMPLETE.txt` in a backup's folder names each thing that the server has but could not copy, as the
folder's other files are named: `apps/<app_id>.sqlite3` for a store, `member-keys.key` for the members' key. A folder without
that file lacks nothing, or was made before backups said so.

A folder counts as complete when it has the main store and lacks no store. The members' key doesn't count there: its copies are
kept apart from the dated folders and are never removed.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .member_key import KEY_FILE, open_copy

RECORD = "INCOMPLETE.txt"
UNREADABLE = f"something that {RECORD} doesn't tell"
_HEAD = "The server could not copy these when it made this backup:"


def store_item(app_id: str) -> str:
    return f"apps/{app_id}.sqlite3"


def write(folder: Path, lacks: list[str]) -> None:
    """Nothing for a backup that lacks nothing."""
    if lacks:
        (folder / RECORD).write_text("\n".join([_HEAD, *lacks]) + "\n", encoding="utf-8")


def read(folder: Path, strict: bool = False) -> list[str]:
    """What the backup in `folder` lacks. A record that can't be read says that something is. `strict`: an OSError, also when
    there is no record."""
    path = folder / RECORD
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return [UNREADABLE]
        lines = path.read_text(encoding="utf-8").splitlines()
    except ValueError:
        return [UNREADABLE]
    except OSError as e:
        if strict:
            raise
        return [] if isinstance(e, FileNotFoundError) else [UNREADABLE]
    return [line for line in lines[1:] if line.strip()] or [UNREADABLE]


def stores_lacking(folder: Path, strict: bool = False) -> set[str]:
    return set(read(folder, strict)) - {KEY_FILE}


def is_main(copy: Path) -> bool:
    """Whether the file `copy` is a main store. A database without tables is none: an earlier version made one when the main store
    was away. An OSError or sqlite3.OperationalError when it can't be read, which says nothing about it."""
    with closing(open_copy(copy)) as conn:
        try:
            return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'").fetchone() is not None
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError:       # damaged
            return False


def has_main(folder: Path) -> bool:
    """Whether the main store's copy is there, and is one (`is_main`)."""
    copy = folder / "harness.sqlite3"
    try:
        return stat.S_ISREG(os.lstat(copy).st_mode) and is_main(copy)
    except (OSError, sqlite3.Error):
        return False


def is_complete(folder: Path) -> bool:
    return has_main(folder) and not stores_lacking(folder)
