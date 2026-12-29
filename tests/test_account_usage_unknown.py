"""An account folder that can't be looked at is no empty folder: its size is unknown, and the disk quota says so.

Whatever needs no disk still works for that account, and every account that could be measured before still is."""
from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from harness import disk_watch, storage
from harness.accounts import AccountService
from harness.fileops import ToolError
from harness.principal import OWNER_USER_ID
from harness.storage import account_usage_bytes, ensure_user_dirs, repos_dir, workspaces_dir
from test_cli_domains import posix_permissions
from test_daemon import make_cfg
from test_household import ALICE, H, OWNER, PREFIX, create_member, household
from test_policy_paths import ACCESS_DENIED, _link_dir, _windows_host
from test_quota_scan_offload import make_runner

UNKNOWN = "disk use can't be measured"


def _refuse_look(monkeypatch, folder: Path) -> None:
    """The system refuses to say what `folder` is."""
    is_symlink = Path.is_symlink

    def refused(self):
        if self == folder:
            raise PermissionError(13, "Permission denied", str(self))
        return is_symlink(self)
    monkeypatch.setattr(Path, "is_symlink", refused)


def _refuse_list(monkeypatch, folder: Path) -> None:
    """The system says that `folder` is one, and refuses to list it."""
    scandir = os.scandir

    def refused(path="."):
        if not isinstance(path, int) and Path(path) == folder:  # an open folder: pytest removes tmp_path so
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)
    monkeypatch.setattr(os, "scandir", refused)


def _refuse_attributes(monkeypatch, folder: Path) -> None:
    _windows_host(monkeypatch, {folder.name: ACCESS_DENIED})


def _refuse_enter(monkeypatch, folder: Path) -> None:
    """The system lists the names in `folder`, and refuses to look at any of them (mode 0444)."""
    stat, scandir = os.stat, os.scandir

    class Closed:
        """An entry whose name is known, and nothing else."""
        def __init__(self, entry):
            self.name, self.path = entry.name, entry.path

        def is_dir(self, *, follow_symlinks=True):
            raise PermissionError(13, "Permission denied", self.path)
        stat = is_dir

    def refused(path, *args, **kwargs):
        if not isinstance(path, int) and Path(path) == folder and os.fspath(path) != str(folder):  # through it: `x/.`
            raise PermissionError(13, "Permission denied", str(path))
        return stat(path, *args, **kwargs)

    @contextlib.contextmanager
    def names_only(path="."):
        with scandir(path) as entries:
            yield map(Closed, entries) if not isinstance(path, int) and Path(path) == folder else entries
    monkeypatch.setattr(os, "stat", refused)
    monkeypatch.setattr(os, "scandir", names_only)


REFUSALS = [_refuse_look, _refuse_list, _refuse_attributes, _refuse_enter]


@pytest.fixture
def account(tmp_path):
    """A member's folder with 1000 bytes in it."""
    cfg = make_cfg(tmp_path)
    root = ensure_user_dirs(cfg, "u-123")
    (root / "artifacts" / "blob").write_bytes(b"x" * 1000)
    return cfg, root


@pytest.mark.parametrize("refuse", REFUSALS)
def test_a_folder_that_cannot_be_looked_at_has_no_known_size(account, monkeypatch, refuse):
    cfg, root = account
    assert account_usage_bytes(cfg, "u-123") == 1000
    refuse(monkeypatch, root)
    with pytest.raises(ToolError, match=UNKNOWN) as error:
        account_usage_bytes(cfg, "u-123")
    assert str(root) not in str(error.value)  # a member reads it


@pytest.mark.parametrize("name", ["workspaces", "repos", "transcripts", "artifacts", "checkpoints"])
@pytest.mark.parametrize("refuse", [_refuse_look, _refuse_list, _refuse_enter])
def test_a_folder_that_the_server_keeps_in_an_account_counts_like_the_account(account, monkeypatch, refuse, name):
    cfg, root = account
    (root / name).mkdir(exist_ok=True)
    assert account_usage_bytes(cfg, "u-123") == 1000
    refuse(monkeypatch, root / name)
    with pytest.raises(ToolError, match=UNKNOWN):
        account_usage_bytes(cfg, "u-123")


