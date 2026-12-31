"""A backup says what it lacks. Without the main store there is none; without an App's store there is one that names it, and it
neither takes the place of a better one nor makes the clean-up of old ones remove that. Made-up data only."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import time
import warnings
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest

from harness.app_stores import APP_STORE_FILE, WEB_APP_ID, StoreUnread
from harness.config import BackupConfig
from harness import doctor as server_doctor, sqlite_backup
from harness.db import Database
from harness.member_keys import MemberKeys
from harness_modules.backup import record, service as backup_service
from harness_modules.backup.member_key import KEY_FILE
from harness_modules.backup.restore import main as restore_cli, plan, verify
from harness_modules.backup.runtime import doctor
from harness_modules.backup.service import BackupFailed, BackupService
from test_app_stores import _session
from test_cleanup_unread_store import _move, ask, exchanged, shop  # noqa: F401 - a fixture among them
from test_erase_goes_on import server  # noqa: F401 - a fixture
from test_erase_workspace import there
from test_fileops_checked_open import _dir_link
from test_namespace_audit import create

OLD = "2020-01-01"


def today() -> str:
    return time.strftime("%Y-%m-%d")


def back_up(server) -> dict:  # noqa: F811
    return asyncio.run(BackupService(server.cfg, server.m.db).backup())


def files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def sessions(copy: Path) -> set[str]:
    with contextlib.closing(sqlite3.connect(copy)) as conn:
        return {row[0] for row in conn.execute("SELECT id FROM sessions")}


@pytest.fixture
def backups(shop, tmp_path) -> Path:  # noqa: F811
    """The folder of all backups. In it is today's, which is complete."""
    shop.cfg.backup = BackupConfig(enabled=False, dir=str(tmp_path / "backups"), keep_days=14)
    back_up(shop)
    return tmp_path / "backups"


def aged_to(backups: Path, day: str) -> Path:
    return (backups / today()).rename(backups / day)


@pytest.mark.parametrize("then", ["nothing", "another one"])
def test_without_the_main_store_there_is_no_backup(shop, backups, tmp_path, then):  # noqa: F811
    store, away, other = shop.cfg.db_path, tmp_path / "away", tmp_path / "other"
    aged_to(backups, OLD)
    back_up(shop)
    kept = files(backups)
    with contextlib.closing(Database(other)) as db:
        db.set_meta("whose", "another server's")
    whole = other.read_bytes()
    shop.m.db.main.set_meta("made-up", "the last write")

    def put():
        os.replace(store, away)
        if then == "another one":
            os.replace(other, store)
    if not exchanged(put):
        return
    names = sorted(os.listdir(shop.cfg.data_dir))
    with pytest.raises(Exception, match="main store"):
        back_up(shop)
    assert sorted(os.listdir(shop.cfg.data_dir)) == names
    assert there(store) == (then == "another one") and (then == "nothing" or store.read_bytes() == whole)
    assert files(backups) == kept
    os.replace(away, store)
    assert back_up(shop)["ok_at"] and not there(backups / OLD)


def test_a_backup_names_the_store_that_it_lacks(shop, backups, tmp_path):  # noqa: F811
    if not exchanged(lambda: _move(shop.store, tmp_path / "away")):
        return
    aged_to(backups, OLD)
    result = back_up(shop)
    assert result["missing"] == [f"apps/{shop.id}.sqlite3"] and result["ok_at"]
    assert not there(shop.store)


def test_a_backup_that_lacks_a_store_does_not_take_the_place_of_a_complete_one(shop, backups, tmp_path):  # noqa: F811
    kept = files(backups / today())
    if not exchanged(lambda: _move(shop.store, tmp_path / "away")):
        return
    with contextlib.suppress(Exception):
        back_up(shop)
    assert files(backups / today()) == kept


def test_the_newest_complete_backup_stays_while_a_store_is_missing(shop, backups, tmp_path):  # noqa: F811
    aged_to(backups, OLD)
    if not exchanged(lambda: _move(shop.store, tmp_path / "away")):
        return
    back_up(shop)
    assert sessions(backups / OLD / "apps" / f"{shop.id}.sqlite3") == set(shop.sids)


