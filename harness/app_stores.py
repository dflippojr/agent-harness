"""Per-App data stores (#330).

Each App's sessions live in their own SQLite file, `<data_dir>/apps/<app_id>/harness.sqlite3`, which runs the same
versioned migrations (#256) and has its own writer thread and read pool (#294). Stables is an App too
(`WEB_APP_ID`, #330 decision 4): its store holds the sessions with no App, the owner's and members', and stays open
for the daemon's life. The main store keeps everything else: the App registry (`api_keys`, Web's row included),
per-App usage and error counters, provider credentials, settings, jobs, skills, accounts and the audit log.
`migrate_web_store` moves the sessions the main store held before into Web's store, once.

`SessionStores` stands in for the main `Database`. A call about one session (`get_session(sid)`, `insert_event(sid,
...)`, ...) runs on that session's store; anything else runs on the main store. A transaction (`write`/`awrite`) that
touches a session must run on that session's writer: `db.for_session(sid).write(fn)`, or `db.for_app(app_id)` for a
session not created yet. An App store opens on first use and closes after `APP_STORE_IDLE_SECONDS` without one.
`db.sessions` (on `SessionStores`, `for_app(app_id)` and `scope(app_id)`) is the one per-session routing proxy
(`_RoutedSessions`, #992 stage 6): `SessionStore`'s methods, each routed the same way.

The owner and members never read another App's store (#330 decision 3): their lists, searches and id lookups cover
Web's store only, and an App's cover its own (`db.scope(app_id)`), plus Web's for an owner-granted `sessions:all` read.
A query narrowed to an App (`app_id=...`) never reads Web's store, which holds no App's sessions. The owner sees
per-App metadata instead (`app_metadata`): session counts by status from the index, usage and the last error from the
main store.

An App's sessions keep their files in its folder too (`storage.session_dirs`): `workspaces/`, `transcripts/`,
`checkpoints/` and `artifacts/` next to the store. `drop_app` erases the whole folder once a revoked App's grace is
over (#330 decision 5; the manager's `sweep_app_data` decides when).
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import weakref
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .db import Database, merge_newest_first
from .session_store import SessionStore, approval_link_digest
from .fileops import remove_tree
from .sqlite_backup import NoCopy, backup_sqlite, keep_wal, open_existing, write_copy
from .storage import is_reparse_point, is_there, lost_link, readable

log = logging.getLogger(__name__)

APP_STORE_FILE = "harness.sqlite3"
# An App store nobody has used for this long is closed (its writer thread stopped, its read pool emptied). The next
# call reopens it, so this only bounds the threads and file handles of Apps that have gone quiet.
APP_STORE_IDLE_SECONDS = 300.0
_APP_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
LINK_DIGEST_VERSION = 67  # migration 0067 keeps each approval link as its digest
# Rows tied to one session (by session_id) that live in its App's store. The search index is rebuilt there from the
# events; `usage` (metadata) and `stream_tickets` (auth) stay in the main store.
SESSION_TABLES = ("events", "artifacts", "approvals", "app_tool_calls", "smart_reviews", "review_comments",
                  "secret_dismissals", "checkpoints", "namespace_audit")
# Session methods whose first argument is a session id: they run on that session's store.
_BY_SESSION = frozenset({
    "get_session", "get_session_for_user", "session_brief", "add_checkpoint", "checkpoints",
    "show_checkpoints_through", "delete_checkpoints", "put_artifact", "read_artifact", "full_artifact",
    "add_review_comment", "list_review_comments", "add_secret_dismissal", "secret_dismissals",
    "delete_review_comments", "insert_event", "events", "has_tool_result", "cloned_from", "pushed_heads",
    "last_event_seq", "session_card_bits", "approval_for_exact_call", "use_approval", "approvals", "insert_app_tool_call",
    "get_app_tool_call", "app_tool_calls", "finish_app_tool_call", "patch_run", "unset_run", "bump_run",
})
# The by-session calls above that write. An erased App session's id leaves the index, so they would land in the main
# store (the owner's): they are refused for it instead.
_SESSION_WRITES = frozenset({
    "add_checkpoint", "show_checkpoints_through", "delete_checkpoints", "put_artifact", "add_review_comment",
    "add_secret_dismissal", "delete_review_comments", "insert_event", "insert_app_tool_call", "finish_app_tool_call",
    "patch_run", "unset_run", "bump_run", "use_approval",
})
# Session columns the in-memory index of App sessions mirrors.
_INDEXED = ("app_id", "owner_id", "kind", "status")
_SEQ = itertools.count(1)  # orders the index updates staged by transactions, in the order they ran
_ENDED = ("done", "failed", "cancelled")
# `with_app` for the daemon's own lookups, which reach every App's sessions. Callers acting for a person or an App
# pass "" (the owner and members: the main store only) or the App's id (the main store plus that App's own).
EVERY_APP = "*"
# Lists, searches and id lookups that take `with_app`; `scope(app_id)` fills it in.
_SCOPED = frozenset({"list_sessions", "session_page", "search_events", "find_session_ids", "pending_approvals"})
_APP_ERROR = "app_error:"  # meta key prefix: an App's failed-session count and last error (metadata, main store)
# Stables' reserved App id (#330 decision 4). Its store holds every session with no App (the owner's and
# members'); it has no token, is never revoked or erased, and its sessions keep their owner's folders (`storage`).
WEB_APP_ID = "app-web"
# `dry-run`: log what the move into Web's store would do and leave everything where it is (the main store keeps the
# sessions and serves them, as before #330 stage c).
WEB_MIGRATION_ENV = "HARNESS_WEB_STORE_MIGRATION"
WEB_STORE_META = "web_store"  # main-store meta: when the sessions moved into Web's store, how many, and the backup
# Where each core store's rows live behind SessionStores (#992): "main" (the main store's, as the App registry's), or
# None when its rows are routed per session. A wrapper hands out a "main" store's object as the main store's. For a
# routed one it hands out its own routing proxy (`sessions`, `_RoutedSessions`) and never one Database's store.
# tests/test_database_shim.py checks that it names every store in `db.CORE_STORES`.
_STORE_HOME: dict[str, str | None] = {"credentials": "main", "sessions": None, "accounts": "main", "apps": "main",
                                     "usage": "main"}
# SessionStores' own session methods that keep its index current (sessions and approvals): an App's route runs these
# rather than its store's.
_INDEXING = frozenset({"insert_session", "update_session", "delete_session", "insert_approval",
                       "adopt_unnamed_run"})
# SessionStore's own methods: what a routing proxy (`<wrapper>.sessions`) hands out.
_SESSION_METHODS = frozenset(n for n, v in vars(SessionStore).items() if callable(v) and not n.startswith("_"))
# SessionStore methods about one App's own rows that take no session id (#992 stage 6): its end users, idempotency keys
# and namespace audit. They run on an App's route (`for_app(app_id).sessions`); `SessionStores.sessions` refuses them,
# since it cannot tell whose rows they are.
_APP_ROWS = frozenset({"register_end_user", "end_users", "forget_end_user", "insert_idempotency_key",
                       "drop_expired_idempotency_keys", "find_idempotency_key", "insert_namespace_audit",
                       "prune_namespace_audit", "namespace_audit_page"})


APP_READ_SECONDS = 5.0      # how long the look into an App's store waits for another program that has locked it
# SQLite would read the last writes to an earlier store, which can be there, as if they were those of the one put in its place.
_BESIDE = "the files that have its name with -wal and -shm after it"
PUT_BACK = f"put the store back. If it comes from a backup, move {_BESIDE} away first"
EXCHANGED = f"Stop the server. Move the store that is there away, with {_BESIDE}. Put the right store there and start the server"
MOVED = f"If the store that the server has open was only moved, move it back. Otherwise: {EXCHANGED}"
CHANGED = f"If nobody put another store there, leave all as it is and restart the server. Otherwise: {EXCHANGED}"


class StoreUnread(RuntimeError):
    """What is in an App's store isn't known, so neither are its sessions. `missing`: no store is there, though the App had
    one or has files. `exchanged`: another one is there, which must not be opened."""
    def __init__(self, why: str, missing: bool = False, exchanged: bool = False):
        super().__init__(why)
        self.missing, self.exchanged = missing, exchanged


class WebStoreMismatch(RuntimeError):
    """The rows copied into Web's store do not match the main store's: the move is aborted and rolled back."""


def app_dir(data_dir: Path, app_id: str) -> Path:
    """An App's data folder."""
    if not _APP_ID.fullmatch(app_id or ""):
        raise ValueError(f"not an App id: {app_id!r}")
    return Path(data_dir) / "apps" / app_id


