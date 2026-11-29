"""A workspace the cleanup can't remove is kept and reported, never aborting the sweep (#1066).

The sandbox runs as root, so a session's `run_shell` can leave root-owned files in its bind-mounted workspace that the
daemon user can't unlink. One such workspace used to abort every hourly cleanup. All paths here are synthetic, under
`tmp_path`; `docker` is a fake script or a missing command, never the real one, and nothing needs root.
"""

from __future__ import annotations

import asyncio
import os
import stat
import time
from pathlib import Path

import pytest

from harness import maintenance as maintenance_mod
from harness import storage
from harness.llm import Completion
from harness.manager import Manager

from test_app_stores import _session
from test_daemon import Script, make_cfg

OLD = time.time() - 30 * 86400
posix_only = pytest.mark.skipif(os.name != "posix", reason="the hand-back is for POSIX hosts (#1066)")


def _manager(tmp_path: Path, monkeypatch) -> Manager:
    async def no_docker(args, timeout=60, input_=None):
        return 0, "", ""
    monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)   # the container sweep finds no containers
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    return m


def _expired(m: Manager, sid: str, workspace: Path | None = None) -> Path:
    """A finished session past retention, with a workspace (its row may point elsewhere) and one checkpoint."""
    ws = m.cfg.workspaces_dir / sid
    (ws / "out").mkdir(parents=True)
    (ws / "out" / "result.txt").write_text("x")
    m.db.sessions.insert_session(_session(sid, workspace=str(workspace or ws), created_at=OLD, updated_at=OLD))
    m.db.sessions.add_checkpoint(sid, 1, "a" * 40, "b" * 40, "main")
    (storage.checkpoints_dir(m.cfg, "owner") / sid).mkdir(parents=True)
    return ws


def _orphan(m: Manager, name: str) -> Path:
    path = m.cfg.workspaces_dir / name
    (path / "out").mkdir(parents=True)
    old = time.time() - 7200
    os.utime(path, (old, old))
    return path


def _refuse(monkeypatch, refused: set[str]) -> list[Path]:
    """remove_tree raises PermissionError for the named directories, as it does on a root-owned file."""
    real = maintenance_mod.remove_tree
    calls: list[Path] = []

    def remove_tree(path):
        calls.append(Path(path))
        if Path(path).name in refused:
            raise PermissionError(13, "Permission denied", str(Path(path) / "out"))
        real(path)
    monkeypatch.setattr(maintenance_mod, "remove_tree", remove_tree)
    return calls


def _cleanup(m: Manager) -> tuple[dict, dict]:
    full: dict = {}
    real_workspaces = m.maintenance._workspaces

    def capture(now, report):
        full.update(report=report)
        real_workspaces(now, report)
    m.maintenance._workspaces = capture
    counts = asyncio.run(m.maintenance.cleanup())
    return counts, full["report"]