@pytest.mark.parametrize("who", ["a look", "a request", "a backup"])
def test_a_store_that_goes_away_right_before_its_opening_is_not_made_anew(shop, backups, tmp_path, monkeypatch, who):  # noqa: F811
    if who == "a look":
        shop.stop()
        shop.start()        # which opens the store
    shop.m.db.close_idle(time.monotonic() + 1e6)
    assert shop.id not in shop.m.db.open_apps()     # Windows moves no open file
    if who == "a look":
        shop.m.db._known.pop(shop.id)
    aged_to(backups, OLD)
    real, moved = sqlite3.connect, []

    def connect(path, *args, **kwargs):
        if not moved and f"{shop.id}/{APP_STORE_FILE}" in str(path).replace(os.sep, "/"):
            try:
                _move(shop.store, tmp_path / "away")
            except OSError as e:        # the server would take it for an error of its own
                raise AssertionError(f"the store could not be moved, so nothing was tested: {e}") from e
            moved.append(True)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", connect)
    if who == "a look":
        assert shop.m.db.unread(shop.id, again=True)
    elif who == "a request":
        with pytest.raises(StoreUnread):    # this one was past the check
            ask(shop, shop.sids[0])
        assert ask(shop, shop.sids[0]).status_code == 503
    else:
        back_up(shop)
    assert moved and not there(shop.store)


def test_a_backup_names_the_store_of_the_owners_sessions(shop, backups, tmp_path):  # noqa: F811
    store = shop.cfg.data_dir / "apps" / WEB_APP_ID / APP_STORE_FILE
    shop.m.db.sessions.insert_session(_session("mine"))
    aged_to(backups, OLD)
    if not exchanged(lambda: os.replace(store, tmp_path / "away")):
        return
    assert back_up(shop)["missing"] == [f"apps/{WEB_APP_ID}.sqlite3"] and not there(store) and there(backups / OLD)


def item(app_id: str) -> str:
    return f"apps/{app_id}.sqlite3"


def lose(shop, tmp_path) -> bool:  # noqa: F811
    """The App's store goes away while the server runs. False on Windows, where nobody can move an open one."""
    return exchanged(lambda: _move(shop.store, tmp_path / "away"))


