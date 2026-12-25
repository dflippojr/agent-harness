"""When an approval was used (`used_at`, NULL until then): an approval lets its call run once.

Which of the approvals given before this step already let their call run is not recorded, so all of them count as used:
a call that was approved but had not started is asked again."""
import sqlite3


def up(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE approvals ADD COLUMN used_at REAL")
    conn.execute("UPDATE approvals SET used_at = COALESCE(decided_at, created_at) WHERE status = 'approved'")
