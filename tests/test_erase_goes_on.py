"""An erase that failed once can go on. Whatever error ends one of its steps, the receipt is settled, so neither a repeat nor
the erase of another session of the same App is refused. A receipt stays open where the server was stopped or killed while
the erase ran, and where nobody knows how it ended, for example a hosted CLI's eraser that isn't confirmed gone."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import cli_domains, maintenance as maintenance_mod, namespace_audit, storage
from harness.api import create_app
from harness.app_stores import APP_STORE_FILE
from harness.config import BackendConfig, BackupConfig, Project
from harness.fileops import grant_owner_access
from harness.manager import EraseIncomplete, HarnessError, Manager
from harness_modules.backup.service import BackupService
from test_daemon import Script, make_cfg
from test_erase_again import where
from test_erase_workspace import app, lost_link, names_none_of, said, shut, there  # noqa: F401 - a fixture among them
from test_fileops_checked_open import _dir_link
from test_maintenance_workspace_errors import _cleanup, _expired, _manager
from test_namespace_audit import _hosted, create, setup  # noqa: F401 - a fixture


def outcomes(m) -> list[str]:
    """How the erases ended, the newest first."""
    return [r["outcome"] for r in m.db.main.accounts.audit_page(action="namespace.erase")["items"]]


@contextlib.contextmanager
def stuck(monkeypatch, name: str):
    """No file `name` can be removed."""
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(path) == name:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        yield


# ---------------------------------------------------------------- a step that is only tried

@pytest.mark.parametrize("why", ["the project's folder is shut", "git is missing", "the project is unreadable"])
def test_an_erase_goes_on_when_the_branch_can_not_be_deleted(app, tmp_path, monkeypatch, caplog, why):  # noqa: F811
    caplog.set_level("INFO")
    (sid, own), (other, _) = app.session(), app.session()
    above = tmp_path / "above"
    (above / "repo").mkdir(parents=True)
    app.m.db.sessions.update_session(sid, branch=f"agent/{sid}", project="p")

    def project(s):
        if s["id"] == sid and why == "the project is unreadable":
            raise ValueError("a made-up record")
        return Project(name="p", repo=str(above / "repo")) if s["id"] == sid else None
    monkeypatch.setattr(app.m, "project_for_session", project)
    with shut(above, monkeypatch) if why.endswith("shut") else contextlib.nullcontext(), monkeypatch.context() as patch:
        if why == "git is missing":
            patch.setenv("PATH", str(tmp_path / "no programs"))
        assert app.erase(sid) == 204
    assert not there(own) and outcomes(app.m) == ["ok", "started"]
    assert "could not delete an erased App session's branch from its local source" in said(caplog)
    names_none_of(caplog, sid, above)
    assert app.erase(other) == 204
    app.client.portal.call(app.m.erase_app, app.id)
    assert not there(storage.app_root(app.m.cfg, app.id))


def test_an_erase_goes_on_when_the_branch_on_a_runner_can_not_be_deleted(app, monkeypatch, caplog):  # noqa: F811
    (sid, _), (other, _) = app.session(), app.session()
    app.m.db.sessions.update_session(sid, branch=f"agent/{sid}", project="p", target="mac")

    async def remote(*_args, **_kwargs):
        raise OSError("a made-up error")
    monkeypatch.setattr(app.m, "project_for_session", lambda s: Project(name="p", repo="/made/up"))
    monkeypatch.setattr(app.m, "remote", remote)
    assert app.erase(sid) == 204 and app.erase(other) == 204
    assert "could not delete an erased App session's branch on its runner" in said(caplog)


# ---------------------------------------------------------------- any other step

def test_an_erase_refused_during_another_operation_can_be_repeated(app):  # noqa: F811
    (sid, own), (other, _) = app.session(), app.session()
    app.m.operations[sid] = "review"
    answer = app.client.delete(f"/api/v1/sessions/{sid}", headers=app.auth)
    assert answer.status_code == 409 and (own / "stuck").exists()
    assert app.erase(other) == 204
    with pytest.raises(HarnessError) as refused:
        app.client.portal.call(app.m.erase_app, app.id)
    assert refused.value.status == 409
    del app.m.operations[sid]
    assert app.erase(sid) == 204 and not there(own)


@pytest.mark.parametrize("step", ["_stop_run", "delete_session"])
def test_an_erase_that_an_unexpected_error_ended_can_be_repeated(app, monkeypatch, caplog, step):  # noqa: F811
    (sid, own), (other, _) = app.session(), app.session()

    def fail(*_args, **_kwargs):
        raise RuntimeError("a made-up error")
    with monkeypatch.context() as patch:
        patch.setattr(app.m if step == "_stop_run" else app.m.db, step, fail)
        assert app.erase(sid) == 503
    assert "a made-up error" in said(caplog) and outcomes(app.m) == ["failure", "started"]
    assert app.erase(other) == 204
    assert app.erase(sid) == 204 and not there(own)


def test_a_sandbox_that_could_not_be_removed_is_removed_by_the_repeat(app):  # noqa: F811
    sid, own = app.session()

    class Sandbox:
        tries = 0

        async def remove(self):
            self.tries += 1
            if self.tries == 1:
                raise RuntimeError("a made-up error")
    sandbox = app.m.runner._sandboxes[sid] = Sandbox()
    assert app.erase(sid) == 503 and (own / "stuck").exists()
    assert app.erase(sid) == 204
    assert sandbox.tries == 2 and sid not in app.m.runner._sandboxes


@pytest.mark.parametrize("why", ["docker is missing", "the conversation has no usable id"])
def test_an_erase_whose_cli_eraser_never_started_can_be_repeated(app, monkeypatch, why):  # noqa: F811
    (sid, own), (other, _) = app.session(), app.session()
    app.m.cfg.backends["claude"] = BackendConfig(enabled=True)
    conversation = _hosted(app.m, sid, end_user="")
    if why.startswith("the conversation"):
        app.m.db.for_session(sid).sessions.patch_run(sid, backend_session_id="../" + conversation)

    async def docker(cmd, **_kwargs):
        if why == "docker is missing":
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        return 0, "", ""
    with monkeypatch.context() as patch:
        patch.setattr(cli_domains, "run_cmd", docker)
        assert app.erase(sid) == 503
    assert (own / "stuck").exists() and outcomes(app.m) == ["failure", "started"]
    assert app.erase(other) == 204

    async def works(_cmd, **_kwargs):
        return 0, "", ""
    monkeypatch.setattr(cli_domains, "run_cmd", works)
    app.m.db.for_session(sid).sessions.patch_run(sid, backend_session_id=conversation)
    assert app.erase(sid) == 204


def test_a_cli_eraser_that_an_unexpected_error_ended_is_confirmed_gone_first(app, monkeypatch):  # noqa: F811
    sid, _ = app.session()
    app.m.cfg.backends["claude"] = BackendConfig(enabled=True)
    _hosted(app.m, sid, end_user="")
    calls, away = [], [True]

    async def docker(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[1] == "run" and away:
            raise RuntimeError("a made-up error")
        if cmd[1] == "version" and away:
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        if cmd[1] == "inspect":
            return 1, "", f"Error: No such container: {cmd[-1]}"
        return 0, "", ""
    monkeypatch.setattr(cli_domains, "run_cmd", docker)
    for _ in range(2):
        answer = app.client.delete(f"/api/v1/sessions/{sid}", headers=app.auth)
        assert answer.status_code == 503 and answer.json()["error"]["code"] == "erase_unconfirmed"
    assert len([c for c in calls if c[1] == "run"]) == 1     # no second one beside the first
    away.clear()
    assert app.erase(sid) == 204


def test_an_erase_that_was_cut_off_still_blocks_the_next(app):  # noqa: F811
    """What a server that was killed leaves: an erase that began, and no word of its end."""
    sid, own = app.session()
    begun = namespace_audit.ReceiptStore(app.m.db, "app", "manual", 1)
    namespace_audit.operation_audit.append(begun, namespace_audit.audit_context.SYSTEM, app.id, "namespace.erase", "started")
    answer = app.client.delete(f"/api/v1/sessions/{sid}", headers=app.auth)
    assert answer.status_code == 503 and answer.json()["error"]["code"] == "audit_record_incomplete"
    with pytest.raises(HarnessError):
        app.client.portal.call(app.m.erase_app, app.id)
    assert (own / "stuck").exists()


# ---------------------------------------------------------------- a record that is wrong

def test_a_recorded_place_that_can_not_be_asked_for_stops_no_later_erase(app, monkeypatch, caplog):  # noqa: F811
    """A letter that the file system's encoding lacks."""
    (sid, own), (other, _) = app.session(), app.session()
    app.records(sid, own.parent / "日本")
    real = storage.resolve_path

    def resolve(path):
        str(path).replace(str(own.parent), "").encode("ascii")
        return real(path)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "resolve_path", resolve)
        app.refused(sid, other)
    assert outcomes(app.m) == ["ok", "started", "failure", "started"]
    assert f"{own.parent / '日本'} stays" in said(caplog)
    assert app.erase(sid) == 204