def _has_files(folder: Path) -> bool:
    """Whether anything but empty folders is in an App's folder. OSError when it can't be told."""
    def fail(e: OSError) -> None:
        raise e
    if lost := lost_link(folder):
        raise StoreUnread(f"{folder} leads to {lost}, where nothing is")
    if not folder.is_dir():
        return False
    return any(files or any(is_reparse_point(Path(top, name)) for name in folders)
               for top, folders, files in os.walk(folder, onerror=fail))


def _file_id(path: Path) -> tuple[int, int, int, int] | None:
    """What tells the file at `path` from any other: its place on the disk, and its size and last write, since a new file
    can get the place of one that is gone, and one can be copied over another. None when no file can be read there."""
    try:
        now = os.stat(path)
    except OSError:
        return None
    return (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) if stat.S_ISREG(now.st_mode) else None


def _same_path(a: str | Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _chunks(ids: list[str], size: int = 500):
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _marks(ids: Sequence[str]) -> str:
    return ",".join("?" * len(ids))


def _session_row_counts(db: Database, sids: list[str]) -> dict[str, int]:
    """Rows of sessions `sids` in `db`, by table (on the connection this thread has: a read or the writer)."""
    counts = {}
    for table in ("sessions", *SESSION_TABLES):
        key = "id" if table == "sessions" else "session_id"
        counts[table] = sum(db.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {key} IN ({_marks(part)})",
                                            part).fetchone()[0] for part in _chunks(sids))
    return counts


def _delete_session_rows(conn: sqlite3.Connection, sids: list[str]) -> None:
    for part in _chunks(sids):
        for table in (*SESSION_TABLES, "search_index"):
            conn.execute(f"DELETE FROM {table} WHERE session_id IN ({_marks(part)})", part)
        conn.execute(f"DELETE FROM sessions WHERE id IN ({_marks(part)})", part)


def _close_left_calls(conn: sqlite3.Connection, working: Sequence[str]) -> None:
    """Close the App calls in this store that nobody waits for, except those of the sessions that are `working` in this
    process. Only a hosted CLI goes back into its call after a restart, so its run's own stay, and so do all of its run
    that doesn't say when it began. Those that ended runs left open, as they did before #1363, close, and so do all of the
    harness's own loop."""
    conn.execute("UPDATE app_tool_calls SET status = 'expired', finished_at = ? WHERE status = 'pending' "
                 f"AND session_id NOT IN ({_marks(working)}) AND NOT EXISTS ("
                 f"SELECT 1 FROM sessions s WHERE s.id = app_tool_calls.session_id AND s.status NOT IN ({_marks(_ENDED)}) "
                 "AND s.backend != 'local' "
                 "AND app_tool_calls.created_at >= COALESCE(json_extract(s.run, '$.started_at'), 0))",
                 (time.time(), *working, *_ENDED))


