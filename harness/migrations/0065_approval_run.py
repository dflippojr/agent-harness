"""Each approval records the run that asked it (the session's `run.run_id` then), so a decision made in one run never
authorizes a call in another. Older rows read back '' and match only a run that has no id (one started before)."""
import sqlite3


def up(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE approvals ADD COLUMN run_id TEXT NOT NULL DEFAULT ''")
