"""Erase one provider-CLI conversation from a CLI state directory (#371).

The daemon never mounts a CLI volume on the host, so this file runs inside a throwaway container
(`cli_domains.erase_history`) as ``python3 - <conversation id>``, with this source on stdin and the domain's state
volume at `STATE_DIR`. It has no imports from the harness for that reason. Tests call `erase` directly on a temporary
directory.

What goes, for the conversation id (Claude's session id, Codex's thread id, Cursor's chat id):
- the conversation's own files and directories in the supported layouts, by exact name only (Claude
  `projects/*/<id>.jsonl` and `projects/*/<id>/`, `file-history/<id>`, `todos/<id>-agent-*.json`,
  `session-env/<id>`; Codex `sessions/**/rollout-<timestamp>-<id>.jsonl` and the same under `archived_sessions`;
  Cursor `config/chats/<hash>/<id>/`, and its transcripts `data/projects/*/agent-transcripts/<id>/` and
  `data/projects/*/agent-transcripts/<id>.jsonl` (`.txt`, `.json`)). Nothing is removed merely because its name
  contains the id. Every directory on the way must be a real directory: a link there, dangling or not, is never
  followed and makes the erase incomplete;
- the lines of the top-level prompt indexes whose conversation field is the id (`history.jsonl`: `sessionId` or
  `session_id`; `session_index.jsonl`: `id`). Another conversation's line is kept even when its text mentions the id.
  A damaged line (not valid JSON, not strict UTF-8, NaN or Infinity, a key given twice, not an object), whatever it
  holds, and a line that names the id but cannot be attributed (conflicting or missing conversation fields) are
  kept and make the erase incomplete. The index is replaced by a synced copy renamed over it, never rewritten in place, and an index with
  another name (a hard link) is left alone and makes the erase incomplete. A copy an interrupted erase left beside an
  index (`.<index>.<random>.erase`) is removed first; one that cannot be removed makes the erase incomplete;
- its rows in the top-level SQLite stores (Codex `state_*.sqlite`, `logs_*`, `goals_*`, `memories_*`, `queue_*`), by
  the thread-keyed tables of Codex 0.154.0 (`ROW_DELETES`; recheck them when the pin moves).

The erase fails (`EraseIncomplete`, a non-zero exit) when any of those paths is left afterwards, when a file of
the conversation keeps another name in the state (a hard link), when one of those paths or a prompt index is a
symbolic link (a link, dangling or not, is left in place: removing it would not remove what it points to), or when
some part of the state could not be read or removed, so that the caller does not report a removal of these paths that
it cannot confirm.
It prints counts only, never a path or the id.

What this guarantees is the removal of the conversation's own files, index lines and rows listed above. It does not
guarantee that copies the session made of its conversation elsewhere in its own writable state are gone (a copy or a
hard link under another name; the hard-link and link checks catch what they can see when they run, no more), nor
anything other sessions or processes writing to the same state change while the erase runs (a directory swapped for a
link mid-erase, another session's open prompt index written after the erase replaced it).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile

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
# What Cursor Agent 2026.11.22 writes a transcript as: <id>.jsonl, <id>.txt or <id>.json, in a directory <id>/ (beside
# its subagents' transcripts in <id>/subagents/) or, in the older layout, flat in agent-transcripts.
CURSOR_TRANSCRIPT_EXTS = ("jsonl", "txt", "json")
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{15,127}")


class EraseIncomplete(Exception):
    """Something of the conversation may be left: a part could not be read, removed or attributed, or one of its paths
    remains."""


def _rmtree(path: str, errors: list) -> None:
    def failed(_function, _path, exc):
        errors.append(exc[1] if isinstance(exc, tuple) else exc)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=failed)
    else:  # pragma: no cover - the CLI image and CI run 3.12 or later
        shutil.rmtree(path, onerror=failed)


def _children(path: str, errors: list) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as e:
        errors.append(e)
        return []


def _exists(path: str, errors: list) -> bool:
    try:
        os.lstat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:  # cannot tell
        errors.append(e)
        return False


def _layout_dir(root: str, parts: tuple, errors: list) -> bool:
    """True when `root`/`parts` is a real directory, checked one component at a time without following any link. A
    link on the way, dangling or not, is an error: what it leads to is neither erased nor skipped unseen."""
    path = root
    for part in parts:
        path = os.path.join(path, part)
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as e:
            errors.append(e)
            return False
        if stat.S_ISLNK(st.st_mode):
            errors.append(ValueError("a directory of a CLI layout is a link"))
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


def _targets(root: str, conv_id: str, errors: list) -> list[str]:
    """The conversation's own paths in the supported CLI layouts that exist: exact names only, never a path merely
    because its name contains the id. Every directory on the way must be a real directory, not a link."""
    join = os.path.join
    rollout = re.compile(r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-" + re.escape(conv_id) + r"\.jsonl")
    candidates = []
    if _layout_dir(root, ("projects",), errors):  # Claude
        for project in _children(join(root, "projects"), errors):
            if _layout_dir(root, ("projects", project), errors):
                candidates += [join(root, "projects", project, f"{conv_id}.jsonl"),
                               join(root, "projects", project, conv_id)]
    for top in ("file-history", "session-env"):
        if _layout_dir(root, (top,), errors):
            candidates.append(join(root, top, conv_id))
    if _layout_dir(root, ("todos",), errors):
        candidates += [join(root, "todos", name) for name in _children(join(root, "todos"), errors)
                       if name.startswith(f"{conv_id}-agent-") and name.endswith(".json")]
    for top in ("sessions", "archived_sessions"):  # Codex
        if _layout_dir(root, (top,), errors):
            for dirpath, dirnames, filenames in os.walk(join(root, top), onerror=errors.append):
                for name in (*dirnames, *filenames):  # os.walk lists a link, even a dangling one, never follows it
                    if os.path.islink(join(dirpath, name)):
                        errors.append(ValueError("an entry of a CLI layout is a link"))
                candidates += [join(dirpath, name) for name in (*dirnames, *filenames) if rollout.fullmatch(name)]
    if _layout_dir(root, ("config", "chats"), errors):  # Cursor's chat stores
        for chat in _children(join(root, "config", "chats"), errors):
            if _layout_dir(root, ("config", "chats", chat), errors):
                candidates.append(join(root, "config", "chats", chat, conv_id))
    if _layout_dir(root, ("data", "projects"), errors):  # Cursor's transcripts
        for project in _children(join(root, "data", "projects"), errors):
            if _layout_dir(root, ("data", "projects", project, "agent-transcripts"), errors):
                transcripts = join(root, "data", "projects", project, "agent-transcripts")
                candidates += [join(transcripts, conv_id),
                               *(join(transcripts, f"{conv_id}.{ext}") for ext in CURSOR_TRANSCRIPT_EXTS)]
    return [path for path in candidates if _exists(path, errors)]


def _remove(path: str, errors: list) -> int:
    if os.path.isdir(path) and not os.path.islink(path):
        _rmtree(path, errors)
        return 1
    try:  # a file, or a link, which is removed itself and never followed
        os.remove(path)
        return 1
    except OSError as e:
        errors.append(e)
        return 0


def _shared_files(path: str, errors: list) -> set | None:
    """The (device, inode) of each file under conversation path `path` that has another name too. None when `path`
    is or holds a link: removing a link would not remove what it points to, so the path is left and the erase is
    incomplete."""
    shared: set = set()
    entries = [path]
    if os.path.isdir(path) and not os.path.islink(path):
        for dirpath, dirnames, filenames in os.walk(path, onerror=errors.append):
            entries += [os.path.join(dirpath, name) for name in (*dirnames, *filenames)]
    for entry in entries:
        try:
            st = os.lstat(entry)
        except OSError as e:
            errors.append(e)
            continue
        if stat.S_ISLNK(st.st_mode):
            errors.append(ValueError("a conversation path is or holds a link"))
            return None
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            shared.add((st.st_dev, st.st_ino))
    return shared


def _left_over(root: str, shared: set, errors: list) -> int:
    """Walk the whole state: every part that cannot be read is an error, and every remaining name of a file the
    conversation shared (a hard link) is left over."""
    left = 0
    for dirpath, _dirnames, filenames in os.walk(root, onerror=errors.append):
        if not shared:
            continue
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError as e:
                errors.append(e)
                continue
            left += (st.st_dev, st.st_ino) in shared
    return left


def _no_duplicate_keys(pairs: list) -> dict:
    record: dict = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("a key is given twice")
        record[key] = value
    return record


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _mentions(value, conv_id: str) -> bool:
    if isinstance(value, str):
        return conv_id in value
    if isinstance(value, dict):
        return any(_mentions(k, conv_id) or _mentions(v, conv_id) for k, v in value.items())
    if isinstance(value, list):
        return any(_mentions(v, conv_id) for v in value)
    return False


def _index_line(line: bytes, conv_id: str, fields: tuple) -> str:
    """"erase" for the conversation's own line, "keep" for another conversation's, "unsure" for a damaged line (not
    valid JSON, not UTF-8, a key given twice, not an object), whatever it holds, and for a line that names the id but
    cannot be attributed to one conversation. A blank line is kept."""
    if not line.strip():
        return "keep"
    try:
        record = json.loads(line.decode("utf-8", errors="strict"), object_pairs_hook=_no_duplicate_keys,
                            parse_constant=_no_constant)
    except ValueError:  # damaged, not strict UTF-8, NaN or Infinity, or a key given twice
        return "unsure"
    if not isinstance(record, dict):
        return "unsure"
    ids = [record[field] for field in fields if field in record]
    if ids and all(isinstance(i, str) for i in ids) and len(set(ids)) == 1:
        return "erase" if ids[0] == conv_id else "keep"
    return "unsure" if conv_id.encode() in line or _mentions(record, conv_id) else "keep"


COPY_SUFFIX = ".erase"
# The copy `_replace` writes beside an index: `.<index>.<mkstemp's random part>.erase`.
COPY_NAME = re.compile(r"\.(?:" + "|".join(re.escape(name) for name in INDEX_ID_FIELDS) + r")\.[A-Za-z0-9_]+"
                       + re.escape(COPY_SUFFIX))


def _remove_copies(root: str, errors: list) -> None:
    """Remove the index copies an interrupted erase left beside the indexes (they hold its kept lines). One that
    cannot be removed is an error."""
    for name in _children(root, errors):
        if COPY_NAME.fullmatch(name):
            try:
                os.unlink(os.path.join(root, name))  # a link is removed itself, never followed
            except OSError as e:
                errors.append(e)


def _replace(path: str, lines: list, st: os.stat_result, errors: list) -> bool:
    """Write `lines` to a new file beside `path` with its mode (and owner), sync it, rename it over `path` and sync
    the directory: an interruption leaves either the whole old index or the whole new one, never a mix."""
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{os.path.basename(path)}.", suffix=COPY_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.writelines(lines)
            f.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), stat.S_IMODE(st.st_mode))
            mine = os.fstat(f.fileno())
            if hasattr(os, "fchown") and (mine.st_uid, mine.st_gid) != (st.st_uid, st.st_gid):
                os.fchown(f.fileno(), st.st_uid, st.st_gid)
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except OSError as e:
        errors.append(e)
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        return False
    if os.name != "nt":  # a directory cannot be opened for syncing on Windows
        try:
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as e:
            errors.append(e)
    return True


def _filter_index(path: str, conv_id: str, fields: tuple, errors: list) -> int:
    st = os.lstat(path)
    if st.st_nlink > 1:  # the other name would keep the old index
        errors.append(ValueError("a prompt index has another name"))
        return 0
    with open(path, "rb") as f:
        lines = f.readlines()
    verdicts = [_index_line(line, conv_id, fields) for line in lines]
    errors += [ValueError("an index line is damaged or cannot be attributed")
               for v in verdicts if v == "unsure"]
    kept = [line for line, verdict in zip(lines, verdicts, strict=True) if verdict != "erase"]
    if len(kept) == len(lines):
        return 0
    return len(lines) - len(kept) if _replace(path, kept, st, errors) else 0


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
    _remove_copies(root, errors)
    removed, shared = 0, set()
    for path in _targets(root, conv_id, errors):
        files = _shared_files(path, errors)
        if files is not None:
            shared |= files
            removed += _remove(path, errors)
    for name in INDEXES:
        path = os.path.join(root, name)
        if os.path.islink(path) or (os.path.lexists(path) and not os.path.isfile(path)):
            errors.append(ValueError("a prompt index is not a regular file"))  # a link may lead to the index
        elif os.path.isfile(path):
            removed += _filter_index(path, conv_id, INDEX_ID_FIELDS[name], errors)
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if name.endswith((".sqlite", ".db")) and os.path.isfile(path):
            removed += _delete_rows(path, conv_id)
    left = len(_targets(root, conv_id, errors)) + _left_over(root, shared, errors)
    left += sum(bool(COPY_NAME.fullmatch(name)) for name in _children(root, errors))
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