def _unused(path: Path) -> Path:
    """`path`, or `path` with a counter, so that no backup overwrites an earlier one; its folder created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stem = path.stem
    for n in itertools.count(1):
        if not path.exists():
            return path
        path = path.with_name(f"{stem}-{n}{path.suffix}")
    raise AssertionError("unreachable")


def _kind(name: str) -> str | None:
    return getattr(getattr(Database, name, None), "db_kind", None)


def _session_kind(name: str) -> str | None:
    return getattr(getattr(SessionStore, name, None), "db_kind", None)


def _refuse_session_name(name: str) -> None:
    """A `SessionStore` method asked of a wrapper itself rather than of its `sessions` proxy: refused, so a call left
    over from the removed forwarding shim (#992 stage 6) fails rather than taking an older route."""
    if name in _SESSION_METHODS:
        raise AttributeError(f"{name} is a SessionStore method: call it on this wrapper's `sessions` routing proxy")


def _like(prefix: str) -> re.Pattern:
    """`SessionStore.find_session_ids`'s case-insensitive literal prefix match as a regex (#785)."""
    return re.compile(re.escape(prefix) + ".*", re.IGNORECASE | re.DOTALL)


class _OpenStore:
    __slots__ = ("db", "users", "last_used")

    def __init__(self, db: Database):
        self.db, self.users, self.last_used = db, 0, time.monotonic()


class _ThreadAio:
    """`await store.aio.<method>(...)`: the method in a worker thread, off the event loop. A wrapper's own `aio`
    (`refuse_sessions`) refuses a `SessionStore` method as the wrapper does, even one SessionStores defines itself:
    those run through `<wrapper>.sessions.aio`."""

    def __init__(self, target, refuse_sessions: bool = False):
        self._target, self._refuse_sessions = target, refuse_sessions

    def __getattr__(self, name: str):
        if self._refuse_sessions:
            _refuse_session_name(name)
        method = getattr(self._target, name)

        async def call(*args, **kwargs):
            return await asyncio.to_thread(method, *args, **kwargs)
        return call


class _RoutedSessions:
    """`<wrapper>.sessions` behind `SessionStores`: the one per-session routing proxy (#992 stage 6, decision 1). It
    has `SessionStore`'s methods, and its wrapper routes each call to the store that holds the rows, held for that call
    only (never a method bound to one Database's store, which could outlive the hold):

    - `SessionStores.sessions` by session id (a write about an erased App session refused), SessionStores' own
      overrides, and Web's store otherwise; an App's own rows (`_APP_ROWS`) refused.
    - `for_app(app_id).sessions` (and `for_session(sid).sessions` for an App session) on that App's store.
    - `scope(app_id).sessions` as `SessionStores.sessions`, with lists, searches and id lookups narrowed to what that
      App (or, for "", the owner) may see.

    A Web route is Web's own Database, whose `sessions` is its store."""

    def __init__(self, route: Callable[[str], Callable[..., Any]]):
        self._route = route
        self.aio = _ThreadAio(self)

    def __getattr__(self, name: str) -> Any:
        if name not in _SESSION_METHODS:
            raise AttributeError(f"SessionStore has no method {name!r}")
        return self._route(name)


class _AppStore:
    """One App's store with the Database interface. It holds no connection: each call opens the store if it was
    closed and keeps it open until the call returns (a write until it has committed)."""

    def __init__(self, stores: SessionStores, app_id: str):
        self._stores, self.app_id = stores, app_id
        self.aio = _ThreadAio(self)  # its own __getattr__ refuses a session method
        self.sessions = _RoutedSessions(self._session_route)

    def _session_route(self, name: str) -> Callable[..., Any]:
        stores, app_id = self._stores, self.app_id
        if name in _INDEXING:
            return getattr(stores, name)
        write = _session_kind(name) == "write"

        def call(*args, **kwargs):
            with stores._using(app_id, write=write) as db:
                return getattr(db.sessions, name)(*args, **kwargs)
        return call

    def for_session(self, sid: str):
        return self._stores.for_session(sid)

    def for_app(self, app_id: str):
        return self._stores.for_app(app_id)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        stores, app_id = self._stores, self.app_id
        if name in _STORE_HOME:  # never the App's own copy of a core store, nor one held past its release
            return stores.core_store(name)
        _refuse_session_name(name)
        if name in ("awrite", "aread"):
            async def call_async(*args, **kwargs):
                db = await stores._aacquire(app_id)
                try:
                    return await getattr(db, name)(*args, **kwargs)
                finally:
                    stores._release(app_id)
            return call_async
        if not callable(getattr(Database, name, None)):
            with stores._using(app_id) as db:
                return getattr(db, name)
        write = name == "write" or _kind(name) == "write"

        def call(*args, **kwargs):
            with stores._using(app_id, write=write) as db:
                return getattr(db, name)(*args, **kwargs)
        return call


class _Scoped:
    """`SessionStores.scope(app_id)`: through its `sessions` proxy, lists, searches and id lookups as one App (or, for
    "", the owner) may see them; everything else as `SessionStores`. A session method asked of it directly is
    refused."""

    def __init__(self, stores: SessionStores, app_id: str):
        self._stores, self.app_id = stores, app_id
        self.sessions = _RoutedSessions(self._session_route)

    def _session_route(self, name: str) -> Callable[..., Any]:
        method = self._stores._session_route(name)
        return functools.partial(method, with_app=self.app_id) if name in _SCOPED else method

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        _refuse_session_name(name)
        return getattr(self._stores, name)


def scoped(db, app_id: str):
    """`db` as App `app_id` (or, for "", the owner) may see it. A lone Database has no App stores: it is returned."""
    scope = getattr(db, "scope", None)
    return scope(app_id) if scope is not None else db


def _reap(ref: weakref.ref, stop: threading.Event, every: float) -> None:
    while not stop.wait(every):
        stores = ref()
        if stores is None:
            return
        stores.close_idle()
        del stores


class SessionStores:
    """The main Database plus one lazily opened store per App, behind the Database interface.

    Session calls route by session id through an in-memory index of App sessions (id -> App, owner, kind, status),
    read from the App stores at startup (one that can't be read then is read later, `unread`) and kept current by
    `insert_session`, `update_session`, `delete_session` and `adopt_unnamed_run`.
    Ids not in the index belong to Web's store (`self.web`; the main store until `migrate_web_store` has moved the
    owner's and members' sessions there), which is not indexed: it is open for the daemon's life. The index never
    runs ahead of what has committed: a new session routes to its App from the insert on (so the transaction creating
    it can use it) but counts nowhere until it commits, and is dropped if it rolls back; owner, kind and status
    change, and a deleted session leaves, only once the transaction that did it commits. Inside an App store's
    transaction the main store may be called
    (its writer is waited for), never the reverse and never another App's store, so two writers can never wait on
    each other: such a write raises instead of deadlocking.

    Lists and searches (list_sessions, search_events, pending_approvals) read Web's store (unless narrowed to an
    App), plus the App stores named by `app_id` (a filter on one App) or `with_app` (an App's own view); never every
    App's, so nothing the owner or a member asks for reads an App store (#330 decision 3). `find_session_ids` reads
    only the index for App sessions; it reaches every App unless `with_app` narrows it, since the daemon resolves its
    own full ids with it. The daemon's sweeps (sessions_with_status, sessions_with_run_flag, count_sessions) cover
    every store. Group, job and chat lists, the metrics and the smart-review stats read Web's store only:
    App sessions are counted in `app_metadata` instead, and in total by status from the index (`app_session_counts`).
    """

    def __init__(self, main: Database, apps_dir: Path, idle_seconds: float = APP_STORE_IDLE_SECONDS):
        self.main = main
        self.apps_dir = Path(apps_dir)
        self.idle_seconds = idle_seconds
        self.aio = _ThreadAio(self, refuse_sessions=True)
        self.sessions = _RoutedSessions(self._session_route)
        self._lock = threading.RLock()
        self._open: dict[str, _OpenStore] = {}
        self._proxies: dict[str, _AppStore] = {}
        self._sessions: dict[str, dict] = {}
        self._approvals: dict[str, str] = {}   # approval id -> App
        self._tokens: dict[str, str] = {}      # approval link digest -> App
        # Apps whose store and folder are gone, or are being removed (`mark_app_erasing`): never reopened
        self._erased: set[str] = set(main.apps.apps_erasing())
        self._gone: set[str] = set()         # App sessions erased since startup: writes about them are refused
        # Each App whose store was looked at, with the file that it was (`_file_id`), or None: it has no store and no files
        # either. Unless the App is in `_unread`, all its sessions are in the index.
        self._known: dict[str, tuple[int, ...] | None] = {}
        self._unread: dict[str, StoreUnread] = {}   # why the last look into an App's store failed
        self._looking: dict[str, threading.Lock] = {}
        self.read_late: set[str] = set()     # Apps with sessions that were read after the startup: `Manager` resumes those
        self._started = False
        self._closed = False
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None
        self.web: Database = main  # until the sessions are in Web's store (`migrate_web_store`)
        # {key id: logged requests} for the key listing; the Manager installs its module host's (#992).
        self.key_request_counts: Callable[[list[str]], dict[str, int]] = lambda key_ids: {}
        self.migrate_app_sessions()
        self.web = self.migrate_web_store()
        self._web_file = _file_id(self.store_path(WEB_APP_ID)) if self.web is not self.main else None
        self._load_index()
        self.migrate_app_files()
        self._started = True

    # stores -----------------------------------------------------------------------------------------------------------
    def _open_store(self, app_id: str) -> Database:
        """Open App `app_id`'s store (or Web's), and make it only where none is known to have been. Its main-store core
        stores (`_STORE_HOME`: credentials, accounts, apps, usage) are the main store's (#992): the App registry, its
        per-App records, the usage log and the household live there, so no route to this Database (`for_app`, `for_session` or a raw `db.<store>`) reaches
        its own empty copy."""
        had_one = self.main.get_meta(WEB_STORE_META) if app_id == WEB_APP_ID else self._known.get(app_id)
        db = Database(self.store_path(app_id), must_exist=bool(had_one))
        for name, home in _STORE_HOME.items():
            if home == "main":
                setattr(db, name, getattr(self.main, name))
        return db

    def store_path(self, app_id: str) -> Path:
        if not _APP_ID.fullmatch(app_id or ""):
            raise ValueError(f"not an App id: {app_id!r}")
        return self.apps_dir / app_id / APP_STORE_FILE

    def open_apps(self) -> list[str]:
        with self._lock:
            return sorted(self._open)

    def _acquire(self, app_id: str) -> Database:
        if unread := self.unread(app_id):
            raise StoreUnread(f"the store of App {app_id} can't be used: {unread}", unread.missing)
        try:
            return self._hold(app_id)
        except sqlite3.OperationalError as e:       # it can have gone away since that look
            if unread := self.unread(app_id):
                raise StoreUnread(f"the store of App {app_id} can't be used: {unread}", unread.missing) from e
            raise

    def _hold(self, app_id: str) -> Database:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            if app_id in self._erased:
                raise sqlite3.ProgrammingError(f"App {app_id}'s store was erased")
            entry = self._open.get(app_id)
            if entry is None:
                entry = self._open[app_id] = _OpenStore(self._open_store(app_id))
                if not self._known.get(app_id):     # a new store; what was read before stays what counts
                    self._known[app_id] = _file_id(self.store_path(app_id))
                self._start_reaper()
            entry.users += 1
            entry.last_used = time.monotonic()
            return entry.db

    def stores_due(self) -> set[str]:
        """The Apps, Web too, that have a folder, sessions, or a store that was looked at since the start. Not each of them has a
        store: `unread` says whether one is missing. OSError when the Apps' folder can't be listed."""
        apps = {f.name for f in self.apps_dir.iterdir() if _APP_ID.fullmatch(f.name)} if self.apps_dir.is_dir() else set()
        with self._lock:
            apps.update(e["app_id"] for e in self._sessions.values())
            apps.update(app_id for app_id, file in self._known.items() if file)
        return apps if self.web is self.main else apps | {WEB_APP_ID}

    def copy_store(self, app_id: str, dest: Path) -> bool:
        """Copy App `app_id`'s store (or Web's) to `dest`. False when the App has none. StoreUnread when one is missing, was
        exchanged, can't be read or is damaged; any other error is one of writing the copy."""
        if why := self.unread(app_id, again=True):
            raise why
        with self._lock:
            entry = self._open.get(app_id)
            if entry is not None:
                entry.users += 1
            seen = (self._known.get(app_id) or ())[:2]
        path = self.store_path(app_id)
        try:
            if entry is not None:
                entry.db.copy_to(dest)
            elif app_id == WEB_APP_ID and self.web is not self.main:
                self.web.copy_to(dest)
            elif seen or is_there(path):
                self._copy_closed(path, seen, dest)
            else:
                return False
        except NoCopy as e:
            raise StoreUnread(str(e)) from e
        finally:
            if entry is not None:
                self._release(app_id)
        return True

    @staticmethod
    def _copy_closed(path: Path, seen: tuple[int, ...], dest: Path) -> None:
        """Copy the store at `path`, which the server does not have open, and leave it and the files beside it as they are."""
        try:
            with closing(open_existing(path, timeout=APP_READ_SECONDS)) as conn:
                if seen and (_file_id(path) or ())[:2] != seen:     # no -wal file has been read yet
                    raise NoCopy(f"{path} was exchanged while it was opened")
                try:
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                    write_copy(dest, conn.backup)
                finally:
                    keep_wal(conn, path)
        except sqlite3.Error as e:
            if is_there(dest):      # the copy was begun
                raise
            raise NoCopy(f"{path} can't be read: {type(e).__name__}: {e}") from e

    def make_store(self, app_id: str) -> None:
        """App `app_id`'s store, before any of its files (`_read_store`)."""
        self._acquire(app_id)
        self._release(app_id)

    async def _aacquire(self, app_id: str) -> Database:
        with self._lock:
            entry = self._open.get(app_id)
            if entry is not None and not self._closed:
                entry.users += 1
                entry.last_used = time.monotonic()
                return entry.db
        return await asyncio.to_thread(self._acquire, app_id)  # opening runs the migrations: off the loop

    def _release(self, app_id: str) -> None:
        with self._lock:
            entry = self._open.get(app_id)
            if entry is not None:
                entry.users -= 1
                entry.last_used = time.monotonic()

    @contextmanager
    def _using(self, app_id: str, write: bool = False):
        db = self._acquire(app_id)
        try:
            if write:
                here = self._writer_here()
                if here is not None and here is not db:
                    raise RuntimeError(f"a write to App {app_id}'s store from another store's transaction: run the "
                                       "transaction on the session's own store (db.for_session(sid).write)")
            yield db
        finally:
            self._release(app_id)

    def _call(self, app_id: str, name: str, /, *args, **kwargs):
        """SessionStore method `name` on App `app_id`'s store, held for the call (as a write for a writing one)."""
        with self._using(app_id, write=_session_kind(name) == "write") as db:
            return getattr(db.sessions, name)(*args, **kwargs)

    def _writer_here(self) -> Database | None:
        """The store whose writer thread this is, if any."""
        if self.main._on_writer():
            return self.main
        if self.web._on_writer():
            return self.web
        with self._lock:
            entries = list(self._open.values())
        return next((e.db for e in entries if e.db._on_writer()), None)

    def _start_reaper(self) -> None:
        if self._reaper is None and self.idle_seconds > 0:
            every = max(0.05, min(60.0, self.idle_seconds / 4))
            self._reaper = threading.Thread(target=_reap, args=(weakref.ref(self), self._stop, every),
                                            name="harness-app-stores", daemon=True)
            self._reaper.start()

    def close_idle(self, now: float | None = None) -> list[str]:
        """Close every App store unused for `idle_seconds`; returns their App ids."""
        now = time.monotonic() if now is None else now
        with self._lock:
            # One that was exchanged stays open, so that this can still be told, and so does one whose file is gone.
            idle = [a for a, e in self._open.items() if e.users == 0 and now - e.last_used >= self.idle_seconds
                    and (file := _file_id(self.store_path(a))) and self._same(a, file)]
            closing = [(a, self._open.pop(a).db) for a in idle]
            for app_id in idle:     # until it is closed, only its place on the disk tells it from another
                self._known[app_id] = (self._known.get(app_id) or ())[:2]
        for app_id, db in closing:
            db.close()  # the writer finishes what is queued, then stops
            with self._lock:    # the server's own last writes don't make it another file
                seen, after = self._known.get(app_id), _file_id(self.store_path(app_id))
                if seen and after and seen[:2] == after[:2]:
                    self._known[app_id] = after
        return idle

    def close(self) -> None:
        with self._lock:
            self._closed = True
            closing = [e.db for e in self._open.values()]
            self._open.clear()
        self._stop.set()
        for db in closing:
            db.close()
        if self.web is not self.main:
            self.web.close()
        self.main.close()

    # routing ----------------------------------------------------------------------------------------------------------
    def for_app(self, app_id: str):
        """App `app_id`'s store (created on first use), or Web's for "" or `WEB_APP_ID` (owner and member sessions)."""
        if not app_id or app_id == WEB_APP_ID:
            return self.web
        with self._lock:
            proxy = self._proxies.get(app_id)
            if proxy is None:
                self.store_path(app_id)  # refuses a malformed id
                proxy = self._proxies[app_id] = _AppStore(self, app_id)
            return proxy

    def for_session(self, sid: str):
        """The store that holds session `sid`: its App's, or Web's for any other id."""
        with self._lock:
            entry = self._sessions.get(sid)
        return self.for_app(entry["app_id"]) if entry else self.web

    def scope(self, app_id: str) -> _Scoped:
        """Lists, searches and id lookups as App `app_id` sees them: its own store, plus Web's unless the query is
        narrowed to an App; "" for the owner's and members' view, Web's store alone."""
        return _Scoped(self, app_id)

    def app_of(self, sid: str) -> str:
        with self._lock:
            entry = self._sessions.get(sid)
        return entry["app_id"] if entry else ""

    def whose(self, sid: str) -> dict | None:
        """Session `sid`'s row, or only what the index has of it while its App's store can't be read."""
        with self._lock:
            entry = dict(self._sessions.get(sid) or {})
        if entry and self.unread(entry["app_id"]):
            return {"id": sid, **entry}
        return self.sessions.get_session(sid)

    def core_store(self, name: str):
        """Core store `name` as every wrapper hands it out: the main store's. A store whose rows are routed per session
        is refused here (the main store's `sessions` would miss every App's and, after the move, Web's): each wrapper
        defines its own routing proxy for it (`sessions`), so a wrapper that lacks one fails instead of misrouting."""
        if _STORE_HOME[name] is None:
            raise AttributeError(f"SessionStores routes each session to its own store: use this wrapper's own "
                                 f"`{name}` routing proxy, or for_session(sid) or for_app(app_id), not a `{name}` "
                                 "store")
        return getattr(self.main, name)

    def _session_route(self, name: str) -> Callable[..., Any]:
        """SessionStore method `name` as `self.sessions` runs it: SessionStores' own (they keep the index current, or
        read several stores), by session id, or on Web's store, which holds every session not routed to an App (the
        main store holds none once they have moved there)."""
        if name in _OWN_SESSION_METHODS:
            return getattr(self, name)
        if name in _BY_SESSION:
            def by_session(sid, *args, **kwargs):
                if name in _SESSION_WRITES:
                    self._refuse_erased(sid)
                return getattr(self.for_session(sid).sessions, name)(sid, *args, **kwargs)
            return by_session
        if name in _APP_ROWS:
            raise AttributeError(f"{name} reads or writes one App's own rows: call it on for_app(app_id).sessions")
        return getattr(self.web.sessions, name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        if name in _STORE_HOME:
            return self.core_store(name)
        _refuse_session_name(name)
        return getattr(self.main, name)

    def _refuse_erased(self, sid: str) -> None:
        """Refuse a write about an erased App session: nothing of it may be written again, least of all into the
        main store, where its id now routes."""
        with self._lock:
            if sid in self._gone:
                raise sqlite3.ProgrammingError(f"session {sid} was erased")

    def _indexed(self, pred) -> list[tuple[str, dict]]:
        with self._lock:
            return [(sid, e) for sid, e in self._sessions.items() if e["committed"] and pred(e)]

    def _apps(self, pred=lambda e: True) -> list[str]:
        """The Apps with a session matching `pred`, but none whose store went missing: it must not fail everybody's list."""
        return [a for a in sorted({e["app_id"] for _, e in self._indexed(pred)}) if not self.unread(a)]

    @staticmethod
    def _reads_web(app_id: str | None) -> bool:
        """Whether a query reads Web's store: not when it is narrowed to an App, whose sessions Web's store never
        holds (so an App's own queries never reach it)."""
        return not app_id

    def _reach(self, app_id: str | None, with_app: str | None, pred=lambda e: True) -> list[str]:
        """The App stores a list or search reads besides the main store, among those the index says hold a match:
        `app_id`'s and `with_app`'s, or every App's for `with_app=EVERY_APP`."""
        if with_app == EVERY_APP:
            return self._apps(pred)
        wanted = {a for a in (app_id, with_app) if a}
        return self._apps(lambda e: e["app_id"] in wanted and pred(e)) if wanted else []

    # transactions -----------------------------------------------------------------------------------------------------
    def in_transaction(self) -> bool:
        db = self._writer_here()
        return db is not None and db.in_transaction()

    def after_commit(self, callback) -> None:
        (self._writer_here() or self.main).after_commit(callback)

    # sessions ---------------------------------------------------------------------------------------------------------
    def insert_session(self, s: dict) -> None:
        sid, app_id = s["id"], s.get("app_id") or ""
        with self._lock:
            taken = sid in self._sessions
            if app_id and not taken:  # routes the id from here on, counts once committed
                self._sessions[sid] = {k: s.get(k) or "" for k in _INDEXED} | {"app_id": app_id, "seq": 0,
                                                                                "committed": False}
        if taken or (app_id and self.web.sessions.get_session(sid) is not None):
            if app_id and not taken:
                self._forget(sid)
            raise sqlite3.IntegrityError(f"session id {sid} is already in use")
        if not app_id:
            return self.web.sessions.insert_session(s)

        def insert(db: Database) -> None:
            db.after_rollback(lambda: self._forget(sid))
            db.sessions.insert_session(s)
            self._stage(db, sid)
        try:
            with self._using(app_id, write=True) as db:
                db.write(insert, db)
        except BaseException:
            self._forget(sid)
            raise

    def update_session(self, sid: str, **fields) -> None:
        self._refuse_erased(sid)
        app_id = self.app_of(sid)
        if not app_id:
            return self.web.sessions.update_session(sid, **fields)

        def update(db: Database) -> None:
            db.sessions.update_session(sid, **fields)
            if any(k in fields for k in _INDEXED):
                self._stage(db, sid)
            if fields.get("status") == "failed":
                reason = str(fields.get("stop_reason") or "")
                db.after_commit(lambda: self._record_error(app_id, reason))
        with self._using(app_id, write=True) as db:
            db.write(update, db)

    def adopt_unnamed_run(self, sid: str) -> bool:
        """SessionStore's, which may put the session back to `queued`: the index follows."""
        self._refuse_erased(sid)
        app_id = self.app_of(sid)
        if not app_id:
            return self.web.sessions.adopt_unnamed_run(sid)

        def adopt(db: Database) -> bool:
            adopted = db.sessions.adopt_unnamed_run(sid)
            if adopted:
                self._stage(db, sid)
            return adopted
        with self._using(app_id, write=True) as db:
            return db.write(adopt, db)

    def _record_error(self, app_id: str, reason: str) -> None:
        """Count a failed session of App `app_id` in the main store, with the kind of error: its stop reason up to the
        first colon, where details that could hold the App's data begin."""
        key, kind = _APP_ERROR + app_id, reason.split(":", 1)[0].strip()[:80] or "failed"

        def bump() -> None:
            old = json.loads(self.main.get_meta(key) or "{}")
            self.main.set_meta(key, json.dumps({"errors": int(old.get("errors") or 0) + 1, "last_error": kind,
                                                "last_error_at": time.time()}))
        try:
            self.main.write(bump)
        except Exception:  # noqa: BLE001 - metadata only: the session's own write has committed
            log.exception("could not count a failed session of App %s", app_id)

    # owner metadata ---------------------------------------------------------------------------------------------------
    def app_metadata(self, app_id: str) -> dict:
        """What the owner may know about App `app_id`'s store (#330 decision 3): its sessions counted by status (from
        the index), its usage and its failed sessions (from the main store). Reads nothing in the App's store."""
        sessions: dict[str, int] = {}
        for _, e in self._indexed(lambda e: e["app_id"] == app_id):
            sessions[e["status"]] = sessions.get(e["status"], 0) + 1
        error = json.loads(self.main.get_meta(_APP_ERROR + app_id) or "{}")
        return {"sessions": sessions, "usage": self.main.usage.app_usage(app_id),
                "errors": int(error.get("errors") or 0), "last_error": error.get("last_error") or "",
                "last_error_at": error.get("last_error_at")}

    def app_session_counts(self) -> dict[str, int]:
        """Every App's sessions counted by status, from the index: totals only, with no App named, and nothing read
        from an App store. `/metrics` exports them, since `harness_sessions` counts Web's store alone (#731)."""
        counts: dict[str, int] = {}
        for _, e in self._indexed(lambda e: True):
            counts[e["status"]] = counts.get(e["status"], 0) + 1
        return counts

    def listed_api_keys(self) -> list[dict]:
        """The key list (Settings → Apps), each App's and device's with its request count and its store's metadata:
        `CredentialStore.list_api_keys` with what only SessionStores can add."""
        return [self._with_store(k) for k in self._with_requests(self.main.credentials.list_api_keys())]

    def listed_api_key(self, kid: str) -> dict | None:
        """Key `kid` as `listed_api_keys` lists it, read alone (#669)."""
        key = self.main.credentials.get_api_key_listing(kid)
        return self._with_store(self._with_requests([key])[0]) if key else None

    def restore_listed_api_key(self, kid: str) -> tuple[dict, str] | None:
        """`CredentialStore.restore_api_key`, its row with the request count (and, as always, no store metadata)."""
        restored = self.main.credentials.restore_api_key(kid)
        if restored is None:
            return None
        row, key = restored
        return (self._with_requests([row])[0] if row else row), key

    def _with_requests(self, rows: list[dict]) -> list[dict]:
        """Each listed key's `requests`: its logged requests, from the module that logs them (0 when none does)."""
        counts = self.key_request_counts([k["id"] for k in rows])
        for k in rows:
            k["requests"] = counts.get(k["id"], 0)
        return rows

    def _with_store(self, k: dict) -> dict:
        if k.get("kind") not in ("owner", "web") and not k.get("erased_at"):
            k["store"] = self.app_metadata(k["id"])
        return k

    def delete_session(self, sid: str) -> None:
        app_id = self.app_of(sid)
        if not app_id:
            return self.web.sessions.delete_session(sid)

        def delete(db: Database) -> None:
            approvals = db.conn.execute("SELECT id, token FROM approvals WHERE session_id = ?", (sid,)).fetchall()
            db.sessions.delete_session(sid)

            def forget() -> None:
                self._forget(sid, committed=True)
                with self._lock:
                    self._gone.add(sid)
                for a in approvals:
                    self._forget_approval(a["id"], a["token"])
            db.after_commit(forget)
        with self._using(app_id, write=True) as db:
            db.write(delete, db)

    def app_session_ids(self, app_id: str) -> list[str]:
        """App `app_id`'s sessions, from the index."""
        return [sid for sid, _ in self._indexed(lambda e: e["app_id"] == app_id)]

    def indexed_apps(self) -> list[str]:
        """The Apps that have sessions, from the index."""
        return self._apps()

    def only_removal_left(self, app_id: str) -> bool:
        """Whether `drop_app` has begun with App `app_id`, now or before a restart: only the removal of its folder can be
        left of its erase, and its store tells nothing any more."""
        with self._lock:
            return app_id in self._erased

    def sessions_to_erase(self, app_id: str) -> int:
        """How many sessions App `app_id` has, or had when `drop_app` began with it."""
        if self.only_removal_left(app_id):
            return self.main.apps.apps_erasing().get(app_id, 0)
        return len(self.app_session_ids(app_id))

    def drop_app(self, app_id: str) -> None:
        """Erase App `app_id`'s store and folder: every session it holds and their files. Stop its sessions first;
        the store is closed under any call still using it. It is never reopened: a later call about it raises.
        OSError when something stays; a repeat, also after a restart, goes on with what is left.
        Web's store is never erased: it holds the owner's and members' sessions."""
        if app_id == WEB_APP_ID:
            raise ValueError("Stables' store is never erased")
        folder = self.store_path(app_id).parent
        if lost := lost_link(self.apps_dir):     # the App's folder looks missing then
            raise OSError(f"the folder of all Apps leads to {lost}, where nothing is")
        self.main.apps.mark_app_erasing(app_id, len(self.app_session_ids(app_id)))
        with self._lock:
            self._erased.add(app_id)
            entry = self._open.pop(app_id, None)
            self._proxies.pop(app_id, None)
            for sid in [s for s, e in self._sessions.items() if e["app_id"] == app_id]:
                del self._sessions[sid]
                self._gone.add(sid)
            for aid in [a for a, owner in self._approvals.items() if owner == app_id]:
                del self._approvals[aid]
            for token in [t for t, owner in self._tokens.items() if owner == app_id]:
                del self._tokens[token]
        if entry is not None:
            entry.db.close()
        remove_tree(folder)
        log.info("erased the store and folder of App %s", app_id)

    def _stage(self, db: Database, sid: str) -> None:
        """In `db`'s transaction: once it commits, the index holds the session's row as this transaction left it.
        A transaction that ran later wins, whichever of their callbacks runs first."""
        row, seq = db.sessions.get_session(sid) or {}, next(_SEQ)

        def apply() -> None:
            with self._lock:
                entry = self._sessions.get(sid)
                if entry is None:  # deleted meanwhile
                    return
                if seq > entry["seq"]:
                    entry.update({k: row.get(k) or "" for k in _INDEXED if k != "app_id"}, seq=seq)
                entry["committed"] = True
        db.after_commit(apply)

    def _forget(self, sid: str, committed: bool = False) -> None:
        """Drop `sid` from the index: a session deleted (`committed`), or one whose insert did not commit."""
        with self._lock:
            entry = self._sessions.get(sid)
            if entry is not None and (committed or not entry["committed"]):
                del self._sessions[sid]

    def find_session_ids(self, prefix: str, user_id: str | None = None, app_id: str | None = None,
                         kind: str | None = None, with_app: str | None = EVERY_APP) -> list[str]:
        ids = self.web.sessions.find_session_ids(prefix, user_id=user_id, kind=kind) if self._reads_web(app_id) else []
        apps = set(self._reach(app_id, with_app))
        like = _like(prefix)
        return ids + [sid for sid, _ in self._indexed(
            lambda e: e["app_id"] in apps and (app_id is None or e["app_id"] == app_id)
            and (user_id is None or e["owner_id"] == user_id) and (kind is None or e["kind"] == kind))
            if like.fullmatch(sid)]

    def sessions_with_status(self, *statuses: str, user_id: str | None = None) -> list[dict]:
        rows = self.web.sessions.sessions_with_status(*statuses, user_id=user_id)
        apps = self._apps(lambda e: e["status"] in statuses and (user_id is None or e["owner_id"] == user_id))
        if not apps:
            return rows
        for app_id in apps:
            rows += self._call(app_id, "sessions_with_status", *statuses, user_id=user_id)
        return sorted(rows, key=lambda r: r["updated_at"])

    def sessions_with_run_flag(self, flag: str) -> list[dict]:
        rows = self.web.sessions.sessions_with_run_flag(flag)
        apps = self._apps()
        if not apps:
            return rows
        for app_id in apps:
            rows += self._call(app_id, "sessions_with_run_flag", flag)
        return sorted(rows, key=lambda r: r["updated_at"])

    def close_left_app_tool_calls(self, app_id: str = "", working: Iterable[str] = ()) -> None:
        """Close the App calls that nobody waits for (`_close_left_calls`), in every store or in App `app_id`'s. A store
        that can't be written keeps them until the next start, and holds up nothing else."""
        working = tuple(working)
        for one in [app_id] if app_id else [WEB_APP_ID, *self._apps()]:
            store = self.for_app(one)
            try:
                store.write(lambda store=store: _close_left_calls(store.conn, working))
            except (sqlite3.Error, StoreUnread):
                log.warning("could not close the calls that earlier runs of App %s left open", one, exc_info=True)

    def count_sessions(self, user_id: str, *statuses: str, holding: bool = False) -> int:
        """From the index for App sessions; `holding` (the sessions that hold a place) needs their rows, so it counts
        as `count_stored_sessions` does."""
        if holding:
            return self.count_stored_sessions(user_id, *statuses, holding=True)
        return self.web.sessions.count_sessions(user_id, *statuses) + len(
            self._indexed(lambda e: e["owner_id"] == user_id and e["status"] in statuses))

    def count_app_sessions(self, app_id: str, *statuses: str, holding: bool = False) -> int:
        if holding:
            return self.count_stored_app_sessions(app_id, *statuses, holding=True)
        return len(self._indexed(lambda e: e["app_id"] == app_id and e["status"] in statuses))

    def count_stored_sessions(self, user_id: str, *statuses: str, holding: bool = False) -> int:
        """`count_sessions` from the rows of each store that may hold one, not from the index, which takes a commit
        only once its callbacks run: what admission caps count (#524). Inside a write, its store's own rows."""
        apps = self._stores_with(lambda e: e["owner_id"] == user_id and (e["status"] in statuses
                                                                            or e["status"] not in _ENDED))
        return self.web.sessions.count_sessions(user_id, *statuses, holding=holding) + sum(
            self._call(app_id, "count_sessions", user_id, *statuses, holding=holding) for app_id in apps)

    def count_stored_app_sessions(self, app_id: str, *statuses: str, holding: bool = False) -> int:
        """`count_app_sessions` from App `app_id`'s own store, as `count_stored_sessions`; 0 without one."""
        if not self._stores_with(lambda e: e["app_id"] == app_id):
            return 0
        return self._call(app_id, "count_app_sessions", app_id, *statuses, holding=holding)

    def _stores_with(self, pred) -> list[str]:
        """The Apps whose stores hold a session matching `pred`, including one whose insert has not committed yet."""
        with self._lock:
            apps = sorted({e["app_id"] for e in self._sessions.values() if pred(e)})
        return [a for a in apps if not self.unread(a)]

    def list_sessions(self, limit: int = 50, owner_id: str | None = None, kind: str = "agent",
                      with_app: str | None = None, *, before: tuple[float, str] | None = None,
                      target: str | None = None, include_active: bool = False) -> list[dict]:
        return self.session_page(limit, owner_id, kind, with_app, before=before, target=target,
                                 include_active=include_active)[0]

    def session_page(self, limit: int = 50, owner_id: str | None = None, kind: str = "agent",
                     with_app: str | None = None, *, before: tuple[float, str] | None = None,
                     target: str | None = None,
                     include_active: bool = False) -> tuple[list[dict], tuple[float, str] | None]:
        """`SessionStore.session_page` across Web's store and the App stores the scope reaches: one page of the newest
        rows of them all, and the active ones of each (#663)."""
        apps = self._reach(None, with_app, lambda e: e["kind"] == kind
                           and (owner_id is None or e["owner_id"] == owner_id))
        if not apps:
            return self.web.sessions.session_page(limit, owner_id, kind, before=before, target=target,
                                         include_active=include_active)
        pages, active, more = [], [], False
        for store in (self.web, *(self.for_app(a) for a in apps)):
            rows, cursor = store.sessions.session_page(limit, owner_id, kind, before=before, target=target)
            pages += rows
            more = more or cursor is not None
            if include_active:
                active += store.sessions.active_sessions(owner_id, kind, target)
        merged = merge_newest_first(pages)
        page = merged[:limit]
        more = more or len(merged) > limit
        cursor = (page[-1]["created_at"], page[-1]["id"]) if more and page else None
        return merge_newest_first(page, active), cursor

    def search_events(self, fts_query: str, exclude: str = "", max_rows: int = 600, user_id: str | None = None,
                      app_id: str | None = None, session_kind: str | None = "agent",
                      with_app: str | None = None) -> list[dict]:
        rows = self.web.sessions.search_events(fts_query, exclude, max_rows, user_id=user_id,
                                      session_kind=session_kind) if self._reads_web(app_id) else []
        apps = self._reach(app_id, with_app, lambda e: (app_id is None or e["app_id"] == app_id)
                           and (user_id is None or e["owner_id"] == user_id)
                           and (session_kind is None or e["kind"] == session_kind))
        if not apps:
            return rows
        for app in apps:
            rows += self._call(app, "search_events", fts_query, exclude, max_rows, user_id=user_id, app_id=app_id,
                               session_kind=session_kind)
        return sorted(rows, key=lambda r: r["rank"])[:max_rows]

    # approvals --------------------------------------------------------------------------------------------------------
    def insert_approval(self, a: dict) -> None:
        self._refuse_erased(a["session_id"])
        app_id = self.app_of(a["session_id"])
        if not app_id:
            return self.web.sessions.insert_approval(a)
        def insert(db: Database) -> None:
            db.sessions.insert_approval(a)  # with no link: an App decides its own approvals
            with self._lock:  # routes from here on, like a new session's id; dropped if the insert rolls back
                self._approvals[a["id"]] = app_id
            db.after_rollback(lambda: self._forget_approval(a["id"], None))
        with self._using(app_id, write=True) as db:
            db.write(insert, db)

    def _forget_approval(self, aid: str, token: str | None) -> None:
        with self._lock:
            self._approvals.pop(aid, None)
            self._tokens.pop(token, None)

    def insert_smart_review(self, rid: str, sid: str, approval_id: str, record: dict) -> None:
        return self.for_session(sid).sessions.insert_smart_review(rid, sid, approval_id, record)

    def get_approval(self, aid: str) -> dict | None:
        with self._lock:
            app_id = self._approvals.get(aid)
        return self._call(app_id, "get_approval", aid) if app_id else self.web.sessions.get_approval(aid)

    def approval_by_token(self, token: str) -> dict | None:
        digest = approval_link_digest(token)
        with self._lock:
            app_id = self._tokens.get(digest) if digest else None
        return self._call(app_id, "approval_by_token", token) if app_id else self.web.sessions.approval_by_token(token)

    def issue_approval_link(self, aid: str, may_approve: bool = True) -> str | None:
        """Web's approvals only: an App's approval gets no one-tap link (an App decides its own approvals)."""
        with self._lock:
            app_id = self._approvals.get(aid)
        return None if app_id else self.web.sessions.issue_approval_link(aid, may_approve)

    def decide_approval(self, aid: str, status: str, note: str = "") -> bool:
        with self._lock:
            app_id = self._approvals.get(aid)
        return self._call(app_id, "decide_approval", aid, status, note) if app_id else \
            self.web.sessions.decide_approval(aid, status, note)

    def pending_approvals(self, sid: str | None = None, user_id: str | None = None,
                          with_app: str | None = None) -> list[dict]:
        if sid:
            return self.for_session(sid).sessions.pending_approvals(sid, user_id=user_id)
        rows = self.web.sessions.pending_approvals(user_id=user_id)
        apps = self._reach(None, with_app, lambda e: e["status"] not in _ENDED
                           and (user_id is None or e["owner_id"] == user_id))
        if not apps:
            return rows
        for app_id in apps:
            rows += self._call(app_id, "pending_approvals", user_id=user_id)
        return sorted(rows, key=lambda r: r["created_at"])

    # startup ----------------------------------------------------------------------------------------------------------
    def _load_index(self) -> None:
        """Read every App store's session ids (and approval ids) without opening the stores."""
        self._known.clear()     # of an App whose sessions `migrate_app_sessions` has just moved, too
        self.unread_apps()

    def unread_apps(self) -> dict[str, StoreUnread]:
        """Why the sessions of an App aren't known, for each App with a folder or with sessions in the index where that is
        so. OSError when the Apps' folder can't be listed."""
        folders = [f.name for f in self.apps_dir.iterdir()] if self.apps_dir.is_dir() else []
        with self._lock:
            apps = {e["app_id"] for e in self._sessions.values()}
        apps.update(folders)
        return {a: why for a in sorted(apps) if (why := self.unread(a))}

    def unread(self, app_id: str, again: bool = False) -> StoreUnread | None:
        """Why the sessions of App `app_id` aren't known, None when they are, and for what is no App's id. A store that has
        not been read yet, or is another file now, is read now, one that could not be only `again`. One that was exchanged
        while the server had it open waits for the next start: it isn't read, and the old one stays open."""
        if app_id == WEB_APP_ID:
            return self._web_unread()
        if not _APP_ID.fullmatch(app_id) or self._is_known(app_id):
            return None
        if not again and (why := self._unread.get(app_id)):
            return why
        with self._looking.setdefault(app_id, threading.Lock()):
            if self._is_known(app_id):      # another thread's look
                return None
            path = self.store_path(app_id)
            before, now, wal = self._unread.get(app_id), _file_id(path), True
            with suppress(OSError):     # when it can't be told, it counts as there
                wal = is_there(Path(f"{path}-wal"))
            with self._lock:
                held = app_id in self._open
                another = now and self._known.get(app_id) and not self._same(app_id, now) and (wal or held)
            try:
                if another:
                    raise StoreUnread(f"{path} is another file, or was changed. {MOVED if held else CHANGED}", exchanged=True)
                self._known[app_id] = self._read_store(app_id)
            except (OSError, sqlite3.Error, StoreUnread) as e:
                why = self._unread[app_id] = e if isinstance(e, StoreUnread) else StoreUnread(
                    f"{path} can't be read: {type(e).__name__}: {e}")
                if not why.exchanged:       # (0,): whose the last writes beside a missing store are can't be told later
                    self._known[app_id] = now or self._known.get(app_id) or ((0,) if why.missing and wal else None)
                if str(before) != str(why):
                    log.warning("the sessions of App %s aren't known, so it can't be used, and nothing in its folder is taken for "
                                "left over: %s%s", app_id, readable(str(why)), "" if why.exchanged else f". {MOVED}" if held and
                                why.missing else f". End the program that has locked the store, give the server's user access, or "
                                f"{PUT_BACK}. The next cleanup reads it again, without a restart")
                return why
            if self._unread.pop(app_id, None):
                log.info("the store of App %s has been read now", app_id)
            return None

    def _web_unread(self) -> StoreUnread | None:
        """Why the owner's and members' sessions aren't known: their store is another file than the one that is open."""
        path, seen = self.store_path(WEB_APP_ID), self._web_file
        if self._closed or not seen or (now := _file_id(path)) and now[:2] == seen[:2]:
            self._unread.pop(WEB_APP_ID, None)
            return None
        why = StoreUnread(f"{path} is not the file any more that the server has open. {MOVED}", exchanged=True)
        before, self._unread[WEB_APP_ID] = self._unread.get(WEB_APP_ID), why
        if str(before) != str(why):
            log.warning("nothing in the owner's and members' workspaces is taken for left over, and what the server writes of their "
                        "sessions goes to the old store: %s", readable(str(why)))
        return why

    def _is_known(self, app_id: str) -> bool:
        with self._lock:
            if self._closed or app_id in self._erased:
                return True
            # One without a store is looked at each time: its folder can come later, for example with a disk.
            return bool(app_id not in self._unread and self._known.get(app_id) and (now := _file_id(self.store_path(app_id)))
                        and self._same(app_id, now))

    def _same(self, app_id: str, now: tuple[int, ...]) -> bool:
        """Whether App `app_id`'s store is still the file that was looked at. While it is open, the server itself writes to
        it, and no other file can get its place on the disk. False when nothing is known of it."""
        seen = self._known.get(app_id)
        if not seen:
            return False
        return seen[:2] == now[:2] if app_id in self._open else seen == now[:len(seen)]

    def _read_store(self, app_id: str) -> tuple[int, int, int, int] | None:
        """Read App `app_id`'s sessions and approvals into the index. Returns which file that was, None without a store.
        Files without one mean that it is missing (`make_store`), except in a folder that belongs to no App, or to one that
        was erased. A session that only an earlier file had stays in the index: what is left of it is no leftover."""
        path = self.store_path(app_id)
        if not is_there(path):
            key = self.main.credentials.get_api_key(app_id)
            lost = self._known.get(app_id) or (key and not key["erased_at"] and _has_files(path.parent))
            if not is_there(path):      # another request can have made it during the look
                if lost:
                    raise StoreUnread(f"{path} is missing", missing=True)
                return None
        if lost := lost_link(path):
            raise StoreUnread(f"{path} leads to {lost}, where nothing is")
        seen = _file_id(path)       # before it is read: one that comes during that counts as another
        conn = open_existing(path, timeout=APP_READ_SECONDS)
        conn.row_factory = sqlite3.Row
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            # Created but never migrated, or not to the end: `Database` goes on with that.
            if not version and (not tables or "sessions" in tables and not conn.execute(
                    "SELECT 1 FROM sessions LIMIT 1").fetchone()):
                return seen
            sessions = conn.execute("SELECT id, owner_id, kind, status FROM sessions").fetchall()
            approvals = conn.execute("SELECT id, token FROM approvals").fetchall()
        finally:
            keep_wal(conn, path)  # it may be a store that its open refuses
            conn.close()
        with self._lock:
            new = app_id in self._unread
            for r in sessions:
                row = {k: r[k] or "" for k in _INDEXED if k != "app_id"}
                entry = self._sessions.get(r["id"])
                if entry is None:
                    self._sessions[r["id"]] = {"app_id": app_id, **row, "seq": 0, "committed": True}
                    new = True
                # Of an open store, its own transactions keep the index right.
                elif entry["app_id"] == app_id and app_id not in self._open and any(entry[k] != row[k] for k in row):
                    entry.update(row)
                    new = True
            for r in approvals:
                self._approvals[r["id"]] = app_id
                if r["token"]:
                    # Below the digest migration a store holds each link as issued, whatever its shape.
                    digest = approval_link_digest(r["token"]) if version < LINK_DIGEST_VERSION else r["token"]
                    self._tokens[digest] = app_id
        if sessions and new and self._started:
            self.read_late.add(app_id)
        return seen

    def migrate_app_sessions(self) -> Path | None:
        """Move App sessions still in the main store (written before #330) into their Apps' stores, with everything
        tied to them, then delete them from the main store. Backs up the main store first. Idempotent: once moved
        there is nothing left to do, and a move cut short is redone (the copy overwrites, the delete repeats).
        Returns the backup path, or None when there was nothing to move."""
        rows = self.main.read(lambda: self.main.conn.execute(
            "SELECT id, app_id FROM sessions WHERE app_id != '' ORDER BY created_at").fetchall())
        by_app: dict[str, list[str]] = {}
        for r in rows:
            if _APP_ID.fullmatch(r["app_id"]):
                by_app.setdefault(r["app_id"], []).append(r["id"])
            else:
                log.warning("session %s has App id %r, which cannot name a store; left in the main store",
                            r["id"], r["app_id"])
        if not by_app:
            return None
        backup = Path(self.main.path).parent / "pre-migration" / \
            f"harness-app-stores-{time.strftime('%Y%m%dT%H%M%S')}.sqlite3"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup_sqlite(Path(self.main.path), backup)
        for app_id, sids in by_app.items():
            self._move(app_id, sids)
            log.info("moved %d session(s) of App %s into %s", len(sids), app_id, self.store_path(app_id))
        return backup

    def migrate_web_store(self) -> Database:
        """Move the sessions still in the main store (the owner's and members', #330 decision 4) into Web's store,
        with everything tied to them, and return the store that holds them from now on: Web's, or the main store when
        the move was a dry run (`HARNESS_WEB_STORE_MIGRATION=dry-run`) or was aborted.

        Backs up the main store first (`pre-migration/harness-web-store-<time>.sqlite3` next to it; never deleted
        here). The copy runs in one transaction on Web's store that compares its row counts, table by table, with the
        main store's and rolls back on any difference; only then does one transaction on the main store delete the
        sessions, register Web in the App registry and record the move (`web_store` meta). Idempotent: with nothing
        left in the main store a restart opens Web's store and writes nothing, and a move cut short is redone (the
        copy replaces what an earlier attempt left in Web's store). The search index is rebuilt in Web's store from
        the events. Session files stay where they are: the rows point at them."""
        main = self.main
        dry_run = os.environ.get(WEB_MIGRATION_ENV, "").strip().lower() in ("dry-run", "dry_run", "dryrun")
        migrated = bool(main.get_meta(WEB_STORE_META))
        if migrated and not self.store_path(WEB_APP_ID).is_file():
            raise StoreUnread(f"{self.store_path(WEB_APP_ID)} is missing, the store of the owner's and members' sessions. The "
                              "server doesn't start without it: with a new one, the cleanup would remove their workspaces as "
                              f"left over. So {PUT_BACK}. If it is lost for good, move what you still need out of the "
                              f"workspaces, move {_BESIDE} away, then make an empty file in its place", missing=True)
        sids = [r[0] for r in main.read(lambda: main.conn.execute(
            "SELECT id FROM sessions ORDER BY created_at").fetchall())]
        if not sids:
            if dry_run and not migrated:
                log.warning("Web store migration (dry run): no sessions to move; the main store stays in use")
                return main
            web = self._open_store(WEB_APP_ID)
            if not migrated or main.credentials.get_api_key(WEB_APP_ID) is None:
                main.write(self._record_web_store, {"sessions": 0, "backup": ""})
            return web
        before = main.read(_session_row_counts, main, sids)
        if dry_run:
            log.warning("Web store migration (dry run): would move %d session(s) into %s: %s; nothing changed",
                        len(sids), self.store_path(WEB_APP_ID), json.dumps(before, sort_keys=True))
            return self._open_store(WEB_APP_ID) if migrated else main
        backup = _unused(Path(main.path).parent / "pre-migration" /
                         f"harness-web-store-{time.strftime('%Y%m%dT%H%M%S')}.sqlite3")
        backup_sqlite(Path(main.path), backup)
        log.info("Web store migration: moving %d session(s) into %s: %s; main store backed up to %s", len(sids),
                 self.store_path(WEB_APP_ID), json.dumps(before, sort_keys=True), backup)
        web = self._open_store(WEB_APP_ID)
        try:
            self._copy_to_web(web, sids, before)

            def delete() -> None:
                _delete_session_rows(main.conn, sids)
                left = main.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
                if left:  # nothing else runs at startup: a session the copy missed
                    raise WebStoreMismatch(f"{left} session(s) still in the main store after the move")
                self._record_web_store({"sessions": len(sids), "backup": str(backup)})
            main.write(delete)
        except Exception:
            log.exception("Web store migration aborted: the sessions stay in the main store, which keeps serving "
                          "them (backup %s)", backup)
            web.close()
            return main
        index = web.read(lambda: web.conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0])
        log.info("Web store migration: moved %d session(s) into %s: %s, %d search index row(s) rebuilt", len(sids),
                 self.store_path(WEB_APP_ID), json.dumps(web.read(_session_row_counts, web, sids), sort_keys=True),
                 index)
        return web

    def _copy_to_web(self, web: Database, sids: list[str], before: dict[str, int]) -> None:
        """Copy sessions `sids` and their rows from the main store into Web's, in one transaction that rolls back
        unless Web's store then holds exactly the main store's rows for them (`before`)."""
        main = self.main

        def read() -> dict[str, tuple[list[str], list[tuple]]]:
            out = {}
            for table in ("sessions", *SESSION_TABLES):
                key, cols, rows = "id" if table == "sessions" else "session_id", None, []
                for part in _chunks(sids):
                    cur = main.conn.execute(f"SELECT * FROM {table} WHERE {key} IN ({_marks(part)})", part)
                    cols = [c[0] for c in cur.description]
                    rows += [tuple(r) for r in cur.fetchall()]
                out[table] = (cols or [], rows)
            return out
        data = main.read(read)

        def insert() -> None:
            _delete_session_rows(web.conn, sids)  # what an attempt cut short left behind
            for table, (cols, values) in data.items():
                if values:
                    web.conn.executemany(f"INSERT INTO {table} ({','.join(cols)}) "
                                         f"VALUES ({','.join('?' * len(cols))})", values)
            web.conn.execute("DELETE FROM meta WHERE key = 'search_index'")
            after = _session_row_counts(web, sids)
            if after != before:
                raise WebStoreMismatch(f"Web store row counts {after} differ from the main store's {before}")
        web.write(insert)
        web.sessions.build_search_index()  # the moved events, indexed in Web's store

    def _record_web_store(self, info: dict) -> None:
        """In a main-store transaction: register Web in the App registry and record that its store is in use."""
        self.main.credentials.ensure_web_app(WEB_APP_ID)
        self.main.set_meta(WEB_STORE_META, json.dumps({"migrated_at": time.time(), **info}))

    def migrate_app_files(self) -> list[Path]:
        """Move the files of App sessions made before they had their own folder (workspaces, checkpoints,
        transcripts) from the owner's folders into their App's, and point their stored workspace there. Backs up each
        App store it changes first (`<app folder>/pre-migration/`). Idempotent: what has moved is not found again,
        and a move cut short is finished (files first, then the stored paths). Returns the backups made."""
        data_dir = self.apps_dir.parent
        old_ws, old_ckpt, old_tr = data_dir / "workspaces", data_dir / "checkpoints", data_dir / "transcripts"
        by_app: dict[str, list[str]] = {}
        for sid, e in self._indexed(lambda e: True):
            by_app.setdefault(e["app_id"], []).append(sid)
        backups = []
        for app_id, sids in sorted(by_app.items()):
            root = self.store_path(app_id).parent
            try:
                stored = dict(self._raw_rows(app_id, "SELECT id, workspace FROM sessions"))
            except sqlite3.Error as e:      # the next start looks again
                log.warning("not looking for old files of App %s: %s: %s", app_id, type(e).__name__, e)
                continue
            moves = [(src, root / sub / src.name) for sid in sorted(sids) for sub, src in
                     (("workspaces", old_ws / sid), ("checkpoints", old_ckpt / sid),
                      ("transcripts", old_tr / f"{sid}.md")) if src.exists()]
            repoint = {sid: str(root / "workspaces" / sid) for sid in sids
                       if stored.get(sid) and _same_path(stored[sid], old_ws / sid)}
            if not moves and not repoint:
                continue
            backup = root / "pre-migration" / f"harness-app-files-{time.strftime('%Y%m%dT%H%M%S')}.sqlite3"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup_sqlite(self.store_path(app_id), backup)
            backups.append(backup)
            moved = 0
            for src, dest in moves:
                if dest.exists():
                    log.warning("not moving %s: %s already exists", src, dest)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
                moved += 1
            if repoint:
                with self._using(app_id, write=True) as db:
                    db.write(lambda db=db, repoint=repoint: db.conn.executemany("UPDATE sessions SET workspace = ? WHERE id = ?",
                                                               [(w, sid) for sid, w in repoint.items()]))
            log.info("moved %d file(s) of App %s's sessions into %s and repointed %d workspace(s); backup %s",
                     moved, app_id, root, len(repoint), backup)
        return backups

    def _raw_rows(self, app_id: str, sql: str) -> list[tuple]:
        """Rows read from App `app_id`'s store file without opening the store (no migrations, no writer)."""
        conn = open_existing(self.store_path(app_id))
        try:
            return [tuple(r) for r in conn.execute(sql).fetchall()]
        finally:
            keep_wal(conn, self.store_path(app_id))
            conn.close()

    def _move(self, app_id: str, sids: list[str]) -> None:
        main, marks = self.main, ",".join("?" * len(sids))

        def copy() -> dict[str, tuple[list[str], list[tuple]]]:
            out = {}
            for table in ("sessions", *SESSION_TABLES):
                key = "id" if table == "sessions" else "session_id"
                cur = main.conn.execute(f"SELECT * FROM {table} WHERE {key} IN ({marks})", sids)
                out[table] = ([c[0] for c in cur.description], [tuple(r) for r in cur.fetchall()])
            return out
        data = main.read(copy)

        with self._using(app_id, write=True) as db:
            def insert() -> None:
                for table, (cols, values) in data.items():
                    if values:
                        db.conn.executemany(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) "
                                            f"VALUES ({','.join('?' * len(cols))})", values)
                db.conn.execute("DELETE FROM meta WHERE key = 'search_index'")
            db.write(insert)
            db.sessions.build_search_index()  # the moved events, indexed in the App's store

        def delete() -> None:
            for table in (*SESSION_TABLES, "search_index"):
                main.conn.execute(f"DELETE FROM {table} WHERE session_id IN ({marks})", sids)
            main.conn.execute(f"DELETE FROM sessions WHERE id IN ({marks})", sids)
        main.write(delete)


# SessionStore methods that SessionStores defines itself: `sessions` runs these, not one store's.
_OWN_SESSION_METHODS = _SESSION_METHODS & frozenset(vars(SessionStores))