@pytest.fixture
def foreign(setup, app):  # noqa: F811
    """A session of another App."""
    return create(setup[1], setup[4][1])


@pytest.mark.parametrize("by", ["the record", "a link at the own place"])
def test_a_folder_with_the_name_of_another_apps_session_is_not_taken_for_its_workspace(
        app, foreign, monkeypatch, caplog, by):  # noqa: F811
    """That App's store can't even be read. Its session is not the one to erase first."""
    (sid, own), (other, _) = app.session(), app.session()
    folder = own.parent / foreign
    own.rename(folder)
    if by == "the record":
        app.records(sid, folder)
    else:
        _dir_link(own, folder)
    theirs, real = app.m.db.app_of(foreign), app.m.db._acquire

    def acquire(app_id):
        if app_id == theirs:
            raise RuntimeError("a store that can't be read")
        return real(app_id)
    with monkeypatch.context() as patch:
        patch.setattr(app.m.db, "_acquire", acquire)
        app.refused(sid, other)
    assert (folder / "stuck").exists()
    assert "erase it first" not in said(caplog) and "belongs to session" not in said(caplog)
    assert "no session of this App (or account) was found by exactly that name" in said(caplog)


def test_a_folder_with_the_name_of_another_accounts_session_is_not_taken_for_its_workspace(setup, caplog):  # noqa: F811
    m, client, members, _, _ = setup
    ours, theirs = (create(client, {"Tailscale-User-Login": f"{name}@example.com"}) for name in ("alice", "bob"))
    m.db.sessions.update_session(ours, status="done")
    own = where(m, ours, "workspace")
    folder = own.parent / theirs
    own.rename(folder)
    m.db.sessions.update_session(ours, workspace=str(folder))
    with pytest.raises(EraseIncomplete):
        client.portal.call(m.erase_session, ours)
    assert (folder / "stuck").exists() and "erase it first" not in said(caplog)


