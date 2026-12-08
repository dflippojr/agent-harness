"""An approval's one-tap link is kept as its SHA-256 hex digest, the way API keys and sign-in sessions are: a link
already issued is rewritten to its digest, so it still decides the approval it was issued for."""
import hashlib
import sqlite3

from . import StorageRewrite

_CLEANUP = "approval_link_storage_cleanup"


def _migrate(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT id, token FROM approvals WHERE token != ''").fetchall()
    if rows:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')", (_CLEANUP,))
    for aid, token in rows:
        digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        conn.execute("UPDATE approvals SET token = ? WHERE id = ?", (digest, aid))


def _sanitize_backup(conn: sqlite3.Connection) -> None:
    # Keep the snapshot's original schema/version: an empty token means no issued link in both formats.
    conn.execute("UPDATE approvals SET token = '' WHERE token != ''")


def _finish(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM meta WHERE key = ?", (_CLEANUP,)).fetchone():
        return
    # Rebuild from current rows, including free pages, then replace the primary file and discard the old WAL.
    conn.execute("VACUUM")
    busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise RuntimeError("approval link storage cleanup is waiting for other database readers to close")
    # Clear only after cleanup succeeds, so a restart retries any interrupted or blocked cleanup.
    conn.execute("DELETE FROM meta WHERE key = ?", (_CLEANUP,))


up = StorageRewrite(_migrate, _sanitize_backup, _finish)
