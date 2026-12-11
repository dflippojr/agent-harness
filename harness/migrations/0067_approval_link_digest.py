"""An approval's one-tap link is kept as its SHA-256 hex digest, the way API keys and sign-in sessions are: a link
already issued is rewritten to its digest, so it still decides the approval it was issued for."""
import hashlib
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

from . import StorageRewrite

_CLEANUP = "approval_link_storage_cleanup"
log = logging.getLogger("harness.migrations")


def _migrate(conn: sqlite3.Connection) -> None:
    # Always: a store whose linked rows were deleted still holds links in freed pages and in older snapshots.
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')", (_CLEANUP,))
    for aid, token in conn.execute("SELECT id, token FROM approvals WHERE token != ''").fetchall():
        digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        conn.execute("UPDATE approvals SET token = ? WHERE id = ?", (digest, aid))


def _sanitize_backup(conn: sqlite3.Connection) -> None:
    # Keep the snapshot's original schema/version: an empty token means no issued link in both formats.
    conn.execute("UPDATE approvals SET token = '' WHERE token != ''")


def _snapshots(conn: sqlite3.Connection) -> list[Path]:
    """The copies beside the store: pre-migration snapshots and the copies the store moves made."""
    main = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not main:
        return []
    found = []
    for p in sorted((Path(main).parent / "pre-migration").glob("*.sqlite3")):
        if p.is_symlink():  # its target lives outside this folder: leave it as it is
            log.warning("approval link cleanup skipped %s: it is a symbolic link", p)
        elif p.is_file():
            found.append(p)
    return found


def _checkpoint(conn: sqlite3.Connection, message: str) -> None:
    """Move the WAL into the main file and truncate it; raise while another connection still reads older pages."""
    busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise RuntimeError(message)


def _blank_snapshot(path: Path) -> None:
    """Blank the links in one snapshot and compact it; its schema and version stay as they are."""
    with closing(sqlite3.connect(str(path), isolation_level=None)) as snap:
        try:
            columns = {row[1] for row in snap.execute("PRAGMA table_info(approvals)")}
        except sqlite3.DatabaseError as e:
            if "file is not a database" not in str(e):
                raise
            log.warning("approval link cleanup skipped %s: not a SQLite database", path)
            return
        waiting = "snapshot cleanup is waiting for other database readers to close"
        # First: a copy an earlier blocked start left in the WAL stops this start before it writes another.
        _checkpoint(snap, waiting)
        if "token" in columns:
            snap.execute("UPDATE approvals SET token = '' WHERE token != ''")
        snap.execute("VACUUM")  # also rewrites freed pages that may hold older link text
        _checkpoint(snap, waiting)  # the compacted copy must reach the main file, not stay only in the WAL
        check = snap.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        raise RuntimeError(f"snapshot {path} failed its integrity check: {check}")


def _finish(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM meta WHERE key = ?", (_CLEANUP,)).fetchone():
        return
    # Rebuild from current rows, including free pages, then replace the primary file and discard the old WAL.
    waiting = "approval link storage cleanup is waiting for other database readers to close"
    # First: a copy an earlier blocked start left in the WAL stops this start before it writes another.
    _checkpoint(conn, waiting)
    conn.execute("VACUUM")
    _checkpoint(conn, waiting)
    for snapshot in _snapshots(conn):
        try:
            _blank_snapshot(snapshot)
        except Exception as e:
            raise RuntimeError(f"approval link cleanup of {snapshot} failed: {e}") from e
    # Clear only after cleanup succeeds, so a restart retries any interrupted or blocked cleanup.
    conn.execute("DELETE FROM meta WHERE key = ?", (_CLEANUP,))


up = StorageRewrite(_migrate, _sanitize_backup, _finish)