@pytest.mark.parametrize("where_to", ["in the workspaces folder", "below a missing folder there", "a link's target"])
def test_a_recorded_name_that_no_folder_can_have_holds_up_no_erase(app, where_to):  # noqa: F811
    sid, own = app.session()
    name = "x" * 300
    if where_to == "a link's target":
        (own / "stuck").unlink()
        own.rmdir()
        try:
            os.symlink(own.parent / name, own, target_is_directory=True)
        except OSError:     # on Windows, without the right to make one: the record has the name then
            app.records(sid, own.parent / name)
    else:
        app.records(sid, own.parent / name if where_to.startswith("in") else own.parent / "missing" / name / "deep")
    assert app.erase(sid) == 204 and not there(own)


def test_a_path_that_is_too_long_as_a_whole_is_there_as_far_as_can_be_told(tmp_path, monkeypatch):
    """Its folders can be there all the same, so only a missing one above says that it isn't."""
    deep = ["d" * 200] * 30
    assert not storage.is_there(tmp_path.joinpath("missing", *deep))
    assert not storage.is_there(tmp_path / ("x" * 300)) and storage.is_there(tmp_path)
    (tmp_path / "here" / "deep").mkdir(parents=True)
    longest, real = len(os.fsencode(tmp_path / "here")), os.lstat

    def lstat(path, *args, **kwargs):       # a system that takes no path longer than that
        if len(os.fsencode(path)) > longest:
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(storage, "_PATH_MAX", longest + 1)
    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(OSError):
        storage.is_there(tmp_path / "here" / "deep")
    assert not storage.is_there(tmp_path / "gone" / "deep")


def test_the_clean_up_goes_on_after_a_recorded_place_that_no_file_can_have(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        own = _expired(m, "aaa-wrong", workspace=str(m.cfg.workspaces_dir) + "/a\0b/c")
        good = _expired(m, "zzz-good")
        assert not storage.is_own_workspace(Path(str(own.parent) + "/a\0b/c"), own.parent, "aaa-wrong")
        _, report = _cleanup(m)
        assert report["workspaces_removed"] == ["zzz-good"] and not there(good) and there(own)
        assert report["kept"] == [{"session": "aaa-wrong", "reason": "its record names another folder as its workspace"}]
        assert report["errors"] == []
    finally:
        m.db.close()


# ---------------------------------------------------------------- what the log calls a link

@pytest.mark.parametrize("at", ["the recorded place", "the own place"])
def test_the_log_does_not_call_a_folder_with_files_a_link(app, monkeypatch, caplog, at):  # noqa: F811
    """A folder that Windows marks as it marks a link, for example one whose files are in a cloud."""
    sid, own = app.session()
    folder = own
    if at == "the recorded place":
        folder = own.parent / "unknown"
        own.rename(folder)
        app.records(sid, folder)
    real = storage.is_reparse_point
    monkeypatch.setattr(storage, "is_reparse_point", lambda path: Path(path) == folder or real(path))
    assert app.erase(sid) == 503 and (folder / "stuck").exists()
    assert "a link to" not in said(caplog) and "is a link" not in said(caplog)
    if at == "the recorded place":
        assert "Look at what is in it" in said(caplog) and "it may be a link or a folder" in said(caplog)


def test_the_log_does_not_call_what_went_from_the_own_place_a_link_when_its_target_can_not_be_read(
        app, tmp_path, monkeypatch, caplog):  # noqa: F811
    sid, own = app.session()
    outside = tmp_path / "outside"
    own.rename(outside)
    _dir_link(own, outside)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "read_link", lambda _path: "")
        assert app.erase(sid) == 204
    assert not there(own) and (outside / "stuck").exists()
    assert "where it led can't be read" in said(caplog) and "a link" not in said(caplog)
    names_none_of(caplog, sid, outside)


