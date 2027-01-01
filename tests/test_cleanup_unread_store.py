"""The clean-up removes a workspace as left over only where it knows the sessions. An App whose store could not be read keeps
its files until it can, and holds up nobody else."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

import pytest

from harness import app_stores, cli_domains, maintenance as maintenance_mod, sandbox as sandbox_mod
from harness.app_stores import APP_STORE_FILE, WEB_APP_ID
from harness.checkpointer import Checkpointer
from harness.config import BackupConfig
from harness.db import SCHEMA, Database
from harness.manager import Manager
from harness.runner import END_PENDING
from harness.sandbox import INSTALL_LABEL, install_identity
from harness.sqlite_backup import store_uri
from harness_modules.backup.service import BackupService
from test_erase_goes_on import outcomes, server  # noqa: F401 - a fixture among them
from test_erase_workspace import lost_link, said, there
from test_fileops_checked_open import _dir_link
from test_namespace_audit import create
from test_app_stores import _session

CAUSES = ["locked", "missing", "a link to nowhere", "no database", "a disk error"]


@pytest.fixture
def shop(server, monkeypatch):  # noqa: F811
    """The server, whose App is in use and has two sessions that are over."""
    monkeypatch.setattr(app_stores, "APP_READ_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: None)

    async def no_docker(_args, timeout=60, input_=None, **_kwargs):
        return 0, "", ""
    monkeypatch.setattr(sandbox_mod, "run_cmd", no_docker)      # beside the clean-up's own, which `server` replaces
    main = server.m.db.main
    main.write(lambda: main.conn.execute("UPDATE api_keys SET erase_after = NULL, revoked_at = NULL WHERE id = ?", (server.id,)))
    server.store = server.folder / APP_STORE_FILE
    return server


def _move(store: Path, to: Path) -> None:
    """With the files that SQLite keeps beside it."""
    for end in ("", "-wal", "-shm"):
        if there(Path(f"{store}{end}")):
            os.replace(f"{store}{end}", f"{to}{end}")


def opens(path, store: PurePath) -> bool:
    """Whether `sqlite3.connect(path)` opens `store`, given as a path or as the address that the server makes for it."""
    text = str(path)
    if text.startswith("file:"):
        return text.partition("?")[0] == store_uri(store, "").partition("?")[0]
    return type(store)(text) == store


@pytest.mark.parametrize("store", [PureWindowsPath(r"C:\Users\made up\apps\k-1\harness.sqlite3"), PurePosixPath("/made up/a?b#c/harness.sqlite3"),
                                   PureWindowsPath(r"\\127.0.0.1\none$\apps\k-1\harness.sqlite3")])
def test_the_helper_knows_a_store_by_its_path_and_by_its_address(store):
    other = store.with_name("other.sqlite3")
    for how in ("mode=rw", "mode=ro&immutable=1"):
        assert opens(store_uri(store, how), store) and not opens(store_uri(other, how), store)
    assert opens(store, store) and opens(str(store), store) and not opens(other, store)


@contextlib.contextmanager
def unreadable(why: str, store: Path, tmp_path: Path, monkeypatch):
    away = tmp_path / "away.sqlite3"
    if why == "locked":
        holder = sqlite3.connect(store, isolation_level=None)
        try:
            holder.execute("PRAGMA locking_mode = EXCLUSIVE")
            holder.execute("BEGIN EXCLUSIVE")
            yield
        finally:
            holder.close()
        return
    if why == "a disk error":
        real, broken = sqlite3.connect, []

        class Broken(sqlite3.Connection):
            def execute(self, *_args):
                broken.append(True)
                raise sqlite3.OperationalError("disk I/O error")
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", lambda path, *args, **kwargs: real(
                path, *args, **kwargs, **({"factory": Broken} if opens(path, store) else {})))
            yield
        assert broken, "nobody read the store, so no disk error was made up"
        return
    _move(store, away)
    if why == "a link to nowhere":
        lost_link(store, tmp_path / "nowhere")
    if why == "no database":
        store.write_bytes(b"this is no database" * 100)
    yield
    if there(store):
        remove_link(store) if why == "a link to nowhere" else store.unlink()
    _move(away, store)


def remove_link(link: Path) -> None:
    """On Windows it is a folder's."""
    try:
        link.unlink()
    except PermissionError:
        link.rmdir()


def exchanged(files) -> bool:
    """Whether `files()` could put another store in the place of an open one. On Windows nobody can."""
    try:
        files()
    except PermissionError:
        if sys.platform != "win32":
            raise
        return False
    return True


