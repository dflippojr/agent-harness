"""The nightly backup: the module's service (#334; docs/modules.md).

Online copy of the SQLite databases plus transcripts and project config into ``backup.dir/<date>``, then pruning of
the backup's own dated folders older than ``backup.keep_days`` (#1103, ``_prune_old_backups``). It was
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
import stat
import time
import uuid
from pathlib import Path

from harness.modules import (APP_STORE_FILE, OWNER_USER_ID, ManagedStore, app_dir, backup_sqlite,
                             remove_tree, storage, operation_audit, audit_context, raise_pending_cancel)

from .audit import AUDIT_FILE, AuditError, stable_prefix
from .member_key import WARNING, snapshot_key

log = logging.getLogger("harness.backup")

# A backup's own folder (#1103 decision): exactly YYYY-MM-DD or YYYY-MM-DD.partial, holding the database copy or the
# marker the backup writes before anything else. Pruning leaves everything else under backup.dir alone.
BACKUP_MARKER = ".harness-backup"
_BACKUP_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(\.partial)?", re.ASCII)


def _entry_kind(path: Path) -> str:
    """``absent``, ``dir``, ``file``, ``link`` or ``other`` for ``path`` itself, from one ``os.lstat`` (#1103).

    The only way this module decides what a backup path is: nothing here follows a link. A symlink, or on Windows any
    reparse point (a junction, a mount point), is ``link``; a path that does not exist, or whose parent does not, is
    ``absent``.
    """
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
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


def _check_own_folder(path: Path) -> bool:
    """Whether today's folder ``path`` exists and may be replaced: absent is fine, as is one the backup made or an
    empty real folder. Anything else with that exact name (a user's folder, a link) fails the backup (#1103)."""
    kind = _entry_kind(path)
    if kind == "absent":
        return False
    if kind == "dir" and (_is_own_backup(path) or not any(path.iterdir())):
        return True
    raise RuntimeError(f"{path} is in the way and is not a backup this daemon made; move or rename it "
                       f"(a backup folder holds harness.sqlite3 or {BACKUP_MARKER})")


def _clear_own_folder(path: Path) -> None:
    """Remove today's folder before writing it again, but only one ``_check_own_folder`` allows."""
    if _check_own_folder(path):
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
                result = await asyncio.to_thread(self._backup_sync, time.time())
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
                audit["removed"] = len(result.get("removed", []))
            return result

    def _backup_sync(self, now: float) -> dict:
        root = Path(self.cfg.backup.dir)
        dest = root / time.strftime("%Y-%m-%d", time.localtime(now))
        tmp = root / (dest.name + ".partial")
        _check_own_folder(dest)   # before any work, so a folder in the way costs nothing; today's good backup
        _clear_own_folder(tmp)    # stays until its replacement is complete
        tmp.mkdir(parents=True)
        (tmp / BACKUP_MARKER).write_text("agent-harness backup\n", encoding="utf-8")
        db_copy = tmp / "harness.sqlite3"
        self._backup_db(db_copy)
        warnings: list[str] = []
        try:
            member_key = snapshot_key(self.cfg, root, db_copy, warnings)
        except (OSError, ValueError) as e:
            member_key = None
            warnings.append(f"Member key backup skipped: {e}; members may need to re-add their API keys after restore.")
        for warning in warnings:
            log.warning(warning)
        if member_key:
            log.warning(WARNING)
        app_stores = self._backup_app_stores(tmp / "apps", warnings)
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
        _clear_own_folder(dest)
        tmp.rename(dest)

        removed = self._prune_old_backups(root, dest, now - self.cfg.backup.keep_days * 86400)
        size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())
        return {"ok_at": now, "path": str(dest), "bytes": size, "removed": removed, "error": "",
                "app_stores": app_stores, "transcript_archives": transcript_archives, "warnings": warnings,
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

    def _backup_db(self, db_copy: Path) -> None:
        backup_sqlite(self.cfg.db_path, db_copy)

    def _backup_app_stores(self, dest: Path, warnings: list[str]) -> int:
        """Every App's store, one file per App: `apps/<app_id>.sqlite3` (#330 decision 6). Returns how many. An App whose
        folder is being removed is left out, so that no new copy is made of what is to go. So is a store that was
        exchanged while the server runs: to read it could write the old one's last writes into it."""
        root, count, erasing = Path(self.cfg.data_dir) / "apps", 0, self.db.apps.apps_erasing()
        for folder in sorted(root.iterdir()) if root.is_dir() else ():
            try:
                store = app_dir(self.cfg.data_dir, folder.name) / APP_STORE_FILE
            except ValueError:  # not an App's folder
                continue
            if folder.name in erasing:
                log.info("App %s is being erased: its store and transcripts are not backed up", folder.name)
                continue
            if store.is_file():
                if (why := self.db.unread(folder.name, again=True)) and why.exchanged:
                    log.warning("Store of App %s not backed up: it must not be opened before the next start", folder.name)
                    warnings.append(f"Store of App {folder.name} not backed up: {why}")
                    continue
                dest.mkdir(exist_ok=True)
                backup_sqlite(store, dest / f"{folder.name}.sqlite3")
                count += 1
        return count

    @staticmethod
    def _prune_old_backups(root: Path, dest: Path, cutoff: float) -> list:
        """Remove the backup's own dated folders (and stale ``.partial`` ones) older than ``cutoff`` (#1103)."""
        removed = []
        for old in sorted(root.iterdir()):
            match = _BACKUP_NAME.fullmatch(old.name)
            if match is None or old == dest or _entry_kind(old) != "dir":
                continue
            try:
                stamp = time.mktime(time.strptime(match.group(1), "%Y-%m-%d"))
            except ValueError:
                continue
            if stamp >= cutoff:
                continue
            if not _is_own_backup(old):
                log.warning("backup pruning left %s: it holds neither harness.sqlite3 nor %s", old, BACKUP_MARKER)
                continue
            remove_tree(old)
            removed.append(old.name)
        return removed