@posix_permissions
@pytest.mark.parametrize("mode", [0o000, 0o444, 0o111])
@pytest.mark.parametrize("name", [".", "workspaces"])
def test_a_folder_closed_by_its_mode_has_no_known_size(account, name, mode):
    cfg, root = account
    (root / name).chmod(mode)
    try:
        with pytest.raises(ToolError, match=UNKNOWN):
            account_usage_bytes(cfg, "u-123")
    finally:
        (root / name).chmod(0o700)
    assert account_usage_bytes(cfg, "u-123") == 1000


def test_a_folder_of_the_owner_that_cannot_be_looked_at_has_no_known_size(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    ensure_user_dirs(cfg, OWNER_USER_ID)
    before = account_usage_bytes(cfg, OWNER_USER_ID)
    _refuse_look(monkeypatch, workspaces_dir(cfg, "u-123"))  # another account's
    assert account_usage_bytes(cfg, OWNER_USER_ID) == before
    _refuse_look(monkeypatch, workspaces_dir(cfg, OWNER_USER_ID))
    with pytest.raises(ToolError, match=UNKNOWN):
        account_usage_bytes(cfg, OWNER_USER_ID)


def test_every_folder_that_could_be_measured_still_is(account, monkeypatch, tmp_path):
    cfg, root = account
    assert account_usage_bytes(cfg, "u-new") == 0  # no folder yet
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "blob").write_bytes(b"x" * 500)
    _link_dir(root.parent / "u-link", elsewhere)
    assert account_usage_bytes(cfg, "u-link") == 0
    (root.parent / "u-file").write_bytes(b"x" * 500)
    assert account_usage_bytes(cfg, "u-file") == 0
    # A folder that a program of the account closed to the server is left out, and the rest counts.
    (root / "workspaces" / "closed").mkdir()
    _refuse_list(monkeypatch, root / "workspaces" / "closed")
    assert account_usage_bytes(cfg, "u-123") == 1000


@pytest.mark.parametrize("refuse", REFUSALS[:2])
def test_the_account_starts_nothing_and_can_still_read(tmp_path, monkeypatch, refuse):
    client, m = household(tmp_path)
    with client:
        uid, headers = create_member(client, ALICE, "Alice")["user_id"], H(ALICE)
        root = ensure_user_dirs(m.cfg, uid)
        workspace = root / "workspaces" / "donealice01"
        workspace.mkdir()
        m.db.sessions.insert_session({
            "id": "donealice01", "project": "scratch", "target": "tower", "model": "fake", "backend": "local",
            "title": "earlier", "status": "done", "workspace": str(workspace), "created_at": 1.0, "updated_at": 1.0,
            "context": [{"role": "user", "content": "hi"}], "run": {}, "totals": {}, "inbox": [], "owner_id": uid})
        with monkeypatch.context() as patch:
            refuse(patch, root)
            for path, body in (("sessions", {"prompt": "go"}), ("projects", {"name": "notes"}),
                               ("sessions/donealice01/messages", {"content": "again"})):
                refused = client.post(f"/api/v1/{path}", json=body, headers=headers)
                assert (refused.status_code, UNKNOWN in refused.text) == (503, True), (path, refused.text)
                assert str(root) not in refused.text
            assert m.db.sessions.get_session("donealice01")["status"] == "done"
            for path in ("/api/v1/me", "/me"):
                me = client.get(path, headers=headers)
                assert me.status_code == 200, me.text
                assert UNKNOWN in me.json()["usage"]["disk_note"]
            shown = client.get("/api/v1/sessions/donealice01", headers=headers)
            assert (shown.status_code, shown.json()["title"]) == (200, "earlier")
            # The owner of the server still sees and changes the account.
            listed = client.get(f"{PREFIX}/accounts", headers=H(OWNER))
            assert listed.status_code == 200 and uid in [row["user_id"] for row in listed.json()]
            assert AccountService(m).member_usage(uid)["disk_quota_bytes"] > 0
            changed = client.patch(f"{PREFIX}/accounts/{uid}", json={"max_queued": 3}, headers=H(OWNER))
            assert (changed.status_code, changed.json()["max_queued"]) == (200, 3)
        started = client.post("/api/v1/sessions", json={"prompt": "go"}, headers=headers)
        assert started.status_code in (200, 201), started.text


