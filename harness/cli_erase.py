"""Erase one provider-CLI conversation from a CLI state directory (#371).

The daemon never mounts a CLI volume on the host, so this file runs inside a throwaway container
(`cli_domains.erase_history`) as ``python3 - <conversation id>``, with this source on stdin and the domain's state
volume at `STATE_DIR`. It has no imports from the harness for that reason. Tests call `erase` directly on a temporary
directory.

What goes, for the conversation id (Claude's session id, Codex's thread id, Cursor's chat id):
- every file or directory whose name contains the id, at any depth (Claude `projects/*/<id>.jsonl` and `<id>/`,
  `file-history/<id>`, `todos/<id>-*`, `session-env/<id>`; Codex `sessions/**/rollout-*-<id>.jsonl` and
  `archived_sessions`; Cursor `config/chats/<hash>/<id>/`);
- the lines of the top-level prompt indexes whose conversation field is the id (`history.jsonl`: `sessionId` or
  `session_id`; `session_index.jsonl`: `id`). Another conversation's line is kept even when its text mentions the id.
  A line that names the id but cannot be attributed (damaged, not UTF-8, a key given twice, conflicting or missing
  conversation fields) is kept and makes the erase incomplete;
- its rows in the top-level SQLite stores (Codex `state_*.sqlite`, `logs_*`, `goals_*`, `memories_*`, `queue_*`), by
  the thread-keyed tables of Codex 0.154.0 (`ROW_DELETES`; recheck them when the pin moves).

The erase fails (`EraseIncomplete`, a non-zero exit) when anything named with the id is left afterwards, or when
some part of the state could not be read or removed, so that the caller never reports a removal it cannot confirm.
It prints counts only, never a path or the id.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys

STATE_DIR = "/state"  # where erase_history mounts the state volume; never taken from the command line
INDEX_ID_FIELDS = {"history.jsonl": ("sessionId", "session_id"),  # Claude's, Codex's
                   "session_index.jsonl": ("id",)}                  # Codex's
INDEXES = tuple(INDEX_ID_FIELDS)
ROW_DELETES = {
    "threads": "DELETE FROM threads WHERE id = ?",
    "thread_dynamic_tools": "DELETE FROM thread_dynamic_tools WHERE thread_id = ?",
    "thread_artifacts": "DELETE FROM thread_artifacts WHERE thread_id = ?",
    "thread_spawn_edges": "DELETE FROM thread_spawn_edges WHERE parent_thread_id = ?1 OR child_thread_id = ?1",
    "thread_goals": "DELETE FROM thread_goals WHERE thread_id = ?",
    "thread_goal_continuation_deferrals": "DELETE FROM thread_goal_continuation_deferrals WHERE thread_id = ?",
    "logs": "DELETE FROM logs WHERE thread_id = ?",
    "stage1_outputs": "DELETE FROM stage1_outputs WHERE thread_id = ?",
    "queued_items": "DELETE FROM queued_items WHERE thread_id = ?",
    "queued_thread_revisions": "DELETE FROM queued_thread_revisions WHERE thread_id = ?",
}
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{15,127}")


class EraseIncomplete(Exception):
    """Something of the conversation may be left: a part could not be read or removed, or a name remains."""


def _rmtree(path: str, errors: list) -> None:
    def failed(_function, _path, exc):
        errors.append(exc[1] if isinstance(exc, tuple) else exc)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=failed)
    else:  # pragma: no cover - the CLI image and CI run 3.12 or later
        shutil.rmtree(path, onerror=failed)


def _remove_named(root: str, conv_id: str, errors: list) -> int:
    removed = 0
    for dirpath, dirnames, filenames in os.walk(root, onerror=errors.append):
        for name in [d for d in dirnames if conv_id in d]:
            path = os.path.join(dirpath, name)
            dirnames.remove(name)
            if os.path.islink(path):  # a link is removed itself, never followed
                filenames.append(name)
                continue
            _rmtree(path, errors)
            removed += 1
        for name in filenames:
            if conv_id in name:
                try:
                    os.remove(os.path.join(dirpath, name))
                    removed += 1
                except OSError as e:
                    errors.append(e)
    return removed


def _remaining(root: str, conv_id: str, errors: list) -> int:
    """How many names containing the id are still under `root` (a part that cannot be read counts as an error)."""
    left = 0
    for _dirpath, dirnames, filenames in os.walk(root, onerror=errors.append):
        left += sum(conv_id in name for name in (*dirnames, *filenames))
    return left


def _no_duplicate_keys(pairs: list) -> dict:
    record: dict = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("a key is given twice")
        record[key] = value
    return record


def _mentions(value, conv_id: str) -> bool:
    if isinstance(value, str):
        return conv_id in value
    if isinstance(value, dict):
        return any(_mentions(k, conv_id) or _mentions(v, conv_id) for k, v in value.items())
    if isinstance(value, list):
        return any(_mentions(v, conv_id) for v in value)
    return False


def _index_line(line: bytes, conv_id: str, fields: tuple) -> str:
    """"erase" for the conversation's own line, "keep" for any other, "unsure" for a line that names the id but
    cannot be attributed to one conversation."""
    named = conv_id.encode() in line
    try:
        record = json.loads(line, object_pairs_hook=_no_duplicate_keys)
    except ValueError:  # damaged, not UTF-8, or a key given twice
        return "unsure" if named else "keep"
    ids = [record[field] for field in fields if field in record] if isinstance(record, dict) else []
    if ids and all(isinstance(i, str) for i in ids) and len(set(ids)) == 1:
        return "erase" if ids[0] == conv_id else "keep"
    return "unsure" if named or _mentions(record, conv_id) else "keep"


def _filter_index(path: str, conv_id: str, fields: tuple, errors: list) -> int:
    with open(path, "rb") as f:
        lines = f.readlines()
    verdicts = [_index_line(line, conv_id, fields) for line in lines]
    errors += [ValueError("an index line names the conversation but cannot be attributed")
               for v in verdicts if v == "unsure"]
    kept = [line for line, verdict in zip(lines, verdicts, strict=True) if verdict != "erase"]
    if len(kept) == len(lines):
        return 0
    with open(path, "r+b") as f:  # in place, so the file keeps its owner and mode
        f.writelines(kept)
        f.truncate()
    return len(lines) - len(kept)


def _delete_rows(path: str, conv_id: str) -> int:
    removed = 0
    conn = sqlite3.connect(path, timeout=10)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in sorted(tables & ROW_DELETES.keys()):
            removed += conn.execute(ROW_DELETES[table], (conv_id,)).rowcount
        conn.commit()
    finally:
        conn.close()
    return removed


def erase(root: str, conv_id: str) -> int:
    """Remove conversation `conv_id` from the CLI state under `root`; returns how many files, lines and rows went."""
    if not SAFE_ID.fullmatch(conv_id):
        raise ValueError(f"refusing to erase by an unsafe conversation id {conv_id!r}")
    errors: list = []
    removed = _remove_named(root, conv_id, errors)
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        if name in INDEXES:
            removed += _filter_index(path, conv_id, INDEX_ID_FIELDS[name], errors)
        elif name.endswith((".sqlite", ".db")):
            removed += _delete_rows(path, conv_id)
    left = _remaining(root, conv_id, errors)
    if left or errors:
        raise EraseIncomplete(f"{left} item(s) remain and {len(errors)} part(s) could not be read or removed")
    return removed


def main(argv: list[str], root: str = STATE_DIR) -> int:
    try:
        print(erase(root, argv[0]))
    except EraseIncomplete as e:
        print(f"erase incomplete: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