def test_an_undeletable_workspace_is_kept_and_the_sweep_goes_on(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        bad, good = _expired(m, "aaa-bad"), _expired(m, "zzz-good")   # the failing one sorts first
        _refuse(monkeypatch, {"aaa-bad"})
        counts, report = _cleanup(m)                                  # returns normally

        assert report["workspaces_removed"] == ["zzz-good"] and not good.exists()
        (kept,) = report["kept"]
        assert kept["session"] == "aaa-bad"
        assert "PermissionError" in kept["reason"] and "Permission denied" in kept["reason"]
        assert counts["kept"] == 1 and counts["workspaces_removed"] == 1
        assert m.maintenance.last_report == counts                    # the report still lands
        row = m.db.sessions.get_session("aaa-bad")
        assert row["workspace_removed"] == 0 and bad.exists()
        assert [c["turn"] for c in m.db.sessions.checkpoints("aaa-bad", hidden=None)] == [1]
        assert (storage.checkpoints_dir(m.cfg, "owner") / "aaa-bad").is_dir()
        assert m.db.sessions.get_session("zzz-good")["workspace_removed"] == 1
        assert not m.db.sessions.checkpoints("zzz-good", hidden=None)
    finally:
        m.db.close()


def test_an_undeletable_orphan_is_kept_and_the_sweep_goes_on(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        bad, good = _orphan(m, "aaa-orphan"), _orphan(m, "zzz-orphan")
        _refuse(monkeypatch, {"aaa-orphan"})
        _, report = _cleanup(m)

        assert report["orphans_removed"] == ["zzz-orphan"] and not good.exists()
        (kept,) = report["kept"]
        assert kept["session"] == "aaa-orphan" and "PermissionError" in kept["reason"] and bad.exists()
    finally:
        m.db.close()


def test_a_workspace_outside_the_account_root_is_reported_kept(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        outside = tmp_path / "elsewhere" / "escape1"
        outside.mkdir(parents=True)
        ws = _expired(m, "escape1", workspace=outside)
        _, report = _cleanup(m)

        assert report["workspaces_removed"] == []
        assert report["kept"] == [{"session": "escape1", "reason": "workspace path escapes the account root"}]
        assert outside.exists() and ws.exists() and m.db.sessions.get_session("escape1")["workspace_removed"] == 0
    finally:
        m.db.close()


# The hand-back (POSIX): a fake `docker` on PATH records its arguments.
def _fake_docker(tmp_path: Path, monkeypatch, *, exit_code: int = 0) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    log = tmp_path / "docker-calls.txt"
    script = bindir / "docker"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\necho "fake docker failed" >&2\n'
                      f"[ {exit_code} -eq 0 ] && exit 0\nexit {exit_code}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bindir))
    return log


def _foreign(monkeypatch) -> tuple[int, int]:
    """Make every file look owned by someone else: the daemon pretends to be another uid."""
    ids = (os.getuid() + 1, os.getgid() + 1) if hasattr(os, "getuid") else (1, 1)
    monkeypatch.setattr(maintenance_mod, "_daemon_ids", lambda: ids)
    return ids


@posix_only
def test_a_foreign_owned_workspace_is_handed_back_then_removed(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "rooty")
        uid, gid = _foreign(monkeypatch)
        log = _fake_docker(tmp_path, monkeypatch)
        state = {"handed_back": False}
        real = maintenance_mod.remove_tree
        calls: list[Path] = []

        def remove_tree(path):
            calls.append(Path(path))
            if Path(path) == ws and not state["handed_back"]:
                state["handed_back"] = log.exists()      # refuses until docker has run
                if not state["handed_back"]:
                    raise PermissionError(13, "Permission denied", str(ws / "out"))
            real(path)
        monkeypatch.setattr(maintenance_mod, "remove_tree", remove_tree)
        _, report = _cleanup(m)

        assert log.read_text().splitlines() == [
            f"run --rm --network none --mount type=bind,source={ws.resolve()},target=/w {m.cfg.sandbox.image} "
            f"chown -R {uid}:{gid} /w"]
        assert calls.count(ws) == 2                       # the first try, then exactly one retry
        assert report["workspaces_removed"] == ["rooty"] and report["kept"] == [] and not ws.exists()
        assert m.db.sessions.get_session("rooty")["workspace_removed"] == 1
    finally:
        m.db.close()


@posix_only
@pytest.mark.parametrize("docker", ["fails", "missing"])
def test_a_failed_or_missing_docker_keeps_the_workspace(tmp_path, monkeypatch, docker):
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "rooty")
        _foreign(monkeypatch)
        if docker == "fails":
            log = _fake_docker(tmp_path, monkeypatch, exit_code=1)
        else:
            (tmp_path / "emptybin").mkdir()
            monkeypatch.setenv("PATH", str(tmp_path / "emptybin"))
            log = None
        calls = _refuse(monkeypatch, {"rooty"})
        _, report = _cleanup(m)

        (kept,) = report["kept"]
        assert kept["session"] == "rooty" and "hand" in kept["reason"]
        if log is not None:
            assert len(log.read_text().splitlines()) == 1 and "fake docker failed" in kept["reason"]
        assert calls.count(ws) == 1                       # no retry after a failed hand-back
        assert ws.exists() and m.db.sessions.get_session("rooty")["workspace_removed"] == 0
        assert m.db.sessions.checkpoints("rooty", hidden=None)
    finally:
        m.db.close()


@posix_only
def test_a_path_outside_the_workspace_root_never_reaches_docker(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        _foreign(monkeypatch)
        log = _fake_docker(tmp_path, monkeypatch)
        outside = tmp_path / "elsewhere" / "victim"
        (outside / "out").mkdir(parents=True)
        root = m.cfg.workspaces_dir
        root.mkdir(parents=True, exist_ok=True)
        _refuse(monkeypatch, {"victim", "link"})
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(outside, root)
        link = root / "link"
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(link, root)
        assert not log.exists() and outside.exists()
    finally:
        m.db.close()


@posix_only
def test_a_tree_the_daemon_owns_is_not_handed_back(tmp_path, monkeypatch):
    """A PermissionError on files the daemon already owns is not the sandbox's doing: docker is not run."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "mine")
        log = _fake_docker(tmp_path, monkeypatch)
        _refuse(monkeypatch, {"mine"})
        _, report = _cleanup(m)
        assert not log.exists() and report["kept"][0]["session"] == "mine" and ws.exists()
    finally:
        m.db.close()


def test_windows_and_macos_hosts_never_hand_back(monkeypatch):
    monkeypatch.setattr(maintenance_mod.sys, "platform", "darwin")
    assert maintenance_mod._daemon_ids() is None
    monkeypatch.setattr(maintenance_mod.sys, "platform", "win32")
    assert maintenance_mod._daemon_ids() is None
    monkeypatch.setattr(maintenance_mod.sys, "platform", "linux")
    assert maintenance_mod._daemon_ids() == ((os.getuid(), os.getgid()) if hasattr(os, "getuid") else None)


@posix_only
def test_a_linked_workspace_root_never_reaches_docker(tmp_path, monkeypatch):
    """A member's `workspaces` folder that is a link elsewhere is no root to hand back under."""
    m = _manager(tmp_path, monkeypatch)
    try:
        _foreign(monkeypatch)
        log = _fake_docker(tmp_path, monkeypatch)
        real_root = tmp_path / "elsewhere"
        (real_root / "orphan" / "out").mkdir(parents=True)
        linked = tmp_path / "linked-workspaces"
        linked.symlink_to(real_root, target_is_directory=True)
        _refuse(monkeypatch, {"orphan"})
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(linked / "orphan", linked)
        assert not log.exists() and (real_root / "orphan").exists()
    finally:
        m.db.close()


@posix_only
def test_remove_workspace_without_hand_back_raises_and_marks_nothing(tmp_path, monkeypatch):
    """Deleting a chat runs on the event loop, so it never starts the hand-back's container: the error propagates as
    before, and the session is left for the scheduled cleanup."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "chat1")
        _foreign(monkeypatch)
        log = _fake_docker(tmp_path, monkeypatch)
        _refuse(monkeypatch, {"chat1"})
        with pytest.raises(PermissionError):
            m.maintenance.remove_workspace("chat1", hand_back=False)
        assert not log.exists() and ws.exists()
        assert m.db.sessions.get_session("chat1")["workspace_removed"] == 0
        assert m.db.sessions.checkpoints("chat1", hidden=None)
    finally:
        m.db.close()