def doctor_says(server) -> list[tuple[str, str, str]]:  # noqa: F811
    lines: list[tuple[str, str, str]] = []
    asked = []

    def get(url, **kwargs):
        asked.append(kwargs["headers"])
        return server.client.get(url.split("127.0.0.1:")[1].partition("/")[2].join(["/", ""]), headers=kwargs["headers"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx, "get", get)
        doctor(SimpleNamespace(ok=lambda *a: lines.append(("ok", *a)), warn=lambda *a: lines.append(("warn", *a))), server.cfg)
    assert asked == [{"X-Agent-Harness-Local-Token": server.m.local_owner_token}]
    return lines


# ---------------------------------------------------------------- what the owner is told, and an App isn't

def test_the_owner_is_told_what_a_backup_lacks_and_an_app_is_not(shop, backups, tmp_path, capsys):  # noqa: F811
    shop.cfg.backup.enabled = True
    shop.cfg.port = 0
    other, auth = shop.new_app("other")
    create(shop.client, auth)
    assert shop.client.post("/maintenance/backup").json()["missing"] == []
    assert [line[:2] for line in doctor_says(shop)] == [("ok", "Backups")]
    aged_to(backups, OLD)
    if not lose(shop, tmp_path):
        return
    answer = shop.client.post("/maintenance/backup")
    assert answer.status_code == 200 and answer.json()["missing"] == [item(shop.id)]
    assert shop.client.get("/maintenance").json()["backup"]["missing"] == [item(shop.id)]
    said = [line for line in doctor_says(shop) if line[1] == "Backups"]
    assert len(said) == 1 and said[0][0] == "warn" and item(shop.id) in said[0][2]
    folder = backups / today()
    assert record.read(folder) == [item(shop.id)] and verify(folder) == []
    assert [w for w in plan(shop.cfg, folder).warnings if item(shop.id) in w]
    assert restore_cli(["verify", str(folder)]) == 0
    told = capsys.readouterr().out
    assert item(shop.id) in told and "OK, but incomplete" in told
    for path in ("/api/v1", "/api/v1/me", "/api/v1/sessions", "/maintenance", "/api/admin/v1/maintenance"):
        text = shop.client.get(path, headers=auth).text
        assert shop.id not in text and str(backups) not in text and "missing" not in text, path


def test_a_failed_backup_is_told_with_its_reason(shop, backups, tmp_path):  # noqa: F811
    if not exchanged(lambda: os.replace(shop.cfg.db_path, tmp_path / "away")):
        return
    answer = shop.client.post("/maintenance/backup")
    assert (answer.status_code, answer.json()["error"]["code"]) == (503, "main_store_unavailable")
    assert "main store" in shop.client.get("/maintenance").json()["backup"]["error"]
    assert [line[0] for line in doctor_says(shop) if "main store" in line[2]] == ["warn"]
    os.replace(tmp_path / "away", shop.cfg.db_path)


def test_a_record_that_can_not_be_read_counts_as_incomplete(tmp_path):
    main_copy(tmp_path)
    assert record.read(tmp_path) == [] and record.is_complete(tmp_path)
    for content in (b"", b"\xff\xfe", b"one line only\n"):
        (tmp_path / record.RECORD).write_bytes(content)
        assert record.read(tmp_path) == [record.UNREADABLE] and not record.is_complete(tmp_path)


# ---------------------------------------------------------------- what is missing, and what isn't

def test_an_ordinary_backup_has_no_record_and_leaves_a_closed_store_as_it_is(shop, backups):  # noqa: F811
    shop.new_app("never used")
    empty, auth = shop.new_app("without a session")
    assert shop.client.get("/api/v1/sessions", headers=auth).json() == []
    (shop.cfg.data_dir / "apps" / "k-nobody" / "workspaces").mkdir(parents=True)
    (shop.cfg.data_dir / "apps" / "k-nobody" / "file").write_text("x", encoding="utf-8")
    shop.m.db.close_idle(time.monotonic() + 1e6)
    before = files(shop.folder), shop.store.stat().st_mtime_ns
    result = back_up(shop)
    assert result["missing"] == result["warnings"] == []
    assert {p.stem for p in (backups / today() / "apps").iterdir()} == {WEB_APP_ID, shop.id, empty}
    assert (files(shop.folder), shop.store.stat().st_mtime_ns) == before
    assert not there(backups / today() / record.RECORD)
    assert sessions(backups / today() / item(shop.id)) == set(shop.sids)


def test_an_erased_app_lacks_nothing(shop, backups):  # noqa: F811
    shop.revoke(shop.id)
    assert shop.sweep() == 1 and not there(shop.folder)
    assert back_up(shop)["missing"] == []
    shop.stop()
    shop.start()
    assert back_up(shop)["missing"] == []


def test_a_first_backup_of_a_new_server_lacks_nothing(tmp_path):
    from test_module_backup import make
    m = make(tmp_path)
    result = asyncio.run(m.backup.backup())
    m.db.close()
    assert result["missing"] == result["warnings"] == [] and result["app_stores"] == 1


@pytest.mark.parametrize("lost", ["the folder", "the store"])
def test_a_store_that_only_an_earlier_backup_has_is_missing_also_after_a_restart(shop, backups, tmp_path, lost):  # noqa: F811
    shop.stop()
    os.replace(shop.folder, tmp_path / "away")
    if lost == "the store":
        shop.folder.mkdir()
    shop.start()
    aged_to(backups, OLD)
    assert back_up(shop)["missing"] == [item(shop.id)] and there(backups / OLD / item(shop.id))
    assert back_up(shop)["missing"] == [item(shop.id)] and not there(shop.store)


@pytest.mark.parametrize("why", ["damaged", "locked"])
def test_one_store_that_can_not_be_copied_does_not_end_the_backup_of_the_others(shop, backups, why):  # noqa: F811
    aged_to(backups, OLD)
    shop.stop()
    whole = bytearray(shop.store.read_bytes())
    if why == "damaged":
        whole[len(whole) // 2:] = b"x" * (len(whole) - len(whole) // 2)
        shop.store.write_bytes(whole)
    shop.start()
    with contextlib.closing(sqlite3.connect(shop.store, isolation_level=None)) as holder:
        if why == "locked":
            shop.m.db.close_idle(time.monotonic() + 1e6)
            holder.execute("PRAGMA locking_mode = EXCLUSIVE")
            holder.execute("BEGIN EXCLUSIVE")
        result = back_up(shop)
    assert result["missing"] == [item(shop.id)] and result["app_stores"] == 1
    assert sorted(p.name for p in (backups / today() / "apps").iterdir()) == [f"{WEB_APP_ID}.sqlite3"]
    assert verify(backups / today()) == [] and there(backups / OLD)


def test_a_full_disk_fails_the_backup_and_removes_none(shop, backups, monkeypatch):  # noqa: F811
    aged_to(backups, OLD)
    back_up(shop)
    kept = files(backups)

    def full(_app_id, dest):
        dest.write_bytes(b"")
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(shop.m.db, "copy_store", full)
    aged_to(backups, "2020-01-02")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        back_up(shop)
    left = files(backups)
    assert {name.replace("2020-01-02", today()): left[name] for name in left if ".partial" not in name} == kept


@pytest.mark.parametrize("who", ["the main store", "an App's store"])
def test_a_store_behind_a_link_is_copied_as_before(shop, backups, tmp_path, who):  # noqa: F811
    folder = shop.cfg.data_dir if who == "the main store" else shop.folder
    shop.stop()
    os.replace(folder, tmp_path / "disk")
    _dir_link(folder, tmp_path / "disk")
    shop.start()
    assert back_up(shop)["missing"] == [] and sessions(backups / today() / item(shop.id)) == set(shop.sids)


# ---------------------------------------------------------------- which backup stays

def test_the_same_day_a_worse_backup_waits_beside_the_better_one(shop, backups, tmp_path):  # noqa: F811
    if not lose(shop, tmp_path):
        return
    with pytest.raises(BackupFailed, match="stays") as failed:
        back_up(shop)
    beside = backups / f"{today()}.partial"
    assert item(shop.id) in str(failed.value) and record.is_complete(backups / today())
    assert "until the next backup of the same day, or until it is older than backup.keep_days" in str(failed.value)
    assert record.read(beside) == [item(shop.id)] and verify(beside) == []
    _move(tmp_path / "away", shop.store)
    assert back_up(shop)["missing"] == [] and not there(beside)


def test_the_same_day_a_backup_takes_the_place_of_one_that_lacks_as_much(shop, backups, tmp_path):  # noqa: F811
    aged_to(backups, OLD)
    if not lose(shop, tmp_path):
        return
    back_up(shop)
    shop.m.db.main.set_meta("made-up", "later")
    assert back_up(shop)["missing"] == [item(shop.id)]
    with contextlib.closing(sqlite3.connect(backups / today() / "harness.sqlite3")) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key = 'made-up'").fetchone() == ("later",)
    _move(tmp_path / "away", shop.store)
    result = back_up(shop)      # it came back
    assert result["missing"] == [] and result["removed"] == [OLD] and not there(backups / today() / record.RECORD)


def main_copy(folder: Path, tables: bool = True) -> None:
    """The main store's copy, or what a copy of an empty file is: a database of one page, without tables."""
    with contextlib.closing(sqlite3.connect(":memory:")) as store, contextlib.closing(sqlite3.connect(folder / "harness.sqlite3")) as copy:
        if tables:
            store.execute("CREATE TABLE sessions (id TEXT)")
        store.backup(copy)
    assert (folder / "harness.sqlite3").stat().st_size


def test_the_same_day_an_incomplete_backup_replaces_one_without_the_main_store(shop, backups, tmp_path):  # noqa: F811
    (backups / today() / "harness.sqlite3").unlink()
    main_copy(backups / today(), tables=False)
    if not lose(shop, tmp_path):
        return
    assert back_up(shop)["missing"] == [item(shop.id)] and record.has_main(backups / today())


def dated(backups: Path, day: str, apps: tuple[str, ...], lacks: tuple[str, ...] = (), main: bool = True) -> Path:
    folder = backups / day
    (folder / "apps").mkdir(parents=True)
    (folder / backup_service.BACKUP_MARKER).write_text("made up", encoding="utf-8")
    main_copy(folder, main)
    for app_id in apps:
        (folder / item(app_id)).write_bytes(b"x")
    record.write(folder, [item(app_id) for app_id in lacks])
    return folder


def test_removal_by_age_keeps_what_the_newest_backup_lacks(tmp_path):
    """Nothing of it hangs on how many incomplete days there were."""
    dated(tmp_path, "2020-01-01", ("a", "b"))
    dated(tmp_path, "2020-01-02", ("a", "b"))                       # the newest complete one
    dated(tmp_path, "2020-01-03", ("a",), ("b",))
    dated(tmp_path, "2020-01-04", ("a",), ("b",))                   # the newest with a
    dated(tmp_path, "2020-01-05", (), ("a", "b"))
    dated(tmp_path, "2020-01-06", ("a", "b"), main=False)           # its main store was away
    dated(tmp_path, "2020-01-07.partial", ("a", "b"))               # cut off
    newest = dated(tmp_path, "2020-01-08", (), ("a", "b"))
    removed = BackupService._prune_old_backups(tmp_path, newest, time.time())
    assert removed == ["2020-01-01", "2020-01-03", "2020-01-05", "2020-01-06", "2020-01-07.partial"]
    whole = dated(tmp_path, "2020-01-09", ("a", "b"))
    assert BackupService._prune_old_backups(tmp_path, whole, time.time()) == ["2020-01-02", "2020-01-04", "2020-01-08"]


def night(day: int, keep_days: int = 3) -> float:
    """The cutoff of the backup that runs at three on that day of January 2020."""
    return time.mktime((2020, 1, day, 3, 0, 0, 0, 0, -1)) - keep_days * 86400


def test_a_new_store_does_not_end_the_keeping_of_the_lost_ones_copy(tmp_path):
    """The copy from before stays until the last backup that lacked the store is over age, whatever later backups have."""
    good = dated(tmp_path, "2020-01-01", ("a",))
    for day in range(2, 9):
        newest = dated(tmp_path, f"2020-01-0{day}", (), ("a",))
        BackupService._prune_old_backups(tmp_path, newest, night(day))
        assert there(good), day
    for day in (9, 10):     # the new store is empty, but it is there
        newest = dated(tmp_path, f"2020-01-{day:02}", ("a",))
        BackupService._prune_old_backups(tmp_path, newest, night(day))
        assert there(good), day
    newest = dated(tmp_path, "2020-01-11", ("a",))
    assert BackupService._prune_old_backups(tmp_path, newest, night(11)) == ["2020-01-01", "2020-01-08"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2020-01-09", "2020-01-10", "2020-01-11"]


def test_an_app_that_gets_a_new_store_after_a_restart_keeps_its_good_copy(shop, backups, tmp_path):  # noqa: F811
    def day(ago: int) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(time.time() - ago * 86400))
    good = aged_to(backups, OLD)
    shop.stop()
    os.replace(shop.folder, tmp_path / "away")
    shop.start()
    assert back_up(shop)["missing"] == [item(shop.id)]
    aged_to(backups, day(3))
    shop.stop()
    shop.start()
    assert shop.client.get("/api/v1/sessions", headers=shop.auth).json() == []
    for ago in (2, 1):
        assert back_up(shop)["missing"] == []
        assert sessions(good / item(shop.id)) == set(shop.sids)
        aged_to(backups, day(ago))


# ---------------------------------------------------------------- a folder that can't be read, and one that is half removed

def shut(patch, *paths: Path) -> None:
    """As for a program without the right to look into these folders and files, or with a disk that fails there."""
    def refuse(name):
        real = getattr(os, name)

        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                for closed in paths:
                    if closed in Path(path).parents or name != "lstat" and closed == Path(path):
                        raise PermissionError(13, "made up", str(path))
            return real(path, *args, **kwargs)
        patch.setattr(os, name, call)
    for name in ("lstat", "listdir", "scandir", "open"):
        refuse(name)


PARTS = {"the folder": ".", "its folder of stores": "apps", "its main store": "harness.sqlite3"}


@pytest.mark.parametrize("part", PARTS)
def test_a_folder_that_can_not_be_read_stops_no_backup_and_stays(shop, backups, caplog, part):  # noqa: F811
    old = aged_to(backups, OLD)
    young = dated(backups, time.strftime("%Y-%m-%d", time.localtime(time.time() - 3 * 86400)), ("a",))
    kept = files(old), files(young)
    with pytest.MonkeyPatch.context() as patch:
        shut(patch, old / PARTS[part], young / PARTS[part])
        result = back_up(shop)
    assert result["missing"] == result["removed"] == [] and (files(old), files(young)) == kept
    assert len(result["warnings"]) == 2
    for folder, warning in zip((old, young), result["warnings"], strict=True):
        assert str(folder) in warning and "can't be read" in warning
        assert sum(str(folder) in line for line in caplog.messages) == 1
    assert back_up(shop)["removed"] == [OLD]


@pytest.mark.parametrize("part", PARTS)
def test_todays_folder_that_can_not_be_read_is_not_replaced(shop, backups, part):  # noqa: F811
    folder = backups / today()
    kept = files(folder)
    with pytest.MonkeyPatch.context() as patch:
        shut(patch, folder / PARTS[part])
        with pytest.raises(RuntimeError, match="in the way and can't be read"):
            back_up(shop)
    assert files(backups) == {f"{today()}/{name}": content for name, content in kept.items()}


@pytest.mark.parametrize("way", ["by age", "for a new one"])
@pytest.mark.parametrize("marker", [True, False])
def test_a_half_removed_backup_is_no_complete_one_and_goes_the_next_time(tmp_path, monkeypatch, marker, way):
    """Stopped at each step. The folder's removal itself takes the record and the marker as early as it can."""
    left = [0]

    def step():
        if left[0] == 0:
            raise KeyboardInterrupt
        left[0] -= 1
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        step()
        real_unlink(self, missing_ok)

    def remove(folder):
        first = [folder / record.RECORD, folder / backup_service.BACKUP_MARKER]
        for path in [p for p in first if there(p)] + sorted(p for p in folder.iterdir() if p not in first):
            if path.is_dir():
                remove(path)
            else:
                unlink(path)
        step()
        folder.rmdir()
    newest = dated(tmp_path, "2020-01-05", ("a", "b"))
    name = "2020-01-02" if way == "by age" else "2020-01-02.partial"

    def go(folder) -> None:
        if way == "by age":
            assert BackupService._prune_old_backups(tmp_path, newest, time.time()) == [folder.name]
        else:
            backup_service._clear_own_folder(folder)
    for steps in range(100):
        half = dated(tmp_path, name, ("a",), ("b",))
        if not marker:      # as backups were once
            (half / backup_service.BACKUP_MARKER).unlink()
        left[0] = steps
        with monkeypatch.context() as patch, contextlib.suppress(KeyboardInterrupt):
            patch.setattr(backup_service, "remove_tree", remove)
            patch.setattr(Path, "unlink", unlink)
            go(half)
            break
        if steps:
            assert not record.is_complete(half), steps
        if os.listdir(half):
            go(half)
            assert not there(half), steps
        else:
            half.rmdir()
    assert steps > 4 and not there(half)


# ---------------------------------------------------------------- a folder that is away for a moment

def failing_at(patch, folder: Path, n: int, error) -> list[int]:
    """The n-th look into `folder` fails, and no other. Returns the count of looks."""
    count = [0]

    def wrap(module, name, what):
        real = getattr(module, name)

        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and f"/{folder.name}/" in unquote(str(path)).replace(os.sep, "/") + "/":
                count[0] += 1
                if count[0] == n:
                    raise what(path)
            return real(path, *args, **kwargs)
        patch.setattr(module, name, call)
    for name in ("lstat", "listdir", "scandir", "open"):
        wrap(os, name, lambda path: error(5, "made up", str(path)))
    wrap(sqlite3, "connect", lambda _path: sqlite3.OperationalError("made up: unable to open database file"))
    return count


class Lost:
    """The server's stores after a restart: App a's whole folder is gone, so only the earlier backups tell of it."""
    main = apps = credentials = accounts = property(lambda self: self)

    def check_place(self): pass
    def copy_to(self, copy): main_copy(copy.parent)
    def stores_due(self): return set()
    def copy_store(self, _app_id, _copy): return False
    def apps_erasing(self): return {}
    def get_api_key(self, _app_id): return {"erased_at": None}
    def unread(self, _app_id): return None
    def list_accounts(self): return []


def run_of_lost(root: Path) -> str:
    """A whole backup. Returns why it failed, if it did."""
    data = root.parent / f"{root.name}-data"
    data.mkdir(exist_ok=True)
    cfg = SimpleNamespace(backup=SimpleNamespace(dir=str(root), keep_days=14, member_key_dir=None), config_dir=data, data_dir=data,
                          transcripts_dir=data / "transcripts")
    try:
        BackupService(cfg, Lost())._backup_sync(time.time())
    except (OSError, sqlite3.OperationalError, RuntimeError, BackupFailed) as e:
        return str(e)
    return ""


# FileNotFoundError is what Windows answers when a share is away.
@pytest.mark.parametrize("error", [OSError, FileNotFoundError])
@pytest.mark.parametrize("what", ["the only copy of a store", "the only complete one", "today's", "today's, not yet put back"])
def test_a_folder_that_is_away_for_a_moment_costs_no_good_backup(tmp_path, monkeypatch, what, error):
    """Whichever look into it fails."""
    looks = 0
    for n in range(1, 500):
        root = tmp_path / str(n)
        old = what.startswith("the only")
        name = OLD if old else today() if what == "today's" else f"{today()}.partial"
        folder = dated(root, name, ("a", "b"))
        places = [folder]
        if what == "today's, not yet put back":
            dated(folder, backup_service._REPLACED, ("a", "b"))
            places = [folder / backup_service._REPLACED, root / today()]
        if what == "the only complete one":
            dated(root, "2020-01-02", ("b",), ("a",))
        if old:
            newest = dated(root, "2020-01-20", ("a",) if what == "the only complete one" else (), ("b",))
        with monkeypatch.context() as patch:
            count = failing_at(patch, folder, n, error)
            if old:
                with contextlib.suppress(OSError, sqlite3.OperationalError):
                    BackupService._prune_old_backups(root, newest, night(20))
            else:
                why = run_of_lost(root)
        looks = count[0]
        for again in (False, True):
            if again and old:
                BackupService._prune_old_backups(root, newest, night(20))
            elif again:
                why = run_of_lost(root)
            assert any(there(p / item("a")) and record.is_complete(p) for p in places), (n, again, sorted(os.listdir(root)))
        if not old:     # the failure is over, and the new one lacks both
            assert why.startswith(f"today's backup {root / today()} stays"), (n, why)
        if n > looks:
            break
    assert 5 < looks < n


def test_nothing_goes_by_age_while_a_younger_one_can_not_be_read(tmp_path):
    """It may lack a store that only an old one has."""
    good = dated(tmp_path, "2020-01-01", ("a",))
    lacked = dated(tmp_path, "2020-01-08", (), ("a",))
    for day, removed in ((10, []), (11, ["2020-01-01"])):       # on the 11th it is over age itself
        newest = dated(tmp_path, f"2020-01-{day}", ("a",))      # a new, empty store
        with pytest.MonkeyPatch.context() as patch:
            shut(patch, lacked)
            assert BackupService._prune_old_backups(tmp_path, newest, night(day)) == removed
        assert there(good) == (not removed) and there(lacked)


def test_a_copy_beside_a_damaged_main_store_counts_when_there_is_no_other(tmp_path):
    damaged = dated(tmp_path, "2020-01-02", ("a",))
    (damaged / "harness.sqlite3").write_bytes(b"x" * 9000)
    newest = dated(tmp_path, "2020-01-20", (), ("a",))
    assert BackupService._prune_old_backups(tmp_path, newest, night(20)) == []
    dated(tmp_path, "2020-01-01", ("a",))
    assert BackupService._prune_old_backups(tmp_path, newest, night(20)) == ["2020-01-02"]


def test_a_copy_of_a_store_that_can_not_be_read_does_not_stand_for_the_older_one(tmp_path):
    dated(tmp_path, "2020-01-01", ("a",))
    dated(tmp_path, "2020-01-02", ("a",))
    bad = dated(tmp_path, "2020-01-03", ("a",))
    newest = dated(tmp_path, "2020-01-20", (), ("a",))
    with pytest.MonkeyPatch.context() as patch:
        shut(patch, bad / item("a"))
        assert BackupService._prune_old_backups(tmp_path, newest, night(20)) == ["2020-01-01"]
    assert BackupService._prune_old_backups(tmp_path, newest, night(20)) == ["2020-01-02"]


def test_a_partial_folder_with_the_only_backup_of_its_day_is_not_removed(tmp_path):
    partial = dated(tmp_path, "2020-01-02.partial", ("a",))
    dated(partial, backup_service._REPLACED, ("a",))
    newest = dated(tmp_path, "2020-01-20", ("a",))
    assert BackupService._prune_old_backups(tmp_path, newest, night(20)) == []
    with pytest.raises(RuntimeError, match="still holds the backup of its day"):
        backup_service._clear_own_folder(partial)
    backup_service._go_on_with_replacing(tmp_path)
    assert there(tmp_path / "2020-01-02" / item("a"))
    assert BackupService._prune_old_backups(tmp_path, newest, night(20)) == ["2020-01-02", "2020-01-02.partial"]


# ---------------------------------------------------------------- a folder of backups on another computer

@pytest.mark.parametrize("path, address", [
    (r"\\127.0.0.1\none$\2026-12-31\harness.sqlite3", "file:////127.0.0.1/none%24/2026-12-31/harness.sqlite3?mode=ro"),
    ("D:\\My Backups\\a#b\\harness.sqlite3", "file:///D%3A/My%20Backups/a%23b/harness.sqlite3?mode=ro")])
def test_the_address_of_a_store_names_no_server(path, address):
    """SQLite refuses every server name in an address except localhost."""
    assert sqlite_backup.store_uri(PureWindowsPath(path), "mode=ro") == address
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        sqlite3.connect(address, uri=True).execute("SELECT 1")


def by_share(path: Path) -> Path | None:
    """`path` by the address of this computer's own share, where that opens: on Windows, if at all."""
    if os.name != "nt":
        return None
    path = path.resolve()
    share = Path(f"//127.0.0.1/{path.drive[0]}$", *path.parts[1:])
    try:
        os.listdir(share)
    except OSError:
        return None
    return share


def test_a_folder_of_backups_on_a_share(shop, tmp_path, monkeypatch):  # noqa: F811
    share = by_share(tmp_path)
    if share is None:       # what a share's path becomes: a server name comes first in its address
        if os.name == "nt":
            warnings.warn("this computer's own share doesn't open: the test only imitates one", stacklevel=1)
        real = Path.as_uri
        monkeypatch.setattr(Path, "as_uri", lambda self: real(self).replace("file://", "file://nas", 1))
    backups = (share or tmp_path) / "backups"
    shop.cfg.backup = BackupConfig(enabled=False, dir=str(backups), keep_days=14)
    back_up(shop)
    old = aged_to(backups, OLD)
    folder = Path(back_up(shop)["path"])
    assert record.is_complete(folder) and not there(old)
    assert back_up(shop)["missing"] == [] and verify(folder) == [] and plan(shop.cfg, folder).items
    said: list[tuple[str, ...]] = []
    report = SimpleNamespace(failed=0, ok=lambda *a: said.append(("ok", *a)), warn=lambda *a: said.append(("warn", *a)),
                             fail=lambda *a: said.append(("fail", *a)))
    server_doctor.check_schema_version(report, shop.cfg)
    assert [line[0] for line in said] == ["ok"], said


@pytest.mark.parametrize("cut", ["before the new one has its name", "before the old one is removed"])
def test_a_stop_in_the_middle_of_the_replacing_loses_no_backup(shop, backups, monkeypatch, cut):  # noqa: F811
    kept = files(backups / today())
    real = Path.rename

    def rename(self, target):
        if self.name.endswith(".partial"):
            raise KeyboardInterrupt
        return real(self, target)

    def stop(_dest):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        if cut.startswith("before the new"):
            patch.setattr(Path, "rename", rename)
        else:
            patch.setattr(backup_service, "_remove_replaced", stop)
        with pytest.raises(KeyboardInterrupt):
            BackupService(shop.cfg, shop.m.db)._backup_sync(time.time())
    if cut.startswith("before the new"):
        backup_service._go_on_with_replacing(backups)
        assert files(backups / today()) == kept
    else:
        assert there(backups / today() / backup_service._REPLACED)
    assert back_up(shop)["missing"] == [] and [p.name for p in backups.iterdir()] == [today()]
    assert not there(backups / today() / backup_service._REPLACED)


def test_a_new_backup_that_can_not_get_its_name_leaves_the_old_one(shop, backups, monkeypatch):  # noqa: F811
    kept = files(backups / today())
    real = Path.rename

    def rename(self, target):
        if self.name.endswith(".partial"):
            raise PermissionError("made up")
        return real(self, target)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", rename)
        with pytest.raises(PermissionError):
            back_up(shop)
    assert files(backups / today()) == kept


# ---------------------------------------------------------------- the members' key

@pytest.mark.parametrize("stored", [True, False])
def test_a_missing_key_file_is_told_only_when_a_members_key_is_stored(shop, backups, stored):  # noqa: F811
    shop.cfg.backup.enabled = True
    shop.m.db.accounts.insert_account({"user_id": "u-1", "role": "member", "login": "made-up", "display_name": "made-up", "enabled": 1,
                                       "disk_quota_bytes": 0, "max_running": 1, "max_queued": 1, "created_at": 1, "updated_at": 1,
                                       "last_activity_at": 0})
    if stored:
        MemberKeys(shop.cfg, shop.m.db, probe=lambda *_: (True, "")).set("u-1", "codex", "synthetic-key-123456789")
        os.replace(shop.cfg.data_dir / KEY_FILE, shop.cfg.data_dir / "elsewhere")
    result = shop.client.post("/maintenance/backup").json()
    folder, lines = backups / today(), doctor_says(shop)
    assert result["missing"] == record.read(folder) == ([KEY_FILE] if stored else [])
    assert len(result["warnings"]) == stored and record.is_complete(folder)
    assert [line[0] for line in lines] == (["warn", "warn"] if stored else ["ok"])
    warnings = plan(shop.cfg, folder).warnings
    assert bool(warnings) == stored and any(KEY_FILE in line for line in warnings) == stored
