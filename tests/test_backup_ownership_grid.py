"""Which folders the backup treats as its own (#1103, review rounds r1-r2 on #1119), as one grid.

A folder is the backup's own only when the folder itself is a real directory and ``harness.sqlite3`` or the
``.harness-backup`` marker inside it is a real file. A link or junction at any of those three names is never
evidence, and is never followed or deleted through. A missing path is absent on every OS.

Grid: {folder, harness.sqlite3, marker} x {absent, real, link} x {old folder, old .partial, today, today .partial}.
"""

import asyncio
import os
import stat
import time
from pathlib import Path

import pytest

from harness import storage
from harness.config import BackupConfig
from harness.db import Database
from harness_modules.backup import service as backup_service
from harness_modules.backup.service import BACKUP_MARKER, BackupService
from test_backup_transcripts import junction_or_symlink
from test_daemon import make_cfg

DB = "harness.sqlite3"
STATES = ("absent", "real", "link")
# (folder, harness.sqlite3, marker): the folder absent or linked has no inner states of its own.
LAYOUTS = [("absent", "-", "-"), ("link", "-", "-")] + [("real", db, mk) for db in STATES for mk in STATES]
POSITIONS = ("old", "old.partial", "today", "today.partial")


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _name(position: str) -> str:
    day = "2020-01-01" if position.startswith("old") else _today()
    return day + (".partial" if position.endswith(".partial") else "")


def _owned(layout) -> bool:
    folder, db, marker = layout
    return folder == "real" and "real" in (db, marker)


@pytest.fixture
def service(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.backup = BackupConfig(enabled=False, dir=str(tmp_path / "backups"), keep_days=14)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    yield BackupService(cfg, db)
    db.close()


def _outside(tmp_path: Path) -> Path:
    """What links point at: a directory that looks like a backup, and loose files. None of it may change."""
    outside = tmp_path / "outside"
    (outside / "dir").mkdir(parents=True)
    for name in (DB, BACKUP_MARKER, "keep.txt"):
        (outside / "dir" / name).write_bytes(b"outside " + name.encode())
        (outside / name).write_bytes(b"outside " + name.encode())
    return outside


def _snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _build(path: Path, layout, outside: Path) -> None:
    folder, db, marker = layout
    path.parent.mkdir(parents=True, exist_ok=True)
    if folder == "absent":
        return
    if folder == "link":
        junction_or_symlink(path, outside / "dir")
        return
    path.mkdir()
    (path / "keep.txt").write_bytes(b"the user's")
    for name, state in ((DB, db), (BACKUP_MARKER, marker)):
        if state == "real":
            (path / name).write_bytes(b"real " + name.encode())
        elif state == "link":
            os.symlink(outside / name, path / name)


def _untouched(path: Path, layout) -> bool:
    folder = layout[0]
    if folder == "link":
        return storage.is_reparse_point(path)
    return (path / "keep.txt").read_bytes() == b"the user's"


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("layout", LAYOUTS, ids=lambda layout: "folder={}-db={}-marker={}".format(*layout))
def test_ownership_grid(service, tmp_path, layout, position):
    outside = _outside(tmp_path)
    before = _snapshot(outside)
    root = Path(service.cfg.backup.dir)
    path = root / _name(position)
    _build(path, layout, outside)
    owned, today = _owned(layout), position.startswith("today")

    if today and layout[0] != "absent" and not owned:
        with pytest.raises(RuntimeError, match="not a backup this daemon made"):
            asyncio.run(service.backup())
        assert _untouched(path, layout)
    else:
        result = asyncio.run(service.backup())
        dest = Path(result["path"])
        assert dest.name == _today() and (dest / DB).is_file() and (dest / BACKUP_MARKER).is_file()
        assert not (root / (_today() + ".partial")).exists()
        if today:
            assert not (dest / "keep.txt").exists()     # its own folder was replaced, not merged
        elif layout[0] == "absent":
            assert not path.exists() and result["removed"] == []
        elif owned:
            assert not os.path.lexists(path) and result["removed"] == [path.name]
        else:
            assert _untouched(path, layout) and path.name not in result["removed"]
    assert _snapshot(outside) == before


@pytest.mark.parametrize("prepare", ["missing", "empty"])
def test_an_ordinary_first_backup(service, tmp_path, prepare):
    """The first backup on any OS, into a backup.dir that is missing or empty."""
    root = Path(service.cfg.backup.dir)
    if prepare == "empty":
        root.mkdir(parents=True)
    result = asyncio.run(service.backup())
    dest = Path(result["path"])
    assert dest == root / _today() and (dest / DB).is_file() and (dest / BACKUP_MARKER).is_file()
    assert result["removed"] == [] and sorted(p.name for p in root.iterdir()) == [_today()]


def test_entry_kind_reads_each_kind_without_following(tmp_path):
    outside = _outside(tmp_path)
    (tmp_path / "dir").mkdir()
    (tmp_path / "file").write_bytes(b"x")
    junction_or_symlink(tmp_path / "dirlink", outside / "dir")
    os.symlink(outside / DB, tmp_path / "filelink")
    os.symlink(tmp_path / "nowhere", tmp_path / "dangling")
    kinds = {name: backup_service._entry_kind(tmp_path / name)
             for name in ("missing", "dir", "file", "dirlink", "filelink", "dangling")}
    assert kinds == {"missing": "absent", "dir": "dir", "file": "file", "dirlink": "link", "filelink": "link",
                     "dangling": "link"}
    assert backup_service._entry_kind(tmp_path / "missing" / "deeper") == "absent"


def test_entry_kind_treats_the_windows_reparse_attribute_as_a_link(tmp_path, monkeypatch):
    """The Windows branch on any OS: a directory whose lstat carries FILE_ATTRIBUTE_REPARSE_POINT is a link."""
    real = os.stat(tmp_path)

    class Junction:
        st_mode = real.st_mode
        st_file_attributes = stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT

    class PlainDir:
        st_mode = real.st_mode
        st_file_attributes = stat.FILE_ATTRIBUTE_DIRECTORY

    real_lstat = os.lstat
    for fake, kind in ((Junction, "link"), (PlainDir, "dir")):
        # os is shared, so the fake answers only for this one path and is undone before teardown.
        with monkeypatch.context() as m:
            m.setattr(backup_service.os, "lstat",
                      lambda path, _fake=fake: _fake() if Path(path) == tmp_path else real_lstat(path))
            assert backup_service._entry_kind(tmp_path) == kind


def test_ownership_never_follows_a_link(service, tmp_path, monkeypatch):
    """Ownership and pruning decide by lstat alone: no call that follows a link (is_dir, is_file, exists, stat)."""
    root = Path(service.cfg.backup.dir)
    outside = _outside(tmp_path)
    asyncio.run(service.backup())       # today's folder exists from here on
    _build(root / "2020-01-01", ("real", "real", "absent"), outside)
    _build(root / "2020-01-02", ("link", "-", "-"), outside)
    following, removed = [], []
    monkeypatch.setattr(backup_service, "remove_tree", removed.append)   # the decision, not the removal
    for name in ("is_dir", "is_file", "exists", "stat"):
        original = getattr(Path, name)

        def spy(self, *args, _name=name, _original=original, **kwargs):
            if self.is_relative_to(root):
                following.append((_name, self.name))
            return _original(self, *args, **kwargs)
        monkeypatch.setattr(Path, name, spy)
    backup_service._is_own_backup(root / _today())
    backup_service._is_own_backup(root / "2020-01-02")
    BackupService._prune_old_backups(root, root / _today(), time.time())
    assert following == [] and removed == [root / "2020-01-01"]
