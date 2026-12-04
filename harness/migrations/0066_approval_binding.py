"""What an approval's card was made from, besides its text: the file's bytes, existence and mode, for each file an
approved change writes (`{}` for a call that writes no file). The change is applied only while those still hold."""
import sqlite3


def up(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE approvals ADD COLUMN binding TEXT NOT NULL DEFAULT '{}'")