@pytest.mark.parametrize("why", ["the repository isn't there", "it is no folder", "the folder is empty", "the project is gone",
                                 "it has no repository"])
def test_the_log_says_that_a_branch_may_stay_where_nothing_could_be_asked(app, tmp_path, monkeypatch, caplog, why):  # noqa: F811
    """For example a repository on a disk that isn't there at the moment."""
    sid, _ = app.session(branch="agent/x", project="p")
    repo = tmp_path / "repo"
    if why == "it is no folder":
        repo.write_text("x", encoding="utf-8")
    elif why == "the folder is empty":
        repo.mkdir()
    project = None if why == "the project is gone" else Project(name="p", repo="" if why == "it has no repository" else str(repo))
    monkeypatch.setattr(app.m, "project_for_session", lambda _s: project)
    assert app.erase(sid) == 204
    assert "could not delete an erased App session's branch from its local source" in said(caplog)
    names_none_of(caplog, sid, repo)


def test_an_erase_deletes_the_branch_and_logs_nothing_of_it(app, tmp_path, monkeypatch, caplog):  # noqa: F811
    sid, _ = app.session(branch="agent/x", project="p")
    repo = tmp_path / "repo"
    for args in (["init", "-q", str(repo)], ["-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                 "--allow-empty", "-m", "x"], ["-C", str(repo), "branch", "agent/x"]):
        subprocess.run(["git", *args], check=True)
    monkeypatch.setattr(app.m, "project_for_session", lambda _s: Project(name="p", repo=str(repo)))
    assert app.erase(sid) == 204
    left = subprocess.run(["git", "-C", str(repo), "branch", "--list", "agent/*"], check=True, capture_output=True, text=True)
    assert left.stdout == "" and "branch" not in said(caplog)


def test_the_log_says_that_a_branch_on_a_runner_may_stay_when_its_project_is_gone(app, monkeypatch, caplog):  # noqa: F811
    sid, _ = app.session(branch="agent/x", project="p", target="mac")
    monkeypatch.setattr(app.m, "project_for_session", lambda _s: None)
    assert app.erase(sid) == 204
    assert "could not delete an erased App session's branch on its runner" in said(caplog)
    names_none_of(caplog, sid)


# ---------------------------------------------------------------- a whole App

class Server:
    """A server whose App has two sessions that are over, and was revoked longer ago than the grace lasts."""

    def __init__(self, tmp_path: Path, monkeypatch):
        async def no_docker(_args, timeout=60, input_=None):
            return 0, "", ""
        monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)
        monkeypatch.setattr(Manager, "_spawn", lambda self, sid: None)
        self.cfg = make_cfg(tmp_path)
        self.start()
        self.id, self.auth = self.new_app("shop")
        self.sids = [create(self.client, self.auth) for _ in range(2)]
        for sid in self.sids:
            for what in ("workspace", "checkpoints"):
                where(self.m, sid, what)
            self.m.db.sessions.update_session(sid, status="done")
        self.folder = storage.app_root(self.cfg, self.id)
        self.revoke(self.id)

    def start(self) -> None:
        self.m = Manager(self.cfg, chat=Script([]))
        self.client = TestClient(create_app(self.m))
        self.client.__enter__()

    def stop(self) -> None:
        self.client.__exit__(None, None, None)
        self.m.db.close()

    def new_app(self, name: str) -> tuple[str, dict]:
        key, secret = self.m.db.main.credentials.create_api_key(name, "sessions", kind="app")
        return key["id"], {"Authorization": f"Bearer {secret}"}

    def revoke(self, app_id: str) -> None:
        assert self.client.delete(f"/keys/{app_id}").status_code == 204
        main = self.m.db.main
        main.write(lambda: main.conn.execute("UPDATE api_keys SET erase_after = ? WHERE id = ?", (time.time() - 60, app_id)))

    def sweep(self) -> int:
        """How many Apps the clean-up erased."""
        answer = self.client.post("/maintenance/cleanup")
        assert answer.status_code == 200 and str(self.cfg.data_dir) not in answer.text, answer.text
        assert answer.json()["errors"] == []
        return answer.json()["apps_erased"]

    def waiting(self) -> list[str]:
        return [row["id"] for row in self.client.get("/api/admin/v1/apps/erasures").json()]


@pytest.fixture
def server(tmp_path, monkeypatch):
    one = Server(tmp_path, monkeypatch)
    yield one
    one.stop()


@pytest.mark.parametrize("restart", [False, True], ids=["same server", "restarted"])
@pytest.mark.parametrize("name", ["stuck", APP_STORE_FILE])
def test_the_erase_of_an_app_that_could_not_remove_its_folder_goes_on(server, monkeypatch, caplog, name, restart):
    """Also when what stays is the App's store itself. Meanwhile other Apps are erased, and one with the same name works."""
    dropped = []

    async def volumes(_backends, app_id):
        dropped.append(app_id)
    monkeypatch.setattr(cli_domains, "drop_app_volumes", volumes)
    server.cfg.backends["claude"] = BackendConfig(enabled=True)
    with stuck(monkeypatch, name):
        assert server.sweep() == 0
        assert server.waiting() == [server.id] and outcomes(server.m) == ["failure", "started"]
        assert f"{server.folder} stays" in said(caplog)
        if restart:
            server.stop()
            server.start()
        assert [server.m.db.sessions.get_session(sid) for sid in server.sids] == [None, None]
        assert server.sweep() == 0                      # again, and it blocks nothing
    new, auth = server.new_app("shop")
    other, _ = server.new_app("other")
    server.revoke(other)
    sid = create(server.client, auth)
    kept = where(server.m, sid, "workspace")
    assert [s["id"] for s in server.client.get("/api/v1/sessions", headers=auth).json()] == [sid]
    with stuck(monkeypatch, name):
        if name == "stuck":                             # the other App has no such file
            assert server.sweep() == 1 and server.waiting() == [server.id]
    assert there(server.folder)
    assert server.sweep() == (1 if name == "stuck" else 2)
    assert not there(server.folder) and server.waiting() == []
    assert server.m.db.credentials.get_api_key(server.id)["erased_at"] is not None
    assert (kept / "stuck").exists() and server.m.db.sessions.get_session(sid) is not None
    assert new != server.id and dropped.count(server.id) == 1       # a repeat goes on with the removal only


def test_an_app_whose_store_stays_does_not_end_the_sweep_of_the_others(server, monkeypatch):
    other, auth = server.new_app("other")
    sid = create(server.client, auth)
    server.m.db.sessions.update_session(sid, status="done", retention_days=0.001)
    with stuck(monkeypatch, APP_STORE_FILE):
        report = server.client.portal.call(server.m.sweep_app_data, time.time() + 86400)
    assert report == {"apps_erased": [], "sessions_expired": [sid]}


@pytest.mark.parametrize("step", ["drop_end_user_volumes", "mark_app_erased"])
def test_the_erase_of_an_app_that_another_step_ended_goes_on(server, monkeypatch, step):
    server.m.db.for_app(server.id).sessions.register_end_user("alice")

    def fail(*_args, **_kwargs):
        raise RuntimeError("a made-up error")

    async def works(*_args, **_kwargs):
        return None
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", works)
    with monkeypatch.context() as patch:
        patch.setattr(cli_domains if step.startswith("drop") else server.m.db.apps, step, fail)
        assert server.sweep() == 0
        assert outcomes(server.m) == ["failure", "started"]
    assert server.sweep() == 1 and not there(server.folder)


@pytest.mark.parametrize("restart", [False, True], ids=["same server", "restarted"])
@pytest.mark.parametrize("sub", ["transcripts", "checkpoints", "artifacts"])
def test_the_erase_of_an_app_is_not_done_while_files_are_behind_a_linked_folder(server, tmp_path, caplog, sub, restart):
    """Whose they are can't be told from there, so they stay, and so does the App's store."""
    link, disk = server.folder / sub, tmp_path / "disk"
    link.rename(disk)
    (disk / "file").write_text("x", encoding="utf-8")
    _dir_link(link, disk)
    assert server.sweep() == 0
    if restart:
        server.stop()
        server.start()
        assert server.sweep() == 0
    assert (disk / "file").exists() and there(link) and (server.folder / APP_STORE_FILE).exists()
    assert str(link) in said(caplog) and str(disk) in said(caplog)
    os.rename(disk, tmp_path / "looked-at")
    (tmp_path / "disk").mkdir()
    assert server.sweep() == 1 and not there(server.folder)
    assert (tmp_path / "looked-at" / "file").exists()


@pytest.mark.parametrize("what", ["the App's folder", "a folder in it that leads nowhere"])
def test_the_erase_of_an_app_is_not_done_while_its_files_may_be_elsewhere(server, tmp_path, what):
    link, disk = server.folder if what == "the App's folder" else server.folder / "transcripts", tmp_path / "disk"
    server.m.db.close_idle(float("inf"))
    link.rename(disk)
    if what == "the App's folder":
        _dir_link(link, disk)
    else:
        lost_link(link, tmp_path / "missing")
    assert server.sweep() == 0 and server.waiting() == [server.id]
    server.m.db.close_idle(float("inf"))
    os.unlink(link)
    disk.rename(link)
    assert server.sweep() == 1 and not there(server.folder)


def test_a_missing_folder_of_all_apps_is_not_taken_for_an_app_without_files(server, tmp_path, monkeypatch):
    """For example a link to a disk that isn't there at the moment."""
    lost_link(tmp_path / "apps", tmp_path / "missing")
    with monkeypatch.context() as patch:
        patch.setattr(server.m.db, "apps_dir", tmp_path / "apps")
        with pytest.raises(OSError):
            server.m.db.drop_app(server.id)
    assert (server.folder / APP_STORE_FILE).exists()
    assert server.sweep() == 1 and not there(server.folder)


def _file_link(link: Path, target: Path) -> None:
    """A link at `link` to the file `target`. On Windows, without the right to make one: to a folder with it."""
    try:
        os.symlink(target, link)
    except OSError:
        folder = target.with_name(f"{target.name}-folder")
        folder.mkdir()
        target.rename(folder / target.name)
        _dir_link(link, folder)


@pytest.mark.parametrize("what", ["store", "store nowhere", "pre-migration", "transcripts/{}.md", "checkpoints/{}", "artifacts/{}"])
def test_the_erase_of_an_app_is_not_done_while_files_are_behind_a_link_deeper_in_its_folder(server, tmp_path, caplog, what):
    """Its removal would take only the link."""
    link = server.folder / (APP_STORE_FILE if what.startswith("store") else what.format(server.sids[0]))
    disk, link_name = tmp_path / "disk", str(link)
    if what.startswith("store"):
        server.stop()
        link.rename(disk)
        lost_link(link, tmp_path / "missing") if what == "store nowhere" else _file_link(link, disk)
        server.start()
    elif link.suffix:
        disk.write_text("private", encoding="utf-8")
        _file_link(link, disk)
    else:
        if link.exists():
            link.rename(disk)
        else:
            disk.mkdir()
        (disk / "file").write_text("x", encoding="utf-8")
        _dir_link(link, disk)
    target = os.readlink(link)
    for _ in range(2):
        assert server.sweep() == 0 and server.waiting() == [server.id]
    assert outcomes(server.m)[:2] == ["failure", "started"]
    assert there(disk) or there(tmp_path / "disk-folder")
    assert there(link) and there(server.folder / "workspaces" / server.sids[1])
    assert link_name in said(caplog) and str(target) in said(caplog)
    assert ("the App's own store" in said(caplog)) == what.startswith("store")
    assert ("-wal" in said(caplog) and "in the ordinary way" in said(caplog)) == what.startswith("store")
    server.m.db.close_idle(float("inf"))
    os.unlink(link)
    if what.startswith("store"):        # what the log advises: the store itself back in its place
        server.stop()
        (disk if disk.exists() else tmp_path / "disk-folder" / "disk").rename(link)
        server.start()
    assert server.sweep() == 1 and not there(server.folder)


def test_a_link_deeper_in_an_apps_folder_that_leads_to_an_empty_folder_holds_up_no_erase(server, tmp_path):
    (tmp_path / "disk").mkdir()
    _dir_link(server.folder / "artifacts" / "empty", tmp_path / "disk")
    assert server.sweep() == 1 and not there(server.folder) and there(tmp_path / "disk")


@pytest.mark.parametrize("what", [APP_STORE_FILE, "transcripts/a.md"])
def test_a_plain_file_that_only_has_the_mark_of_a_link_is_removed_like_any_other(server, monkeypatch, what):
    """Windows marks so, for example, a file that is kept in a cloud."""
    file = server.folder / what
    if not file.exists():
        file.write_text("private", encoding="utf-8")
    real = storage.is_reparse_point
    monkeypatch.setattr(storage, "is_reparse_point", lambda path: Path(path) == file or real(path))
    assert server.sweep() == 1 and not there(server.folder)


@pytest.mark.parametrize("mode", [0o000, 0o400])
@pytest.mark.parametrize("sub", ["transcripts", "checkpoints", "artifacts"])
def test_a_folder_of_an_app_that_its_owner_can_not_look_into_holds_up_no_erase(server, tmp_path, sub, mode):
    """A failed step can leave one. The access is given to the folder itself, not to what a link in it leads to."""
    disk = tmp_path / "disk"
    disk.mkdir()
    _dir_link(server.folder / sub / "empty", disk)
    disk.chmod(0o500)
    before = disk.stat().st_mode
    (server.folder / sub).chmod(mode)
    assert server.sweep() == 1 and not there(server.folder)
    assert disk.stat().st_mode == before
    disk.chmod(0o700)


def test_the_log_says_what_to_do_about_a_folder_that_stays_shut(server, monkeypatch, caplog):
    """For example one that belongs to another user."""
    shut_one, real = server.folder / "checkpoints", os.scandir

    def scandir(path=".", *args):
        if not isinstance(path, int) and Path(os.fsdecode(path)) == shut_one:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args)
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        assert server.sweep() == 0 and outcomes(server.m) == ["failure", "started"]
    assert f"{shut_one} can't be looked into" in said(caplog) and "Give that user the folder" in said(caplog)
    assert server.sweep() == 1 and not there(server.folder)


