"""A scheduled job's recent runs (#1169): `job_sessions` filters `job_id = ?` and takes the newest by `created_at`, once
per job in `GET /jobs`. `sessions_job` finds them in order instead of scanning every session for each job."""
import sqlite3


def up(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX sessions_job ON sessions(job_id, created_at)")
