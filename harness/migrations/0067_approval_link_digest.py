"""An approval's one-tap link is kept as its SHA-256 hex digest, the way API keys and sign-in sessions are: a link
already issued is rewritten to its digest, so it still decides the approval it was issued for."""
import hashlib
import sqlite3


def up(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT id, token FROM approvals WHERE token != ''").fetchall()
    for aid, token in rows:
        digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        conn.execute("UPDATE approvals SET token = ? WHERE id = ?", (digest, aid))