def test_a_link_to_a_folder_that_can_not_be_listed_is_named_as_a_link(server, tmp_path, monkeypatch, caplog):
    disk, link, real = tmp_path / "disk", server.folder / "artifacts" / "one", os.scandir
    disk.mkdir()
    _dir_link(link, disk)

    def scandir(path=".", *args):
        if not isinstance(path, int) and Path(os.fsdecode(path)) in (link, disk):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args)
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        assert server.sweep() == 0
    assert f"{link} is a link to {os.readlink(link)}" in said(caplog) and there(disk)


@pytest.mark.parametrize("full", [True, False], ids=["with a file", "empty"])
def test_a_linked_workspaces_folder_that_can_not_be_listed_holds_up_the_erase(server, tmp_path, monkeypatch, caplog, full):
    """Also of an App without sessions. The log says nothing of files that nobody could see."""
    app_id, auth = server.new_app("other")
    sid = create(server.client, auth)
    assert server.client.delete(f"/api/v1/sessions/{sid}", headers=auth).status_code == 204
    link, disk = storage.workspaces_dir(server.cfg, "owner", app_id), tmp_path / "disk"
    os.replace(link, disk)
    if full:
        (disk / "file").write_text("somebody's", encoding="utf-8")
    _dir_link(link, disk)
    server.revoke(app_id)

    def refusing(real):
        def look(path=".", *args):
            if not isinstance(path, int) and Path(os.fsdecode(path)) in (link, disk):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args)
        return look
    with monkeypatch.context() as patch:
        for name in ("scandir", "listdir"):
            patch.setattr(os, name, refusing(getattr(os, name)))
        assert server.sweep() == 1 and server.waiting() == [app_id] and there(link)      # the other App is erased
        assert f"{link} stays" in said(caplog) and "something that isn't the workspace" not in said(caplog)
    assert server.sweep() == 1 and server.waiting() == [] and not there(link)
    assert there(disk) and there(disk / "file") == full and ("something that isn't the workspace" in said(caplog)) == full