def aged(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.utime(path, (time.time() - 7200,) * 2)
    return path


def workspaces(server) -> list[Path]:  # noqa: F811
    return [aged(server.folder / "workspaces" / sid) for sid in server.sids]


def clean(server) -> dict:  # noqa: F811
    answer = server.client.post("/maintenance/cleanup")
    assert answer.status_code == 200, answer.text
    assert str(server.cfg.data_dir) not in answer.text and server.id not in answer.text
    return answer.json()


def expire(server, sid: str) -> None:  # noqa: F811
    db = server.m.db.for_app(server.id)
    db.write(lambda: db.conn.execute("UPDATE sessions SET retention_days = 1, created_at = 1, updated_at = 1 WHERE id = ?", (sid,)))
    db.write(lambda: db.conn.execute("UPDATE events SET ts = 1 WHERE session_id = ?", (sid,)))


def ask(server, sid: str):  # noqa: F811
    return server.client.get(f"/api/v1/sessions/{sid}", headers=server.auth)


@pytest.mark.parametrize("why", CAUSES)
def test_an_app_whose_store_can_not_be_read_at_the_start_keeps_its_files_until_it_can(shop, tmp_path, monkeypatch, caplog, why):
    other, auth = shop.new_app("other")
    create(shop.client, auth)
    shop.stop()
    with unreadable(why, shop.store, tmp_path, monkeypatch):
        shop.start()
        kept = workspaces(shop)
        left = [aged(root / "nobody") for root in (shop.folder.parent / other / "workspaces", shop.cfg.workspaces_dir)]
        report = clean(shop)
        assert all(there(path) for path in kept) and not any(there(path) for path in left)
        assert report["orphans_removed"] == 2 and report["kept"] == 1
        assert report["errors"] == [] and len(report["warnings"]) == 1 and "The server's log" in report["warnings"][0]
        clean(shop)
        lines = [r.getMessage() for r in caplog.records if str(shop.store) in r.getMessage()]
        assert len(lines) == 1 and shop.id in lines[0] and "The next cleanup reads it again" in lines[0]
        answer = ask(shop, shop.sids[0])
        assert answer.status_code == 503 and answer.json()["error"]["retryable"]
        assert shop.client.get("/api/v1/sessions", headers=auth).status_code == 200
        assert shop.client.get("/sessions").status_code == 200
    left = aged(shop.folder / "workspaces" / "nobody")
    report = clean(shop)
    assert "warnings" not in report and report["orphans_removed"] == 1 and not there(left)
    assert all(there(path) for path in kept)
    assert [ask(shop, sid).status_code for sid in shop.sids] == [200, 200]
    create(shop.client, shop.auth)
    expire(shop, shop.sids[0])
    assert clean(shop)["sessions_expired"] == 1 and [there(path) for path in kept] == [False, True]


def test_an_app_whose_store_is_free_again_goes_on_without_a_cleanup(shop, tmp_path, monkeypatch):
    """Also with a session that was running when the server stopped. Until it is taken up, the App waits."""
    running, ending = shop.sids
    shop.m.db.sessions.update_session(running, status="running")
    shop.m.db.sessions.update_session(ending, run={**shop.m.db.sessions.get_session(ending)["run"], END_PENDING: True})
    shop.stop()
    resumed, ended, looked = [], [], []
    monkeypatch.setattr(Checkpointer, "unfinished_rewinds", lambda self, roots=None: (looked.append(roots), ([], []))[1])
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: resumed.append((sid, recovered)))

    def spawn_task(self, sid, coro):
        coro.close()
        ended.append(sid)
    monkeypatch.setattr(Manager, "_spawn_task", spawn_task)
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()
        assert ask(shop, running).status_code == 503 and not resumed and not ended
    for _ in range(200):
        if ask(shop, running).status_code == 200:
            break
        time.sleep(0.02)
    assert ask(shop, running).json()["status"] == "running"
    assert resumed == [(running, True)] and ended == [ending]
    assert looked == [None, [shop.folder / "checkpoints"]]      # for a rewind that was cut off: all at the start, then the App's
    clean(shop)
    assert resumed == [(running, True)] and ended == [ending]


def test_two_looks_at_once_take_up_a_session_only_once(shop, tmp_path, monkeypatch):
    """A clean-up can run while a request of the App begins one."""
    shop.m.db.sessions.update_session(shop.sids[0], status="running")
    shop.stop()
    resumed = []
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: resumed.append(sid))
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()

    async def both():
        await asyncio.gather(shop.m.read_unread_apps(), shop.m.read_unread_apps())
    shop.client.portal.call(both)
    assert resumed == [shop.sids[0]]


def test_the_sessions_of_an_app_are_taken_up_while_another_apps_store_can_not_be_opened(shop, tmp_path, monkeypatch):
    other, auth = shop.new_app("other")
    create(shop.client, auth)
    shop.m.db.sessions.update_session(shop.sids[0], status="running")
    shop.stop()
    resumed, real = [], app_stores.SessionStores._open_store
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: resumed.append(sid))
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()
    resumed.clear()
    shop.m.db.close_idle(time.monotonic() + 1e6)

    def open_store(self, app_id):
        if app_id == other:
            raise sqlite3.OperationalError("database is locked")
        return real(self, app_id)
    monkeypatch.setattr(app_stores.SessionStores, "_open_store", open_store)
    clean(shop)
    assert resumed == [shop.sids[0]] and ask(shop, shop.sids[0]).json()["status"] == "running"


def test_sessions_that_could_not_be_taken_up_are_tried_again(shop, tmp_path, monkeypatch, caplog):
    shop.m.db.sessions.update_session(shop.sids[0], status="running")
    shop.stop()
    resumed = []
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: resumed.append(sid))
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()
    with monkeypatch.context() as patch:
        patch.setattr(shop.m.runner, "mark_recovered_place", None)
        clean(shop)
        assert not resumed and "could not go on with the sessions of App" in said(caplog)
        assert ask(shop, shop.sids[0]).status_code == 503
    clean(shop)
    assert resumed == [shop.sids[0]] and ask(shop, shop.sids[0]).status_code == 200


@pytest.mark.parametrize("made", ["an empty file", "cut off while it was made"])
def test_a_store_that_was_never_set_up_has_no_sessions(shop, tmp_path, made):
    shop.stop()
    _move(shop.store, tmp_path / "away.sqlite3")
    conn = sqlite3.connect(shop.store)
    if made.startswith("cut"):
        conn.execute(SCHEMA.split(";")[0])
    conn.close()
    shop.store.touch()
    left = workspaces(shop)
    shop.start()
    assert "warnings" not in clean(shop) and not any(there(path) for path in left)
    create(shop.client, shop.auth)


def test_a_new_app_has_no_sessions_and_can_begin(shop):
    app_id, auth = shop.new_app("new")
    assert shop.client.get("/api/v1/sessions", headers=auth).json() == []
    assert "warnings" not in clean(shop)
    sid = create(shop.client, auth)
    workspace = aged(shop.folder.parent / app_id / "workspaces" / sid)
    shop.stop()
    shop.start()
    assert "warnings" not in clean(shop) and there(workspace)


