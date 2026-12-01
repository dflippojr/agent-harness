"""Backup pruning removes only the backup's own dated folders (#1103), on temporary data only.

The rule (owner decision on #1103): a folder under ``backup.dir`` is the backup's own when its name is exactly
``YYYY-MM-DD`` or ``YYYY-MM-DD.partial`` and it holds ``harness.sqlite3`` or the ``.harness-backup`` marker the
backup writes first. Anything else is left alone.
"""

import asyncio
import logging
import time
from pathlib import Path

import pytest

from harness import storage
from harness.config import BackupConfig
from harness.db import Database
from harness_modules.backup.service import BACKUP_MARKER, BackupService
from test_backup_transcripts import junction_or_symlink
from test_daemon import make_cfg


@pytest.fixture
def service(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.backup = BackupConfig(enabled=False, dir=str(tmp_path / "backups"), keep_days=14)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    yield BackupService(cfg, db)
    db.close()


def _folder(service, name: str, *files: str):
    path = Path(service.cfg.backup.dir) / name
    path.mkdir(parents=True)
    for file in files:
        (path / file).write_bytes(b"x")
    return path


def test_prune_leaves_folders_the_backup_did_not_create(tmp_path):
    """The issue's reproduction, as written there."""
    cfg = make_cfg(tmp_path)
    cfg.backup = BackupConfig(enabled=False, dir=str(tmp_path / "backups"), keep_days=14)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    mine = tmp_path / "backups" / "2020-01-01 photos"
    mine.mkdir(parents=True)
    (mine / "holiday.jpg").write_bytes(b"not a backup")
    result = asyncio.run(BackupService(cfg, db).backup())
    db.close()
    assert mine.exists() and "2020-01-01 photos" not in result["removed"]


@pytest.mark.parametrize("name", [
    "2020-01-01 photos", "2020-01-01-old", "2020-01-01.partial.bak", "2020-01-01.zip", "2020-1-01",
    "2020-02-30", "20200101", "x2020-01-01",
])
def test_prune_leaves_folders_whose_name_is_not_exactly_a_date(service, name):
    # Even with the database file inside: the name alone rules them out.
    folder = _folder(service, name, "harness.sqlite3", BACKUP_MARKER)
    result = asyncio.run(service.backup())
    assert folder.is_dir() and name not in result["removed"]


@pytest.mark.parametrize("name", ["2020-01-01", "2020-01-01.partial"])
def test_prune_leaves_exact_named_folders_without_backup_files(service, name, caplog):
    folder = _folder(service, name, "holiday.jpg")
    with caplog.at_level(logging.WARNING, logger="harness.backup"):
        result = asyncio.run(service.backup())
    assert (folder / "holiday.jpg").is_file() and name not in result["removed"]
    assert any(name in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("name,files", [
    ("2020-01-01", ("harness.sqlite3",)),
    ("2020-01-02", ("harness.sqlite3", BACKUP_MARKER)),
    ("2020-01-03", (BACKUP_MARKER,)),
    ("2020-01-04.partial", (BACKUP_MARKER,)),          # a backup that died before writing the database
    ("2020-01-05.partial", ("harness.sqlite3",)),      # a partial from before the marker existed
])
def test_prune_removes_old_backups_and_stale_partials(service, name, files):
    folder = _folder(service, name, *files)
    result = asyncio.run(service.backup())
    assert not folder.exists() and name in result["removed"]


def test_prune_keeps_backups_within_keep_days(service):
    recent = time.strftime("%Y-%m-%d", time.localtime(time.time() - 3 * 86400))
    kept = _folder(service, recent, "harness.sqlite3", BACKUP_MARKER)
    kept_partial = _folder(service, recent + ".partial", BACKUP_MARKER)
    result = asyncio.run(service.backup())
    assert kept.is_dir() and kept_partial.is_dir()
    assert recent not in result["removed"] and recent + ".partial" not in result["removed"]


def test_backup_writes_marker_into_its_folder(service):
    result = asyncio.run(service.backup())
    assert (Path(result["path"]) / BACKUP_MARKER).is_file()


def test_marker_is_written_before_the_database(service, monkeypatch):
    """A backup that dies copying the database leaves a .partial that a later run can prune."""
    seen = []

    def failing_copy(db_copy):
        seen.append((db_copy.parent / BACKUP_MARKER).is_file())
        raise RuntimeError("disk full")

    monkeypatch.setattr(service, "_backup_db", failing_copy)
    with pytest.raises(RuntimeError):
        asyncio.run(service.backup())
    assert seen == [True]


def test_prune_does_not_follow_a_dated_link(service, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "harness.sqlite3").write_bytes(b"x")
    (elsewhere / BACKUP_MARKER).write_bytes(b"x")
    root = tmp_path / "backups"
    root.mkdir()
    junction_or_symlink(root / "2020-01-01", elsewhere)
    result = asyncio.run(service.backup())
    assert storage.is_reparse_point(root / "2020-01-01") and (elsewhere / "harness.sqlite3").is_file()
    assert "2020-01-01" not in result["removed"]


def _today() -> str:
    return time.strftime("%Y-%m-%d")


@pytest.mark.parametrize("suffix", ["", ".partial"])
def test_backup_refuses_a_foreign_folder_named_today(service, suffix):
    """Today's exact name is in the way: the backup fails and deletes nothing, rather than wiping it."""
    folder = _folder(service, _today() + suffix, "holiday.jpg")
    with pytest.raises(RuntimeError, match="not a backup this daemon made"):
        asyncio.run(service.backup())
    assert (folder / "holiday.jpg").is_file()
    assert not (Path(service.cfg.backup.dir) / (_today() + ".partial" if not suffix else _today())).exists()


def test_backup_refuses_a_link_named_today(service, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "harness.sqlite3").write_bytes(b"keep")
    root = tmp_path / "backups"
    root.mkdir()
    junction_or_symlink(root / _today(), elsewhere)
    with pytest.raises(RuntimeError, match="not a backup this daemon made"):
        asyncio.run(service.backup())
    assert (elsewhere / "harness.sqlite3").read_bytes() == b"keep"


@pytest.mark.parametrize("files", [(), ("harness.sqlite3",), (BACKUP_MARKER,)])
@pytest.mark.parametrize("suffix", ["", ".partial"])
def test_backup_replaces_its_own_or_an_empty_folder_named_today(service, suffix, files):
    folder = _folder(service, _today() + suffix, *files)
    (folder / "stale.txt").write_bytes(b"x") if files else None
    result = asyncio.run(service.backup())
    dest = Path(result["path"])
    assert dest.name == _today() and (dest / BACKUP_MARKER).is_file() and not (dest / "stale.txt").exists()
    assert not (Path(service.cfg.backup.dir) / (_today() + ".partial")).exists()


def test_a_second_backup_the_same_day_replaces_the_first(service):
    first = asyncio.run(service.backup())
    second = asyncio.run(service.backup())
    assert first["path"] == second["path"] and (Path(second["path"]) / "harness.sqlite3").is_file()


def test_a_failed_second_backup_keeps_the_first(service, monkeypatch):
    """Today's good backup survives until its replacement is complete (automated review on #1119)."""
    first = Path(asyncio.run(service.backup())["path"])
    before = (first / "harness.sqlite3").read_bytes()

    def failing_copy(db_copy):
        raise RuntimeError("disk full")

    monkeypatch.setattr(service, "_backup_db", failing_copy)
    with pytest.raises(RuntimeError, match="disk full"):
        asyncio.run(service.backup())
    assert (first / "harness.sqlite3").read_bytes() == before


def test_a_foreign_partial_keeps_todays_backup(service):
    first = Path(asyncio.run(service.backup())["path"])
    foreign = _folder(service, _today() + ".partial", "holiday.jpg")
    with pytest.raises(RuntimeError, match="not a backup this daemon made"):
        asyncio.run(service.backup())
    assert (first / "harness.sqlite3").is_file() and (foreign / "holiday.jpg").is_file()