def test_the_access_to_a_shut_folder_is_not_given_through_a_link(tmp_path):
    """When the folder itself is the link. What it leads to keeps its mode."""
    disk, link = tmp_path / "disk", tmp_path / "link"
    disk.mkdir()
    _dir_link(link, disk)
    disk.chmod(0o500)
    before = disk.stat().st_mode
    grant_owner_access(link)
    assert disk.stat().st_mode == before
    grant_owner_access(disk)
    assert disk.stat().st_mode != before


def counts(m) -> list[tuple[str, int]]:
    """How the erases of whole Apps ended and how many sessions their receipts say, the newest first."""
    return [(r["outcome"], r["metadata"]["count"]) for r in m.db.main.accounts.audit_page(action="namespace.erase")["items"]]


@pytest.mark.parametrize("restart", [False, True], ids=["same server", "restarted"])
def test_the_receipt_of_a_repeat_has_the_number_of_sessions(server, monkeypatch, restart):
    """Also of the second one: the first repeat doesn't lose it."""
    with stuck(monkeypatch, "stuck"):
        for _ in range(2):
            assert server.sweep() == 0
            if restart:
                server.stop()
                server.start()
    assert server.sweep() == 1
    assert counts(server.m) == [("ok", 2), ("started", 2), ("failure", 2), ("started", 2), ("failure", 2), ("started", 2)]
    assert not server.m.db.apps.apps_erasing()