def test_a_clone_whose_account_cannot_be_measured_afterwards_is_removed(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        uid = create_member(client, ALICE, "Alice")["user_id"]
        root = ensure_user_dirs(m.cfg, uid)

        def clone(_url, dest, _root, max_bytes=None, on_start=None):
            dest.mkdir(parents=True)
            _refuse_look(monkeypatch, root)
        monkeypatch.setattr("harness.clone.clone_public", clone)
        r = client.post("/api/v1/projects", json={"name": "linux", "repo": "https://github.com/org/repo"},
                        headers=H(ALICE))
        assert (r.status_code, UNKNOWN in r.text) == (503, True), r.text
        assert m.db.accounts.get_member_project(uid, "linux") is None
        assert not (repos_dir(m.cfg, uid) / "linux").exists()


def _unknown(_cfg, _uid):
    raise storage.AccountUsageError()


def _fails(times: int, used: int = 10):
    """A measurement that fails this often and then works. `.calls` counts them."""
    def scan(_cfg, _uid):
        scan.calls += 1
        if scan.calls <= times:
            raise storage.AccountUsageError()
        return used
    scan.calls = 0
    return scan


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    monkeypatch.setattr(storage, "USAGE_RETRY_SECONDS", 0.01, raising=False)


def test_one_failed_measurement_does_not_stop_a_run(monkeypatch):
    scan = _fails(1)
    r = make_runner(monkeypatch, scan)
    assert asyncio.run(r._over_quota("s1")) is False
    assert (r.statuses, r.bus.events, scan.calls) == ([], [], 2)


def test_one_failed_measurement_does_not_stop_a_command(monkeypatch, tmp_path):
    answers = []

    def scan(_cfg, _uid):
        if answers and answers.pop(0) == "fails":
            raise storage.AccountUsageError()
        return 10
    r = make_runner(monkeypatch, scan)
    r.cfg = types.SimpleNamespace(cleanup=types.SimpleNamespace(min_free_gb=0))
    watch = disk_watch.DiskWatch(tmp_path, asyncio.run(r._disk_limits("s1")))
    watch.start()
    answers[:] = ["fails", "works"]
    assert asyncio.run(watch.final()) == ""
    answers[:] = ["fails", "fails"]
    with pytest.raises(ToolError, match=UNKNOWN):  # two in a row count
        asyncio.run(watch.final())


def test_one_failed_measurement_does_not_remove_a_clone(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        uid = create_member(client, ALICE, "Alice")["user_id"]
        ensure_user_dirs(m.cfg, uid)

        def clone(_url, dest, _root, max_bytes=None, on_start=None):
            dest.mkdir(parents=True)
            monkeypatch.setattr(storage, "account_usage_bytes", _fails(1))
        monkeypatch.setattr("harness.clone.clone_public", clone)
        r = client.post("/api/v1/projects", json={"name": "linux", "repo": "https://github.com/org/repo"},
                        headers=H(ALICE))
        assert r.status_code == 201, r.text
        assert (repos_dir(m.cfg, uid) / "linux").exists()


@pytest.mark.parametrize("path", ["/api/v1/projects", "/projects"])
def test_a_new_project_keeps_nobody_waiting(tmp_path, monkeypatch, path):
    """Its clone, and the wait before a second measurement, run beside the event loop."""
    client, m = household(tmp_path)
    with client:
        ensure_user_dirs(m.cfg, create_member(client, ALICE, "Alice")["user_id"])
        on_the_loop = []

        def here(name):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            on_the_loop.append(name)

        def clone(_url, dest, _root, max_bytes=None, on_start=None):
            here("clone")
            dest.mkdir(parents=True)
            monkeypatch.setattr(storage, "account_usage_bytes", _fails(1))
        monkeypatch.setattr("harness.clone.clone_public", clone)
        monkeypatch.setattr(storage, "time", types.SimpleNamespace(sleep=lambda _seconds: here("wait")))
        r = client.post(path, json={"name": "linux", "repo": "https://github.com/org/repo"}, headers=H(ALICE))
        assert (r.status_code, on_the_loop) == (201, []), r.text


def test_two_requests_for_one_project_do_not_disturb_each_other(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        uid = create_member(client, ALICE, "Alice")["user_id"]
        ensure_user_dirs(m.cfg, uid)
        both = threading.Barrier(2)
        clones = []

        def clone(_url, dest, _root, max_bytes=None, on_start=None):
            clones.append(dest)
            time.sleep(0.2)  # the other request is there by then
            dest.mkdir(parents=True)
        monkeypatch.setattr("harness.clone.clone_public", clone)

        def create(_n):
            both.wait(10)
            return client.post("/api/v1/projects", json={"name": "linux", "repo": "https://github.com/org/repo"},
                               headers=H(ALICE)).status_code
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(create, range(2))) == [201, 400]
        assert len(clones) == 1 and clones[0].exists()


@pytest.mark.parametrize("fails, budget", [(1, 90), (2, 0)])
def test_one_failed_measurement_does_not_stop_a_run_that_starts(monkeypatch, tmp_path, fails, budget):
    """A new run copies its project's repository, and has to know how much room there is."""
    r = make_runner(monkeypatch, _fails(fails))
    r.cfg = make_cfg(tmp_path)
    given = []

    async def no_refresh(_s, _project):
        pass
    r._github_refresh = no_refresh
    monkeypatch.setattr("harness.clone.isolated_refresh_origin", lambda _ws, _repo, _root, cap: given.append(cap))
    project = types.SimpleNamespace(repo="repo")
    asyncio.run(r._refresh_origin(r.db.session, project, tmp_path / "ws", False, True))
    assert given == [budget]


def test_a_run_stops_when_its_account_cannot_be_measured(monkeypatch):
    r = make_runner(monkeypatch, _unknown)
    assert asyncio.run(r._over_quota("s1")) is True
    assert r.statuses == [("failed", "account_usage_unknown")]
    [(kind, payload)] = r.bus.events
    assert kind == "error" and UNKNOWN in payload["message"] and "stopped" in payload["message"]


def test_a_workspace_can_be_opened_with_no_room_for_a_clone(monkeypatch):
    """Ending a run opens its workspace too, so this must not fail."""
    r = make_runner(monkeypatch, _unknown)
    assert r._member_clone_budget("member1") == 0


def test_a_command_does_not_start_when_the_account_cannot_be_measured(tmp_path):
    limits = disk_watch.DiskLimits(2**30, 0, disk_watch.AccountLimit(2**30, lambda: _unknown(None, None)))
    with pytest.raises(ToolError, match=UNKNOWN):  # a tool error, which the model is told
        disk_watch.DiskWatch(tmp_path, limits).start()


def test_no_checkpoint_is_deleted_for_an_account_that_cannot_be_measured(tmp_path, monkeypatch):
    from harness.manager import Manager
    m = Manager(make_cfg(tmp_path))
    deleted = []
    try:
        monkeypatch.setattr(storage, "account_usage_bytes", _unknown)
        monkeypatch.setattr(m.db.accounts, "account_by_id", lambda _uid: {"disk_quota_bytes": 100})
        monkeypatch.setattr(m.runner.checkpointer.db.sessions, "delete_checkpoints", lambda *a: deleted.append(a),
                            raising=False)
        with pytest.raises(ToolError, match=UNKNOWN):  # `take` and `_tidy` keep what there is on any error
            m.runner.checkpointer._within_quota({"id": "s1", "owner_id": "u-123"}, None, "s1", keep=2)  # type: ignore[arg-type]
        assert deleted == []
    finally:
        monkeypatch.undo()
        m.db.close()