def test_the_store_of_an_app_is_there_before_any_of_its_files(shop, monkeypatch):
    """So files without a store always mean that it is missing, also after the server was killed in between."""
    app_id, auth = shop.new_app("new")
    seen, real = [], Manager._new_workspace

    def new_workspace(self, *args, **kwargs):
        seen.append((shop.folder.parent / app_id / APP_STORE_FILE).is_file())
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Manager, "_new_workspace", new_workspace)
    create(shop.client, auth)
    assert seen == [True]


def test_a_store_that_goes_missing_while_the_server_runs_is_not_made_anew(shop, tmp_path):
    kept, left = workspaces(shop), aged(shop.cfg.workspaces_dir / "nobody")
    shop.m.db.close_idle(time.monotonic() + 1e6)
    away = tmp_path / "away.sqlite3"
    _move(shop.store, away)
    with pytest.raises(RuntimeError, match="is missing"):
        shop.m.db.for_app(shop.id).sessions.end_users()
    report = clean(shop)
    assert len(report["warnings"]) == 1 and report["orphans_removed"] == 1 and not there(left)
    assert all(there(path) for path in kept) and not there(shop.store)
    assert ask(shop, shop.sids[0]).status_code == 503 and shop.client.get("/sessions").status_code == 200
    assert not there(shop.store)
    _move(away, shop.store)
    assert "warnings" not in clean(shop) and ask(shop, shop.sids[0]).status_code == 200


def test_an_app_folder_that_comes_after_the_start_is_read_before_it_is_cleaned(shop, tmp_path):
    shop.stop()
    kept = workspaces(shop)
    os.replace(shop.folder, tmp_path / "folder")
    shop.start()
    assert "warnings" not in clean(shop)
    os.replace(tmp_path / "folder", shop.folder)
    assert "warnings" not in clean(shop) and all(there(path) for path in kept)
    assert ask(shop, shop.sids[0]).status_code == 200


def test_a_session_that_only_the_stores_copy_lacks_keeps_its_workspace(shop, tmp_path):
    """The store was exchanged for an older one while the server ran."""
    kept = workspaces(shop)
    shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")
    shop.store.touch()
    assert clean(shop)["kept"] == 2 and all(there(path) for path in kept)


def test_the_container_of_a_session_stays_while_its_app_can_not_be_read(shop, tmp_path, monkeypatch):
    """Only where that App has a workspace of that name. Any other container without a session goes."""
    ids = {shop.sids[0]: "a" * 64, "nobody": "b" * 64}
    lines = "\n".join(json.dumps({"ID": cid, "Names": f"harness-{sid}", "State": "running", "Labels":
                                  f"agent-harness.session={sid},{INSTALL_LABEL}={install_identity(shop.cfg.data_dir)}"})
                      for sid, cid in ids.items())
    removed = []

    async def docker(args, timeout=60, input_=None):
        if args[1] == "rm":
            removed.append(args[-1])
        return 0, lines if args[1] == "ps" else "", ""

    async def no_network(*_args):
        return True
    monkeypatch.setattr(maintenance_mod, "run_cmd", docker)
    monkeypatch.setattr(maintenance_mod, "remove_egress_network", no_network)
    shop.stop()
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()
        assert clean(shop)["containers_removed"] == 1 and removed == ["b" * 64]


def test_the_erase_of_an_app_waits_for_a_store_that_can_not_be_read(shop, tmp_path, monkeypatch, caplog):
    shop.revoke(shop.id)
    kept = workspaces(shop)
    shop.stop()
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()
        assert clean(shop)["apps_erased"] == 0 and all(there(path) for path in kept)
        assert outcomes(shop.m) == ["failure", "started"] and shop.waiting() == [shop.id]
        assert f"the erase of App {shop.id} waits" in said(caplog)
    assert clean(shop)["apps_erased"] == 1 and not there(shop.folder) and shop.waiting() == []


@pytest.mark.parametrize("restart", [True, False], ids=["at the start", "while the server runs"])
def test_the_erase_of_an_app_whose_store_is_missing_is_done_and_says_what_it_does_not_know(shop, tmp_path, monkeypatch, caplog,
                                                                                           restart):
    dropped = []

    async def drop(*args):
        dropped.append(args)
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", drop)
    shop.revoke(shop.id)
    if restart:
        shop.stop()
    else:
        shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")
    if restart:
        shop.start()
    assert clean(shop)["apps_erased"] == 1 and not there(shop.folder) and not dropped
    assert "its end users aren't known" in said(caplog)
    assert "warnings" not in clean(shop)


def test_the_erase_of_an_app_without_its_store_does_not_leave_files_behind_a_link(shop, tmp_path, caplog):
    """Which of them are its sessions' can't be told without the store."""
    link, disk = shop.folder / "workspaces", tmp_path / "disk"
    shop.revoke(shop.id)
    shop.stop()
    _move(shop.store, tmp_path / "away.sqlite3")
    os.replace(link, disk)
    (disk / "file").write_text("x", encoding="utf-8")
    _dir_link(link, disk)
    shop.start()
    assert clean(shop)["apps_erased"] == 0 and shop.waiting() == [shop.id] and there(disk / "file")
    assert f"{link} is a link to" in said(caplog)
    os.unlink(link)
    assert clean(shop)["apps_erased"] == 1 and there(disk / "file") and not there(shop.folder)