def test_a_note_without_a_number_of_sessions_counts_as_none(server, monkeypatch):
    with stuck(monkeypatch, "stuck"):
        server.sweep()
    main = server.m.db.main
    main.write(lambda: main.conn.execute("UPDATE meta SET value = '1.5' WHERE key LIKE 'app_erasing:%'"))
    server.stop()
    server.start()
    assert server.sweep() == 1 and counts(server.m)[0] == ("ok", 0)


@pytest.mark.parametrize("restart", [False, True], ids=["same server", "restarted"])
def test_an_app_whose_folder_is_being_removed_can_not_be_restored(server, monkeypatch, restart):
    """Not even when the clock went back since."""
    url = f"/api/admin/v1/apps/{server.id}/restore"
    with stuck(monkeypatch, "stuck"):
        assert server.sweep() == 0
    main = server.m.db.main
    main.write(lambda: main.conn.execute("UPDATE api_keys SET erase_after = ? WHERE id = ?", (time.time() + 999, server.id)))
    if restart:
        server.stop()
        server.start()
    during = server.client.post(url)
    assert server.waiting() == [server.id]
    server.m.db.main.write(lambda: server.m.db.main.conn.execute("UPDATE api_keys SET erase_after = 1 WHERE id = ?", (server.id,)))
    assert server.sweep() == 1
    after = server.client.post(url)
    assert (during.status_code, during.json()["error"]["code"], during.json()["detail"]) == (
        after.status_code, after.json()["error"]["code"], after.json()["detail"])
    assert after.status_code == 404


