"""The nightly backup: the module's service (#334; docs/modules.md).

Online copy of the SQLite databases plus transcripts and project config into ``backup.dir/<date>``, then pruning of
the backup's own dated folders older than ``backup.keep_days`` (#1103, ``_prune_old_backups``).

Without the main store there is no backup: it fails. Without an App's store there is one, but it says what it lacks
(``record``). It then takes the place of an earlier one of the same day only if that lacks the same, and the pruning keeps what
came before it, until it is over age itself: the newest complete backup and the newest copy of each store that it lacks. A dated
folder that can't be read is neither removed nor replaced, and while it isn't over age itself, nothing is removed. It was
``Maintenance``'s backup section; the cleanup sweep stays in the core. ``backup.enabled`` schedules the nightly run;
POST /maintenance/backup runs one on demand whenever the module is present.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from harness.modules import (OWNER_USER_ID, STORE_MOVED, WEB_APP_ID, HarnessError, ManagedStore, NoCopy, StoreMoved, StoreUnread,
                             app_dir, remove_tree, storage, operation_audit, audit_context, raise_pending_cancel)

from . import record
from .audit import AUDIT_FILE, AuditError, stable_prefix
from .member_key import KEY_FILE, WARNING, keys_stored, snapshot_key

log = logging.getLogger("harness.backup")

# A backup's own folder (#1103 decision): exactly YYYY-MM-DD or YYYY-MM-DD.partial, holding the database copy or the
# marker the backup writes before anything else. Pruning leaves everything else under backup.dir alone.
BACKUP_MARKER = ".harness-backup"
_BACKUP_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(\.partial)?", re.ASCII)
# In the new folder: the one of the same day that it replaces, until the new one has its name (`_put_in_place`).
_REPLACED = ".replaced"


class BackupFailed(HarnessError):
    """No backup was made, or it did not get its place, for a reason that the owner can do something about."""


def _entry_kind(path: Path) -> str:
    """``absent``, ``dir``, ``file``, ``link`` or ``other`` for ``path`` itself, from one ``os.lstat`` (#1103).

    The only way this module decides what a backup path is: nothing here follows a link. A symlink, or on Windows any
    reparse point (a junction, a mount point), is ``link``; a path that does not exist, or whose parent does not, is
    ``absent``.
    """
    try:
        return _kind(os.lstat(path))
    except (FileNotFoundError, NotADirectoryError):
        return "absent"


def _kind(st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "link"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    return "file" if stat.S_ISREG(st.st_mode) else "other"


def _is_own_backup(path: Path) -> bool:
    """A real folder holding the database copy or the marker as a real file: one this backup wrote. A link or
    junction at any of those names is no evidence."""
    return _entry_kind(path) == "dir" and "file" in (_entry_kind(path / "harness.sqlite3"),
                                                     _entry_kind(path / BACKUP_MARKER))


def _try_to_read(path: Path) -> None:
    file = os.open(path, os.O_RDONLY)
    try:
        os.read(file, 1)
    finally:
        os.close(file)


def _why_unreadable(path: Path) -> str:
    """Why the folder ``path`` can't be read as a backup, "" if it can or is no folder."""
    try:
        if _entry_kind(path) != "dir":
            return ""
        os.listdir(path)
        _is_own_backup(path)
        if _entry_kind(path / "apps") == "dir":
            os.listdir(path / "apps")
        for name in ("harness.sqlite3", record.RECORD):
            if _entry_kind(path / name) == "file":
                _try_to_read(path / name)
    except OSError as e:
        return f"{type(e).__name__}: {e}"
    return ""


def _check_own_folder(path: Path) -> bool:
    """Whether today's folder ``path`` exists and may be replaced: absent is fine, as is one the backup made or an
    empty real folder. Anything else with that exact name (a user's folder, a link) fails the backup (#1103)."""
    kind = _entry_kind(path)
    if kind == "absent":
        return False
    if why := _why_unreadable(path):
        raise RuntimeError(f"{path} is in the way and can't be read: {why}. Move or rename it")
    if kind == "dir" and (_is_own_backup(path) or not any(path.iterdir())):
        return True
    raise RuntimeError(f"{path} is in the way and is not a backup this daemon made; move or rename it "
                       f"(a backup folder holds harness.sqlite3 or {BACKUP_MARKER})")


def _clear_own_folder(path: Path) -> None:
    """Remove today's folder before writing it again, but only one ``_check_own_folder`` allows."""
    if _check_own_folder(path):
        if _holds_the_only_one(path):
            raise RuntimeError(f"{path} still holds the backup of its day, so it is not cleared. The next backup puts that one back")
        _remove_backup(path)


def _holds_the_only_one(path: Path) -> bool:
    """Whether ``path`` is a ``.partial`` with the backup that it was to replace, while the day has no other (``_put_in_place``)."""
    return path.name.endswith(".partial") and _REPLACED in os.listdir(path) and not _is_own_backup(path.with_suffix(""))


def _day(path: Path) -> float | None:
    """When the day of the dated folder ``path`` (or its ``.partial``) began, None for any other name."""
    match = _BACKUP_NAME.fullmatch(path.name)
    try:
        return time.mktime(time.strptime(match.group(1), "%Y-%m-%d")) if match else None
    except ValueError:
        return None


@dataclass(frozen=True)
class _Seen:
    """What the run's one look (``_look``) found in a dated folder. With a ``why`` it is left out, and the rest says nothing."""
    why: str = ""
    own: bool = False
    main: bool = False      # a file is there as the main store's copy
    sound: bool = False     # and it is a main store
    lacks: frozenset[str] = frozenset()
    stores: frozenset[str] = frozenset()


def _look(root: Path, but: Path | None = None) -> dict[Path, _Seen]:
    """Every dated folder in ``root``, without ``but``. A run looks once, and decides by that alone: a folder that is away for a
    moment must not be missing where it is decided what is needed, and there where the rest is removed."""
    found = {}
    for path in sorted(root.iterdir()):
        if _day(path) is None or path == but:
            continue
        try:
            if _kind(os.lstat(path)) == "dir":
                found[path] = _look_into(path)
        except (OSError, sqlite3.OperationalError) as e:
            found[path] = _Seen(f"can't be read: {type(e).__name__}: {e}")
    return found


def _look_into(path: Path) -> _Seen:
    """An error when a part of it can't be read. So it is too when a name that the folder lists isn't there: that is what Windows
    says of a share that is away."""
    if why := _why_unreadable(path):
        return _Seen(f"can't be read: {why}")
    names = os.listdir(path)
    if _holds_the_only_one(path):
        return _Seen("still holds the backup of its day")
    kinds = {name: _kind(os.lstat(path / name)) for name in ("harness.sqlite3", BACKUP_MARKER, "apps") if name in names}
    apps = os.listdir(path / "apps") if kinds.get("apps") == "dir" else []
    main = kinds.get("harness.sqlite3") == "file"
    return _Seen(own=main or kinds.get(BACKUP_MARKER) == "file", main=main,
                 sound=main and record.is_main(path / "harness.sqlite3"),
                 lacks=frozenset(record.stores_lacking(path, strict=True) if record.RECORD in names else ()),
                 stores=frozenset(f"apps/{name}" for name in apps if _kind(os.lstat(path / "apps" / name)) == "file"))


def _finished(seen: dict[Path, _Seen]) -> list[Path]:
    """The backup's own dated folders that can be read, newest first, without any ``.partial``."""
    return [p for p in sorted(seen, reverse=True) if seen[p].own and not seen[p].why and not p.name.endswith(".partial")]


def _holders(before: list[Path], seen: dict[Path, _Seen], item: str) -> set[Path]:
    """The newest of ``before`` with a copy of the store ``item``. One with a sound main store is preferred. One whose copy can't be
    read doesn't stand for the others: it stays, and so does the next one."""
    held = set()
    for backup in sorted((p for p in before if seen[p].main and item in seen[p].stores), key=lambda p: not seen[p].sound):
        held.add(backup)
        with suppress(OSError):
            _try_to_read(backup / item)
            break
    return held


def _still_needed(seen: dict[Path, _Seen], dest: Path, cutoff: float) -> set[Path]:
    """The backups that stay whatever their age, since ``dest``, or another one that isn't older than ``cutoff``, lacks a store:
    from before that one the newest that is complete, and for each store the newest that has it. A later one doesn't count: the
    App can have got a new, empty store since."""
    finished, needed = _finished(seen), set()
    for backup in finished:
        if not seen[backup].lacks or backup != dest and (_day(backup) or 0) < cutoff:
            continue
        before = [p for p in finished if p != dest and (backup == dest or p.name < backup.name)]
        needed |= {next((p for p in before if seen[p].sound and not seen[p].lacks), None)}
        needed |= {p for item in seen[backup].lacks for p in _holders(before, seen, item)}
    return needed - {None}


def _put_in_place(tmp: Path, dest: Path) -> None:
    """Give the finished backup ``tmp`` its name. The one it replaces is moved into it before and removed after, so that at each
    moment one of the two is whole; ``_go_on_with_replacing`` ends what was cut off."""
    if _check_own_folder(dest):
        dest.rename(tmp / _REPLACED)
        try:
            tmp.rename(dest)
        except OSError:
            (tmp / _REPLACED).rename(dest)
            raise
    else:
        tmp.rename(dest)
    _remove_replaced(dest)


def _remove_replaced(dest: Path) -> None:
    try:
        remove_tree(dest / _REPLACED)
    except OSError as e:    # the backup is in its place, and the next one tries again
        log.warning("could not remove the replaced backup %s: %s", dest / _REPLACED, e)


def _go_on_with_replacing(root: Path) -> None:
    """After a stop in the middle of ``_put_in_place``: the replaced backup gets its name back, or goes if the new one has it."""
    for path in sorted(root.iterdir()) if _entry_kind(root) != "absent" else ():
        try:
            if _day(path) is None or _entry_kind(path) != "dir" or _entry_kind(path / _REPLACED) != "dir":
                continue
        except OSError:     # `_look` says so
            continue
        if _why_unreadable(path) or not _is_own_backup(path):
            continue
        if not path.name.endswith(".partial"):
            _remove_replaced(path)
        elif _entry_kind(dest := path.with_suffix("")) == "absent":
            (path / _REPLACED).rename(dest)


def _remove_backup(path: Path) -> None:
    """Remove the backup ``path``. After a stop in the middle, what is left must not count as a complete one, and must still count as
    the backup's own, to go later: so the main store's copy goes first, and the marker last."""
    with suppress(OSError):     # as `remove_tree` does it
        path.chmod(stat.S_IRWXU)
    if _entry_kind(path / BACKUP_MARKER) == "absent":       # a backup from before there was one
        (path / BACKUP_MARKER).write_text("agent-harness backup\n", encoding="utf-8")
    main = path / "harness.sqlite3"
    for entry in (main, *sorted(p for p in path.iterdir() if p.name not in (main.name, BACKUP_MARKER))):
        kind = _entry_kind(entry)
        if kind == "dir":
            remove_tree(entry)
        elif kind != "absent":
            if kind == "file" and os.name == "nt":      # there a read-only file can't be removed
                entry.chmod(stat.S_IREAD | stat.S_IWRITE)
            entry.unlink()
    remove_tree(path)


class BackupService:
    def __init__(self, cfg, db, participant=None):
        self.cfg = cfg
        self.db = db
        self.participant = participant or (lambda: None)   # the image archive joins the backup (images module)
        self._backup_task: asyncio.Task | None = None
        self.last_backup: dict = self._read_backup_status()
        self._lock = asyncio.Lock()

    def seed_participant(self) -> None:
        """Give the image archive the reconciliation the last backup recorded (it survives a restart)."""
        archive = self.participant()
        if archive and isinstance(self.last_backup.get("image_archive"), dict):
            archive.last_reconciliation = self.last_backup["image_archive"]

    def start(self) -> None:
        if self._backup_task is None and self.cfg.backup.enabled:
            self._backup_task = asyncio.create_task(self._backup_loop(), name="backup")

    def reschedule_backup(self) -> None:
        """Pick up a live backup.at / keep_days change on the next wait."""
        if self._backup_task is not None:
            self._backup_task.cancel()
            self._backup_task = None
        self.start()

    async def stop(self) -> None:
        if self._backup_task:
            self._backup_task.cancel()
            await asyncio.gather(self._backup_task, return_exceptions=True)
        self._backup_task = None

    def status(self) -> dict:
        """What /maintenance reports under ``backup``."""
        return {**self.last_backup, "enabled": self.cfg.backup.enabled, "dir": self.cfg.backup.dir}

    @property
    def _backup_status_file(self) -> Path:
        return self.cfg.data_dir / "backup-status.json"

    def _read_backup_status(self) -> dict:
        try:
            return json.loads(self._backup_status_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def next_backup_at(self, now: float) -> float:
        hour, minute = (int(x) for x in self.cfg.backup.at.split(":"))
        t = time.localtime(now)
        target = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, minute, 0, 0, 0, -1))
        return target if target > now else time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, hour, minute, 0, 0, 0, -1))

    async def _backup_loop(self) -> None:
        # Catch up at start if the last good backup is more than a day old (the tower was off at backup time).
        if time.time() - self.last_backup.get("ok_at", 0) > 26 * 3600:
            await asyncio.sleep(300)
            await self._backup_logged()
        while True:
            await asyncio.sleep(max(1.0, self.next_backup_at(time.time()) - time.time()))
            await self._backup_logged()

    async def _backup_logged(self) -> None:
        try:
            await self.backup()
        except asyncio.CancelledError as cancel:
            # A cancel that came while a failed backup's audit record was being written: its context is the failure.
            if isinstance(cancel.__context__, Exception):
                self._record_failure(cancel.__context__)
            raise
        except BackupFailed:
            pass    # `backup` has recorded it
        except Exception as e:  # noqa: BLE001 - keep the loop alive; the failure is in the status and metrics
            self._record_failure(e)
        raise_pending_cancel()  # whatever the backup made of it, a cancelled loop never sleeps on (#1233)

    def _record_failure(self, error: Exception) -> None:
        log.error("backup failed", exc_info=error)
        self.last_backup = {**self.last_backup, "error": f"{type(error).__name__}: {error}", "error_at": time.time()}
        self._write_backup_status()

    def _write_backup_status(self) -> None:
        try:
            self._backup_status_file.write_text(json.dumps(self.last_backup, indent=2), encoding="utf-8")
        except OSError:
            log.warning("could not write %s", self._backup_status_file)

    async def backup(self, *, context=None) -> dict:
        """Online copy of the SQLite database plus transcripts and project config into backup.dir/<date>, then
        delete dated folders older than keep_days."""
        async with self._lock:
            scheduled = context is None
            context = context or audit_context.AuditContext("system", "system", "", "maintenance")
            async with operation_audit.async_operation(self.db, context, uuid.uuid4().hex, "maintenance.backup",
                                           {"trigger": "scheduled" if scheduled else "manual"},
                                           scheduled=scheduled) as audit:
                try:
                    result = await asyncio.to_thread(self._backup_sync, time.time())
                except BackupFailed as e:
                    self._record_failure(e)
                    raise
                archive = self.participant()
                if archive and archive.enabled:
                    # Image failures are warnings: the already-verified SQLite snapshot remains a successful backup.
                    try:
                        result["image_archive"] = await asyncio.to_thread(archive.reconcile)
                    except Exception as e:  # noqa: BLE001 - report archive health without invalidating the snapshot
                        result["image_archive"] = {"enabled": True, "errors": 1, "warnings": [str(e)]}
                self.last_backup = result
                self._write_backup_status()
                log.info("backup written to %s (%d bytes)", result["path"], result["bytes"])
                if result.get("missing"):
                    log.warning("the backup %s is incomplete: it lacks %s", result["path"], ", ".join(result["missing"]))
                audit["removed"] = len(result.get("removed", []))
            return result

    def _backup_sync(self, now: float) -> dict:
        root = Path(self.cfg.backup.dir)
        dest = root / time.strftime("%Y-%m-%d", time.localtime(now))
        tmp = root / (dest.name + ".partial")
        self._main_store(lambda main: main.check_place())
        _go_on_with_replacing(root)
        _check_own_folder(dest)   # before any work, so a folder in the way costs nothing; today's good backup
        _clear_own_folder(tmp)    # stays until its replacement is complete
        tmp.mkdir(parents=True)
        (tmp / BACKUP_MARKER).write_text("agent-harness backup\n", encoding="utf-8")
        seen = _look(root, but=tmp)
        today = seen.get(dest, _Seen())
        if today.why:
            raise RuntimeError(f"{dest} is in the way and {today.why}. Move or rename it")
        db_copy = tmp / "harness.sqlite3"
        self._backup_db(db_copy)
        warnings = [f"Earlier backup left out, neither removed nor replaced: {folder} {this.why}"
                    for folder, this in seen.items() if this.why]
        missing: list[str] = []     # by the name that each has in a backup (`record`)
        try:
            member_key = snapshot_key(self.cfg, root, db_copy, warnings)
        except (OSError, ValueError) as e:
            member_key = None
            warnings.append(f"Member key backup skipped: {e}; members may need to re-add their API keys after restore.")
        for warning in warnings:
            log.warning(warning)
        if member_key:
            log.warning(WARNING)
        app_stores = self._backup_app_stores(tmp / "apps", warnings, missing, seen)
        if not member_key and keys_stored(db_copy):
            missing.append(KEY_FILE)
        transcript_archives = self._archive_transcripts(
            storage.transcripts_dir(self.cfg, OWNER_USER_ID), tmp / "transcripts.zip", warnings, owner=True)
        transcript_archives += self._backup_other_transcripts(tmp / "transcripts", warnings)
        config = tmp / "config"
        config.mkdir()
        # The configuration this daemon runs with (restore writes back to the same directory). Installed from the
        # wheel there is no checkout config/ at all (#334).
        for name in ("harness.yaml", "harness.local.yaml", "projects.yaml"):
            if (self.cfg.config_dir / name).exists():
                shutil.copy2(self.cfg.config_dir / name, config / name)
        managed = ManagedStore(self.cfg.data_dir)
        for path in managed.overlay_files():
            shutil.copy2(path, tmp / path.name)
        self._backup_audit(tmp)
        record.write(tmp, missing)
        lacks = frozenset(missing) - {KEY_FILE}
        if today.sound and (worse := sorted(lacks - today.lacks)):
            raise BackupFailed(409, f"today's backup {dest} stays, because the new one lacks {', '.join(worse)}. The new "
                                    f"one is in {tmp} until the next backup of the same day, or until it is older than "
                                    f"backup.keep_days. {' '.join(warnings)}", code="backup_incomplete")
        if dest not in seen and _entry_kind(dest) != "absent":
            raise RuntimeError(f"{dest} is in the way: it was not there when this backup began")
        _put_in_place(tmp, dest)
        seen[dest] = _Seen(own=True, main=True, sound=True, lacks=lacks)

        removed = self._prune_old_backups(root, dest, now - self.cfg.backup.keep_days * 86400, seen)
        size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())
        return {"ok_at": now, "path": str(dest), "bytes": size, "removed": removed, "error": "",
                "app_stores": app_stores, "transcript_archives": transcript_archives, "warnings": warnings,
                "missing": missing,
                "member_key_path": str(member_key) if member_key else ""}

    def _backup_audit(self, tmp: Path) -> None:
        """Snapshot the config audit trail's stable prefix (#469). Absent is fine; unusable fails the backup."""
        try:
            data = stable_prefix(Path(self.cfg.data_dir) / AUDIT_FILE)
        except AuditError as e:
            raise RuntimeError(f"{AUDIT_FILE} backup failed: {e}") from None
        if data is not None:
            (tmp / AUDIT_FILE).write_bytes(data)

    @staticmethod
    def _skip_transcript_link(path: Path, warnings: list[str]) -> bool:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        if storage.is_reparse_point(path):
            warnings.append(f"Skipped transcript link: {path}")
            return True
        return False

    def _transcript_files(self, root: Path, warnings: list[str]):
        # Check ancestors within storage, but allow OS redirects above the configured data directory.
        data_root = Path(self.cfg.data_dir).absolute()
        absolute_root = root.absolute()
        for path in reversed((absolute_root, *absolute_root.parents)):
            if path.is_relative_to(data_root) and self._skip_transcript_link(path, warnings):
                return
        if not root.is_dir():
            return
        yield from self._walk_transcripts(root, warnings)

    def _walk_transcripts(self, folder: Path, warnings: list[str]):
        for path in sorted(folder.iterdir()):
            if self._skip_transcript_link(path, warnings):
                continue
            if path.is_dir():
                yield from self._walk_transcripts(path, warnings)
            elif path.is_file():
                yield path

    def _archive_transcripts(self, root: Path, dest: Path, warnings: list[str], *, owner=False) -> int:
        import zipfile

        try:
            files = iter(self._transcript_files(root, warnings))
            first = next(files, None)
            if first is None and not owner:
                return 0
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
                if first is not None:
                    archive.write(first, first.relative_to(root).as_posix())
                for path in files:
                    archive.write(path, path.relative_to(root).as_posix())
            return 1
        except Exception as e:  # noqa: BLE001 - secondary archives must not invalidate the database snapshot
            if owner:
                raise
            dest.unlink(missing_ok=True)
            warnings.append(f"Transcript archive failed for {root}: {type(e).__name__}: {e}")
            return 0

    def _backup_other_transcripts(self, dest: Path, warnings: list[str]) -> int:
        count = 0
        for account in self.db.accounts.list_accounts():
            user_id = account["user_id"]
            if user_id != OWNER_USER_ID:
                count += self._archive_transcripts(storage.transcripts_dir(self.cfg, user_id),
                                                   dest / "users" / f"{user_id}.zip", warnings)
        root, erasing = Path(self.cfg.data_dir) / "apps", self.db.apps.apps_erasing()
        if self._skip_transcript_link(root, warnings) or not root.is_dir():
            return count
        for folder in sorted(root.iterdir()):
            try:
                app_dir(self.cfg.data_dir, folder.name)
            except ValueError:
                continue
            if folder.name in erasing:      # `_backup_app_stores` has said so
                continue
            count += self._archive_transcripts(storage.transcripts_dir(self.cfg, OWNER_USER_ID, folder.name),
                                               dest / "apps" / f"{folder.name}.zip", warnings)
        return count

    def _main_store(self, use) -> None:
        """``use`` the main store, which must be in its place: another file there isn't this server's."""
        try:
            use(getattr(self.db, "main", self.db))
        except NoCopy as e:
            todo = f". {STORE_MOVED}" if isinstance(e, StoreMoved) else ""
            raise BackupFailed(503, f"no backup was made, because the main store can't be copied: {e}{todo}",
                               code="main_store_unavailable") from e

    def _backup_db(self, db_copy: Path) -> None:
        self._main_store(lambda main: main.copy_to(db_copy))

    def _backup_app_stores(self, dest: Path, warnings: list[str], missing: list[str],
                           seen: dict[Path, _Seen]) -> int:
        """Every App's store, one file per App: `apps/<app_id>.sqlite3` (#330 decision 6). Returns how many. An App whose
        folder is being removed is left out, so that no new copy is made of what is to go. A store that is missing, was
        exchanged while the server runs, or can't be read is named in `missing`."""
        if not hasattr(self.db, "stores_due"):      # a lone Database has no App stores
            return 0
        count, erasing, before = 0, self.db.apps.apps_erasing(), self._stores_before(seen)
        dest.mkdir()
        for app_id in sorted(self.db.stores_due() | before):
            if app_id in erasing:
                log.info("App %s is being erased: its store and transcripts are not backed up", app_id)
                continue
            copy = dest / f"{app_id}.sqlite3"
            try:
                if self.db.copy_store(app_id, copy):
                    count += 1
                    continue
                if app_id not in before:
                    continue
                why = "it is missing, though an earlier backup has it"
            except StoreUnread as e:
                why = str(e)
            for end in ("", "-journal", "-wal", "-shm"):
                copy.with_name(copy.name + end).unlink(missing_ok=True)
            if self._erased(app_id):    # meanwhile
                continue
            logged = self.db.unread(app_id)     # with the reason, once
            log.warning("Store of App %s not backed up%s", app_id, "" if logged else f": {storage.readable(why)}")
            warnings.append(f"Store of App {app_id} not backed up: {why}")
            missing.append(record.store_item(app_id))
        if not any(dest.iterdir()):
            dest.rmdir()
        return count

    def _erased(self, app_id: str) -> bool:
        """Whether App `app_id` was erased or is being erased."""
        if app_id == WEB_APP_ID:
            return False
        key = self.db.credentials.get_api_key(app_id)
        return app_id in self.db.apps.apps_erasing() or bool(key and key["erased_at"])

    def _stores_before(self, seen: dict[Path, _Seen]) -> set[str]:
        """The Apps whose store an earlier backup has or lacks, without those that were erased. After a restart nothing else
        tells that an App whose whole folder is gone had a store."""
        found = set()
        for backup in _finished(seen):
            found |= {item.removeprefix("apps/").removesuffix(".sqlite3") for item in seen[backup].stores | seen[backup].lacks
                      if item.endswith(".sqlite3")}
        return {app_id for app_id in found if app_id != WEB_APP_ID and self.db.credentials.get_api_key(app_id)
                and not self._erased(app_id)}

    @staticmethod
    def _prune_old_backups(root: Path, dest: Path, cutoff: float, seen: dict[Path, _Seen] | None = None) -> list:
        """Remove the backup's own dated folders (and stale ``.partial`` ones) older than ``cutoff`` (#1103), but none that is
        ``_still_needed`` or was left out. While one that isn't older is left out, none goes: it may lack a store."""
        seen, removed = _look(root) if seen is None else seen, []
        if any(this.why and (_day(path) or 0) >= cutoff for path, this in seen.items()):
            log.info("backup pruning keeps all: a backup within backup.keep_days was left out")
            return removed
        needed = _still_needed(seen, dest, cutoff)
        for old in sorted(seen):
            if old == dest or seen[old].why or (_day(old) or 0) >= cutoff or _entry_kind(old) != "dir":
                continue
            if old in needed:
                log.info("backup pruning keeps %s: a later backup lacks a store", old)
                continue
            if not seen[old].own:
                log.warning("backup pruning left %s: it holds neither harness.sqlite3 nor %s", old, BACKUP_MARKER)
                continue
            _remove_backup(old)
            removed.append(old.name)
        return removed