def test_an_app_can_be_revoked_after_its_store_went_missing(shop, tmp_path, monkeypatch):
    """Neither a run of it that is still there nor its other sessions hold that up, or the end of another App's access."""
    other, auth = shop.new_app("other")
    create(shop.client, auth)
    shop.m.db.sessions.update_session(shop.sids[0], status="running")
    shop.m.db.sessions.update_session(shop.sids[1], status="waiting_approval")
    shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")

    async def run():
        await asyncio.sleep(600)

    async def spawn():
        shop.m._spawn_task(shop.sids[0], run())
        return shop.m.tasks[shop.sids[0]]
    task = shop.client.portal.call(spawn)

    class Stuck:
        stop_failed = True

        async def remove(self):
            self.stop_failed = False
    sandbox = shop.m.runner._sandboxes[shop.sids[0]] = Stuck()
    assert shop.client.delete(f"/keys/{other}").status_code == 204 and not task.done() and sandbox.stop_failed
    assert shop.client.delete(f"/keys/{shop.id}").status_code == 204 and task.cancelled() and not sandbox.stop_failed


@pytest.mark.parametrize("lost", [False, True], ids=["put back", "lost for good"])
def test_the_server_does_not_start_without_the_store_of_the_owners_and_members_sessions(shop, tmp_path, lost):
    """It would make an empty one, and the clean-up would take all their workspaces for left over."""
    store = shop.cfg.data_dir / "apps" / WEB_APP_ID / APP_STORE_FILE
    shop.m.db.sessions.insert_session(_session("mine"))
    shop.stop()
    _move(store, tmp_path / "web.sqlite3")
    with pytest.raises(RuntimeError, match="is missing") as refused:
        shop.start()
    assert str(store) in str(refused.value) and not there(store)
    if lost:        # for good: what the error advises then
        store.touch()
    else:
        _move(tmp_path / "web.sqlite3", store)
    shop.start()
    assert (shop.m.db.sessions.get_session("mine") is None) == lost


def test_a_folder_without_a_store_that_belongs_to_no_app_is_cleaned(shop):
    """Also one of an App that was erased."""
    def with_a_file(path: Path) -> Path:
        path.mkdir(parents=True)
        (path / "file").write_text("x", encoding="utf-8")
        return aged(path)
    left = with_a_file(shop.folder.parent / "k-nobodys" / "workspaces" / "nobody")
    shop.revoke(shop.id)
    assert clean(shop)["apps_erased"] == 1
    shop.stop()
    late = with_a_file(shop.folder / "workspaces" / "late")
    shop.start()
    assert "warnings" not in clean(shop) and not there(left) and not there(late)


def test_an_app_whose_first_request_left_an_empty_workspace_is_not_taken_for_one_that_lost_its_store(shop):
    app_id, auth = shop.new_app("new")
    aged(shop.folder.parent / app_id / "workspaces" / "refused")
    assert "warnings" not in clean(shop)
    create(shop.client, auth)


def test_an_apps_folder_that_can_not_be_listed_holds_up_no_other_clean_up(shop, monkeypatch):
    left, real = aged(shop.cfg.workspaces_dir / "nobody"), Path.iterdir

    def iterdir(path):
        if path == shop.folder.parent:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)
    kept = workspaces(shop)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert shop.client.post("/maintenance/cleanup").json()["orphans_removed"] == 1
    assert not there(left) and all(there(path) for path in kept)


def without(store: Path, sid: str, to: Path) -> None:
    """A copy of the store that lacks session `sid`: an older one."""
    source, copy = sqlite3.connect(store), sqlite3.connect(to)
    source.backup(copy)
    copy.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    copy.commit()
    source.close()
    copy.close()


def eventually(server, sid: str, status: int = 200) -> dict:  # noqa: F811
    for _ in range(200):
        answer = ask(server, sid)
        if answer.status_code == status:
            break
        time.sleep(0.02)
    assert answer.status_code == status, answer.text
    return answer.json()


def test_an_apps_folder_that_comes_back_over_a_new_store_is_read_before_it_is_cleaned(shop, tmp_path):
    """The disk with the App's folder was not there at the start, and the App began a session meanwhile."""
    kept = workspaces(shop)
    shop.stop()
    os.replace(shop.folder, tmp_path / "disk")
    shop.start()
    meanwhile = create(shop.client, shop.auth)
    shop.m.db.close_idle(time.monotonic() + 1e6)
    os.replace(shop.folder, tmp_path / "bare")
    os.replace(tmp_path / "disk", shop.folder)
    left = aged(shop.folder / "workspaces" / "nobody")
    assert clean(shop)["orphans_removed"] == 1 and not there(left)
    assert all(there(path) for path in kept)
    assert [eventually(shop, sid)["status"] for sid in shop.sids] == ["done", "done"]
    assert ask(shop, meanwhile).status_code == 404


def older_copy_in_place(server, store: Path, sid: str, tmp_path: Path) -> Path:  # noqa: F811
    """The server is stopped, and an older copy that lacks session `sid` takes the store's place. Returns the right one."""
    server.stop()
    right = tmp_path / "right.sqlite3"
    without(store, sid, tmp_path / "older.sqlite3")
    _move(store, right)
    _move(tmp_path / "older.sqlite3", store)
    return right


@pytest.mark.parametrize("how", ["moved", "copied over it"])
def test_a_store_that_takes_the_place_of_an_older_copy_is_read_before_the_folder_is_cleaned(shop, tmp_path, monkeypatch, how):
    """While it was closed. Its sessions that the older copy lacks are taken up as at a start, and what it says of the others
    counts."""
    first, second = shop.sids
    shop.m.db.sessions.update_session(second, status="running")
    kept, right = workspaces(shop), older_copy_in_place(shop, shop.store, second, tmp_path)
    resumed = []
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: resumed.append(sid))
    shop.start()
    shop.m.db.sessions.update_session(first, status="failed")
    shop.m.db.close_idle(time.monotonic() + 1e6)
    if how == "moved":
        os.replace(right, shop.store)
    else:       # the same file, with something else in it
        shop.store.write_bytes(right.read_bytes())
        os.utime(shop.store, (time.time() + 60,) * 2)       # later, also for a coarse clock
    left = aged(shop.folder / "workspaces" / "nobody")
    assert clean(shop)["orphans_removed"] == 1 and not there(left) and all(there(path) for path in kept)
    assert eventually(shop, second)["status"] == "running" and resumed == [second]
    assert ask(shop, first).json()["status"] == "done" and shop.m.db.app_metadata(shop.id)["sessions"] == {"done": 1, "running": 1}