def test_the_backup_leaves_out_an_app_whose_folder_is_being_removed(server, tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    other, auth = server.new_app("other")
    create(server.client, auth)
    for app_id in (server.id, other):
        (storage.app_root(server.cfg, app_id) / "transcripts" / "a.md").write_text("private", encoding="utf-8")
    server.cfg.backup = BackupConfig(enabled=False, dir=str(tmp_path / "backups"), keep_days=14)
    with stuck(monkeypatch, APP_STORE_FILE), stuck(monkeypatch, "a.md"):
        assert server.sweep() == 0
        assert (server.folder / APP_STORE_FILE).exists() and (server.folder / "transcripts" / "a.md").exists()
        result = asyncio.run(BackupService(server.cfg, server.m.db).backup())
    copied = {path.name for path in (tmp_path / "backups").rglob("*") if path.is_file()}
    assert {f"{other}.sqlite3", f"{other}.zip"} <= copied
    assert not [name for name in copied if server.id in name], copied
    assert f"App {server.id} is being erased" in said(caplog) and result["warnings"] == []


# ---------------------------------------------------------------- the clean-up behind a linked workspaces folder

def _older(folder: Path) -> None:
    """Old enough that the clean-up takes `folder` for one that no session is being made in."""
    os.utime(folder, (time.time() - 7200,) * 2)


def _foreign(disk: Path) -> Path:
    disk.mkdir(exist_ok=True)
    (disk / "foreign").mkdir()
    (disk / "foreign" / "file").write_text("x", encoding="utf-8")
    _older(disk / "foreign")
    return disk / "foreign"


@pytest.mark.parametrize("when", ["the App isn't revoked", "its erase is refused", "its folder is being removed"])
def test_the_clean_up_leaves_what_has_no_session_behind_a_linked_workspaces_folder(server, tmp_path, monkeypatch, caplog, when):
    disk, link = tmp_path / "disk", server.folder / "workspaces"
    if when == "the App isn't revoked":
        main = server.m.db.main
        main.write(lambda: main.conn.execute("UPDATE api_keys SET erase_after = NULL, revoked_at = NULL WHERE id = ?", (server.id,)))
    if when == "its folder is being removed":
        with stuck(monkeypatch, "stuck"):
            assert server.sweep() == 0
        link.rename(tmp_path / "before")
    else:
        link.rename(disk)
    foreign = _foreign(disk)
    _dir_link(link, disk)
    if when == "its erase is refused":
        (server.folder / "transcripts").rename(tmp_path / "other-disk")
        _foreign(tmp_path / "other-disk")
        _dir_link(server.folder / "transcripts", tmp_path / "other-disk")
    for _ in range(2):
        assert server.sweep() == 0
    assert (foreign / "file").exists() and there(link)
    assert server.m.maintenance.last_report["kept"] == 1 and server.m.maintenance.last_report["orphans_removed"] == 0
    assert said(caplog).count(f"cleanup kept workspace {link / 'foreign'}") == 1      # named once, not in each clean-up


def test_a_workspace_behind_a_linked_workspaces_folder_still_gets_its_retention(server, tmp_path):
    """Somebody moved the folder to another disk on purpose."""
    disk, link = tmp_path / "disk", server.folder / "workspaces"
    main = server.m.db.main
    main.write(lambda: main.conn.execute("UPDATE api_keys SET erase_after = NULL, revoked_at = NULL WHERE id = ?", (server.id,)))
    link.rename(disk)
    _dir_link(link, disk)
    sid, other = server.sids
    store = server.m.db.for_session(sid)
    store.write(lambda: store.conn.execute("UPDATE sessions SET updated_at = 1 WHERE id = ?", (sid,)))
    server.sweep()
    assert not there(disk / sid) and there(disk / other)
    assert server.m.db.sessions.get_session(sid)["workspace_removed"] == 1


@pytest.mark.parametrize("whose", ["a member's", "the owner's"])
def test_only_the_owners_own_workspaces_folder_is_cleaned_behind_a_link(tmp_path, monkeypatch, whose):
    """The owner says in the configuration where that is."""
    m = _manager(tmp_path, monkeypatch)
    try:
        root = m.cfg.workspaces_dir if whose == "the owner's" else m.cfg.data_dir / "users" / "u-one" / "workspaces"
        root.parent.mkdir(parents=True, exist_ok=True)
        if root.exists():
            root.rmdir()
        foreign = _foreign(tmp_path / "disk")
        _dir_link(root, tmp_path / "disk")
        _, report = _cleanup(m)
        assert there(foreign) == (whose == "a member's")
        assert [entry["session"] for entry in report["kept"]] == ([str(root / "foreign")] if there(foreign) else [])
    finally:
        m.db.close()