def back_up(server, tmp_path: Path) -> dict:  # noqa: F811
    server.cfg.backup = BackupConfig(enabled=False, dir=str(tmp_path / "backups"), keep_days=14)
    return asyncio.run(BackupService(server.cfg, server.m.db).backup())


def as_the_log_says(server, store: Path, tmp_path: Path) -> None:  # noqa: F811
    """What to do about a store that was exchanged. Here the right one is in the place already."""
    whole = store.read_bytes()
    server.stop()
    assert store.read_bytes() == whole
    _move(store, tmp_path / "moved.sqlite3")
    os.replace(tmp_path / "moved.sqlite3", store)
    server.start()
    with contextlib.closing(sqlite3.connect(store)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("what", ["the store alone", "the store and the files beside it", "the whole folder"])
def test_an_app_whose_open_store_was_exchanged_waits_for_the_next_start(shop, tmp_path, monkeypatch, caplog, what):
    """The last writes to the old store can lie beside the right one, which is neither read with them nor written to."""
    first, second = shop.sids
    kept, right = workspaces(shop), older_copy_in_place(shop, shop.store, second, tmp_path)
    kept.append(aged(shop.folder / "workspaces" / "nobody"))
    kept.append(shop.folder / "workspaces" / second / "file")
    kept[-1].write_text("x", encoding="utf-8")
    aged(kept[1])
    shop.start()
    shop.m.db.sessions.update_session(first, title="old")
    assert os.path.getsize(f"{shop.store}-wal")

    def put():
        if what == "the whole folder":
            os.replace(shop.folder, tmp_path / "older")
            os.replace(tmp_path / "older" / "workspaces", tmp_path / "workspaces")
            shop.folder.mkdir()
            os.replace(tmp_path / "workspaces", shop.folder / "workspaces")
        elif what == "the store and the files beside it":
            _move(shop.store, tmp_path / "older.sqlite3")
        os.replace(right, shop.store)
    if not exchanged(put):
        return
    whole, left = shop.store.read_bytes(), aged(shop.cfg.workspaces_dir / "nobody")

    def waits() -> None:
        assert ask(shop, first).status_code == ask(shop, second).status_code == 503
        report = clean(shop)
        assert report["kept"] == len(report["warnings"]) == 1 and not there(left) and all(there(path) for path in kept)
        assert shop.store.read_bytes() == whole
    waits()
    removed = containers(shop, monkeypatch, first, second)
    waits()
    shop.m.db.close_idle(time.monotonic() + 1e6)
    waits()
    assert "not backed up" in " ".join(back_up(shop, tmp_path)["warnings"]) and not removed
    waits()
    assert said(caplog).count(str(shop.store)) == 1 and "Stop the server" in said(caplog)
    as_the_log_says(shop, shop.store, tmp_path)
    assert clean(shop)["orphans_removed"] == 1 and all(there(path) for path in kept if path.name != "nobody")
    assert [ask(shop, sid).status_code for sid in shop.sids] == [200, 200]


@pytest.mark.parametrize("before", ["read", "damaged", "missing", "can't be told"])
def test_a_store_that_was_not_open_is_not_read_beside_the_last_writes_to_an_earlier_one(shop, tmp_path, monkeypatch, before):
    """They stay there when the server is killed. Without them it is read at once."""
    second = shop.sids[1]
    kept, right = workspaces(shop), older_copy_in_place(shop, shop.store, second, tmp_path)
    with contextlib.closing(sqlite3.connect(shop.store)) as killed:
        killed.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        killed.execute("UPDATE sessions SET title = 'old'")
        killed.commit()
    wal, whole = Path(f"{shop.store}-wal"), right.read_bytes()
    last_writes = wal.read_bytes()
    if before == "damaged":
        shop.store.write_bytes(b"this is no database" * 100)
    elif before == "missing":
        shop.store.unlink()
    shop.start()
    assert (shop.id in shop.m.db.unread_apps()) == (before in ("damaged", "missing"))
    if before in ("read", "can't be told"):
        shop.m.db.close_idle(time.monotonic() + 1e6)
        wal.write_bytes(last_writes)
    real = app_stores.is_there

    def is_there(path):
        if path == wal and there(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)
    if before == "can't be told":
        monkeypatch.setattr(app_stores, "is_there", is_there)
    os.replace(right, shop.store)
    for _ in range(2):
        assert clean(shop)["kept"] == 1 and all(there(path) for path in kept) and ask(shop, second).status_code == 503
        assert shop.store.read_bytes() == whole
    wal.unlink()
    assert "warnings" not in clean(shop) and all(there(path) for path in kept)
    assert eventually(shop, second)["status"] == "done"


def test_the_erase_of_an_app_waits_while_its_store_was_exchanged(shop, tmp_path, caplog):
    kept = workspaces(shop)
    without(shop.store, shop.sids[1], tmp_path / "other.sqlite3")
    if not exchanged(lambda: os.replace(tmp_path / "other.sqlite3", shop.store)):
        return
    shop.revoke(shop.id)
    assert clean(shop)["apps_erased"] == 0 and all(there(path) for path in kept) and shop.waiting() == [shop.id]
    assert f"the erase of App {shop.id} waits" in said(caplog)
    as_the_log_says(shop, shop.store, tmp_path)
    assert clean(shop)["apps_erased"] == 1 and not there(shop.folder) and shop.waiting() == []


def test_a_store_that_is_exchanged_in_the_middle_of_a_cleanup_is_read_before_anything_more_is_removed(shop, tmp_path, monkeypatch):
    second, right, older = shop.sids[1], tmp_path / "right.sqlite3", tmp_path / "older.sqlite3"
    kept = workspaces(shop)
    shop.stop()
    without(shop.store, second, older)
    _move(shop.store, right)
    _move(older, shop.store)
    shop.start()
    shop.m.db.close_idle(time.monotonic() + 1e6)
    real = maintenance_mod.Maintenance._clean_workspace

    def clean_workspace(self, path, *args, **kwargs):
        if path.name == second:     # the only one that the older copy doesn't know
            shop.m.db.close_idle(time.monotonic() + 1e6)
            _move(shop.store, older)
            _move(right, shop.store)
        return real(self, path, *args, **kwargs)
    monkeypatch.setattr(maintenance_mod.Maintenance, "_clean_workspace", clean_workspace)
    report = clean(shop)
    assert report["orphans_removed"] == report["kept"] == 0 and all(there(path) for path in kept) and not there(right)
    assert eventually(shop, second)["status"] == "done"


def test_a_store_that_goes_missing_in_the_middle_of_a_cleanup_ends_it_for_its_app_alone(shop, tmp_path, monkeypatch):
    left, late = aged(shop.cfg.workspaces_dir / "nobody"), aged(shop.folder / "workspaces" / "zz-nobody")
    real = maintenance_mod.Maintenance._clean_workspace

    def clean_workspace(self, path, *args, **kwargs):
        if path == late:
            shop.m.db.close_idle(time.monotonic() + 1e6)
            _move(shop.store, tmp_path / "away.sqlite3")
        return real(self, path, *args, **kwargs)
    monkeypatch.setattr(maintenance_mod.Maintenance, "_clean_workspace", clean_workspace)
    report = clean(shop)
    assert len(report["warnings"]) == 1 and report["kept"] == 1 and there(late) and not there(left)


def test_an_app_store_that_only_the_server_and_a_reader_used_is_not_taken_for_another(shop, caplog):
    """Its App waits for nothing then."""
    for sid in shop.sids:
        shop.m.db.sessions.update_session(sid, title="new", status="failed")
        shop.m.db.close_idle(time.monotonic() + 1e6)
        reader = sqlite3.connect(shop.store)
        reader.execute("SELECT * FROM sessions").fetchall()
        assert ask(shop, sid).status_code == 200
        reader.close()
        assert "warnings" not in clean(shop) and ask(shop, sid).status_code == 200
    assert not shop.m.db.read_late and str(shop.store) not in said(caplog)


def test_a_look_at_a_store_that_the_server_is_closing_does_not_take_it_for_another(shop, monkeypatch):
    """Its last writes are in the store then, and the files beside it are still there."""
    seen, real = [], Database.close

    def close(self):
        with contextlib.closing(sqlite3.connect(shop.store)) as conn:
            conn.execute("PRAGMA wal_checkpoint").fetchall()
        os.utime(shop.store, (time.time() + 60,) * 2)       # later, also for a coarse clock
        seen.append((there(Path(f"{shop.store}-wal")), shop.m.db.unread(shop.id)))
        real(self)
    shop.m.db.sessions.update_session(shop.sids[0], title="new")
    with monkeypatch.context() as patch:
        patch.setattr(Database, "close", close)
        assert shop.m.db.close_idle(time.monotonic() + 1e6) == [shop.id] and seen == [(True, None)]
    assert "warnings" not in clean(shop) and ask(shop, shop.sids[0]).status_code == 200


@pytest.mark.parametrize("is_open", [False, True])
def test_a_store_of_which_nothing_is_known_is_not_the_one_that_was_looked_at(shop, is_open):
    stores, now = shop.m.db, app_stores._file_id(shop.store)
    stores.close_idle(now=time.monotonic() + 3600)
    if is_open:
        stores.for_app(shop.id).sessions.list_sessions()
    assert (shop.id in stores._open) is is_open and stores._same(shop.id, app_stores._file_id(shop.store))
    stores._known[shop.id] = None
    assert stores._same(shop.id, now) is False
    del stores._known[shop.id]
    assert stores._same(shop.id, now) is False


def several_reads(database: Database) -> None:
    """More at once than read connections are open."""
    def read() -> int:
        return database.read(lambda: database.conn.execute("SELECT count(*) FROM sessions").fetchone()[0])
    with ThreadPoolExecutor(6) as threads:
        with database.reading():
            reads = [threads.submit(read) for _ in range(6)]
            wait(reads, timeout=0.3)
        assert len({done.result(timeout=10) for done in reads}) == 1


@pytest.mark.parametrize("what", ["the store alone", "the store and the files beside it", "the whole folder"])
def test_the_server_does_not_start_when_the_owners_store_went_missing_while_it_ran(shop, tmp_path, what):
    """It makes none in its place either, whoever reads meanwhile."""
    store, away = shop.cfg.data_dir / "apps" / WEB_APP_ID / APP_STORE_FILE, tmp_path / "away"
    shop.m.db.sessions.insert_session(_session("mine"))
    shop.stop()
    shop.start()
    kept = aged(shop.cfg.workspaces_dir / "mine")
    shop.m.db.sessions.update_session("mine", title="new")

    def move() -> None:
        away.mkdir()
        if what == "the store alone":
            os.replace(store, away / store.name)
        elif what == "the store and the files beside it":
            _move(store, away / store.name)
        else:
            os.replace(store.parent, away / "folder")
            store.parent.mkdir()
    if not exchanged(move):
        return
    several_reads(shop.m.db.web)
    assert shop.client.get("/sessions").status_code == 200 and not there(store)
    assert len(clean(shop)["warnings"]) == 1 and there(kept) and not there(store)
    shop.stop()
    with pytest.raises(RuntimeError, match="is missing"):
        shop.start()
    assert not there(store) and there(kept)
    for path in [*away.glob("folder/*"), *away.glob(f"{store.name}*")]:
        os.replace(path, store.parent / path.name)
    shop.start()
    assert "warnings" not in clean(shop) and there(kept) and shop.m.db.sessions.get_session("mine")["title"] == "new"


def test_a_backup_looks_again_before_it_opens_a_store(shop, tmp_path, caplog):
    """The store was missing at the last look, and another one is there now."""
    right = older_copy_in_place(shop, shop.store, shop.sids[1], tmp_path)
    kept = workspaces(shop)
    shop.start()
    shop.m.db.sessions.update_session(shop.sids[0], title="old")
    if not exchanged(lambda: os.replace(shop.store, tmp_path / "older.sqlite3")):
        return
    assert len(clean(shop)["warnings"]) == 1
    os.replace(right, shop.store)
    whole = shop.store.read_bytes()
    assert "not backed up" in " ".join(back_up(shop, tmp_path)["warnings"]) and "not backed up" in said(caplog)
    assert shop.store.read_bytes() == whole
    as_the_log_says(shop, shop.store, tmp_path)
    assert "warnings" not in clean(shop) and all(there(path) for path in kept)


def test_the_owners_and_members_workspaces_stay_when_their_store_is_another_one_now(shop, tmp_path, caplog):
    """The server has the older one open, whose last writes stay beside the right one. That is read at the next start."""
    store, member = shop.cfg.data_dir / "apps" / WEB_APP_ID / APP_STORE_FILE, shop.cfg.data_dir / "users" / "u-1" / "workspaces"
    for sid in ("mine", "other"):
        shop.m.db.sessions.insert_session(_session(sid))
    right = older_copy_in_place(shop, store, "mine", tmp_path)
    shop.start()
    kept = [aged(root / "mine") for root in (shop.cfg.workspaces_dir, member)]
    shop.m.db.sessions.update_session("other", title="old")
    if not exchanged(lambda: os.replace(right, store)):
        return
    whole, left = store.read_bytes(), aged(shop.folder / "workspaces" / "nobody")
    for _ in range(2):
        several_reads(shop.m.db.web)
        report = clean(shop)
        assert all(there(path) for path in kept) and len(report["warnings"]) == 1 and "Stop the server" in report["warnings"][0]
        assert "not backed up" in " ".join(back_up(shop, tmp_path)["warnings"]) and store.read_bytes() == whole
    assert not there(left) and said(caplog).count(str(store)) == 1
    as_the_log_says(shop, store, tmp_path)
    assert "warnings" not in clean(shop) and there(kept[0]) and shop.m.db.sessions.get_session("mine")


def containers(server, monkeypatch, *names: str) -> list[str]:  # noqa: F811
    """Docker's answers made up: a running container for the session of each name. Returns the names of the removed ones."""
    removed, install = [], install_identity(server.cfg.data_dir)
    ids = {f"{number:064x}": name for number, name in enumerate(names, 1)}

    async def docker(args, timeout=60, input_=None):
        if args[1] == "rm":
            removed.append(ids[args[-1]])
        return 0, "\n".join(json.dumps({"ID": cid, "Names": f"harness-{sid}", "State": "running", "Labels":
                                        f"agent-harness.session={sid},{INSTALL_LABEL}={install}"})
                            for cid, sid in ids.items()) if args[1] == "ps" else "", ""

    async def no_network(*_args):
        return True
    monkeypatch.setattr(maintenance_mod, "run_cmd", docker)
    monkeypatch.setattr(maintenance_mod, "remove_egress_network", no_network)
    return removed


def test_the_container_of_a_session_that_only_the_stores_copy_lacks_stays(shop, tmp_path, monkeypatch):
    """Also without a workspace of that name."""
    removed = containers(shop, monkeypatch, shop.sids[0], "nobody")
    other = tmp_path / "other.sqlite3"
    without(shop.store, shop.sids[0], other)
    shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")
    _move(other, shop.store)
    clean(shop)
    assert removed == ["nobody"]


def test_an_app_whose_store_is_a_link_to_nowhere_and_lost_for_good_can_be_erased(shop, tmp_path, caplog):
    """As the log says: without the link."""
    shop.revoke(shop.id)
    shop.stop()
    _move(shop.store, tmp_path / "away.sqlite3")
    lost_link(shop.store, tmp_path / "nowhere")
    shop.start()
    assert clean(shop)["apps_erased"] == 0 and shop.waiting() == [shop.id]
    assert f"lost for good, remove the link {shop.store}" in said(caplog)
    remove_link(shop.store)
    assert clean(shop)["apps_erased"] == 1 and not there(shop.folder) and shop.waiting() == []


def test_the_erase_of_an_app_goes_on_when_its_store_lacks_a_session(shop, tmp_path, monkeypatch, caplog):
    """The store was exchanged. A run of that session is ended all the same."""
    dropped, sandbox = [], []

    async def drop(app_id, end_users):
        dropped.extend(end_users)

    class Sandbox:
        async def remove(self):
            sandbox.append("removed")

    async def spawn():
        shop.m._spawn_task(shop.sids[1], asyncio.sleep(600))
        return shop.m.tasks[shop.sids[1]]
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", drop)
    shop.m.db.for_app(shop.id).sessions.register_end_user("alice")
    without(shop.store, shop.sids[1], tmp_path / "other.sqlite3")
    shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")
    _move(tmp_path / "other.sqlite3", shop.store)
    assert ask(shop, shop.sids[0]).status_code == 200
    shop.revoke(shop.id)
    task = shop.client.portal.call(spawn)
    shop.m.runner._sandboxes[shop.sids[1]] = Sandbox()
    assert clean(shop)["apps_erased"] == 1 and not there(shop.folder) and shop.waiting() == []
    assert task.done() and sandbox == ["removed"] and dropped == ["alice"]
    assert "may not know all of its end users" in said(caplog)


def test_the_erase_of_an_app_whose_store_lacks_a_session_does_not_leave_files_behind_a_link(shop, tmp_path, caplog):
    link, disk = shop.folder / "workspaces", tmp_path / "disk"
    kept = [disk / path.name for path in workspaces(shop)]
    without(shop.store, shop.sids[1], tmp_path / "other.sqlite3")
    shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")
    _move(tmp_path / "other.sqlite3", shop.store)
    os.replace(link, disk)
    _dir_link(link, disk)
    shop.revoke(shop.id)
    assert clean(shop)["apps_erased"] == 0 and shop.waiting() == [shop.id] and there(kept[1])
    assert f"{link} is a link to" in said(caplog)


def test_an_apps_stream_with_a_ticket_waits_like_its_other_requests(shop, tmp_path):
    sid, main, origin = shop.sids[0], shop.m.db.main, {"Origin": "https://shop.example"}
    main.write(lambda: main.conn.execute("UPDATE api_keys SET origins = ? WHERE id = ?", (json.dumps(list(origin.values())), shop.id)))
    ticket = shop.client.post(f"/api/v1/sessions/{sid}/events/ticket", headers={**shop.auth, **origin})
    assert ticket.status_code == 201, ticket.text
    url = f"{ticket.json()['events_url']}&follow=false"
    shop.m.db.close_idle(time.monotonic() + 1e6)
    _move(shop.store, tmp_path / "away.sqlite3")
    answer = shop.client.get(url, headers=origin)
    assert answer.status_code == 503 and answer.json()["error"] == {**answer.json()["error"], "code": "app_store_unavailable",
                                                                    "retryable": True}
    _move(tmp_path / "away.sqlite3", shop.store)
    clean(shop)
    assert shop.client.get(url, headers=origin).status_code == 200


def test_one_session_that_can_not_be_taken_up_holds_up_no_other_and_is_logged_once(shop, tmp_path, monkeypatch, caplog):
    bad, good = shop.sids
    for sid in shop.sids:
        shop.m.db.sessions.update_session(sid, status="running")
    shop.stop()
    resumed, why = [], ["a made-up damaged row"]
    monkeypatch.setattr(Manager, "_spawn", lambda self, sid, recovered=False: resumed.append(sid))
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()

    async def place(s):
        if s["id"] == bad and why:
            raise ValueError(why[0])
    monkeypatch.setattr(shop.m.runner, "mark_recovered_place", place)

    def lines():
        return [r for r in caplog.records if "could not go on with" in r.getMessage()]
    for _ in range(3):
        clean(shop)
        assert ask(shop, bad).status_code == 503 and ask(shop, good).status_code == 200
        assert shop.client.get("/api/v1/sessions", headers=shop.auth).status_code == 200
    assert resumed == [good] and len(lines()) == 1 and bad in lines()[0].getMessage()
    why[0] = "another reason"
    clean(shop)
    assert len(lines()) == 2
    why.clear()
    clean(shop)
    assert eventually(shop, bad)["status"] == "running" and resumed == [good, bad]


def test_a_session_that_could_not_be_taken_up_and_is_over_now_waits_no_more(shop, tmp_path, monkeypatch):
    sid = shop.sids[0]
    shop.m.db.sessions.update_session(sid, status="running")
    shop.stop()
    with unreadable("locked", shop.store, tmp_path, monkeypatch):
        shop.start()
    monkeypatch.setattr(shop.m.runner, "mark_recovered_place", None)
    clean(shop)
    assert ask(shop, sid).status_code == 503
    shop.m.db.sessions.update_session(sid, status="cancelled")
    clean(shop)
    assert ask(shop, sid).json()["status"] == "cancelled"


def test_a_store_that_another_request_makes_during_the_look_is_not_taken_for_a_missing_one(shop, monkeypatch, caplog):
    app_id, auth = shop.new_app("new")
    real, made = app_stores._has_files, []

    def has_files(folder):
        if folder.name == app_id and not made:
            made.append(app_id)
            store = sqlite3.connect(aged(folder) / APP_STORE_FILE)
            store.execute(SCHEMA.split(";")[0])
            store.close()
        return real(folder)
    monkeypatch.setattr(app_stores, "_has_files", has_files)
    assert shop.client.get("/api/v1/sessions", headers=auth).status_code == 200 and made
    assert "aren't known" not in said(caplog)


def test_a_rewind_that_runs_while_a_store_is_read_again_keeps_its_hold(shop, monkeypatch):
    """What looks cut off then is only not over yet."""
    sid, released = shop.sids[0], []

    class Hold:
        def release(self, name):
            released.append(name)
    row = {**shop.m.db.sessions.get_session(sid), "workspace_removed": True}
    monkeypatch.setattr(Checkpointer, "unfinished_rewinds", lambda self, roots=None: ([(row, Hold())], []))
    shop.m.operations[sid] = "rewind"
    shop.client.portal.call(shop.m._settle_unfinished_rewinds, shop.id)
    assert not released
    del shop.m.operations[sid]
    shop.client.portal.call(shop.m._settle_unfinished_rewinds, shop.id)
    assert released == [sid]
