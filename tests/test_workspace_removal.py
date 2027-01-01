"""Only a session's own workspace is removed or handed back, an erase removes files that a sandbox left to another user, and
no answer says "removed" of a workspace that was kept.

Nothing here needs root or Docker: `docker` is the stand-in of `test_maintenance_workspace_errors`, which records the command
lines, and another user's files are ones that `remove_tree` refuses until that has run."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import maintenance as maintenance_mod, manager as manager_mod, namespace_audit, projects, storage
from harness.config import Project
from harness.manager import HarnessError
from test_app_stores import _session
from test_erase_workspace import app, there  # noqa: F401 - a fixture among them
from test_failed_clone_keeps_files import until
from test_fileops_checked_open import _dir_link
from test_maintenance_workspace_errors import (_cleanup, _expired, _fake_docker, _foreign, _manager, _no_docker_executable,
                                               _refuse)
from test_namespace_audit import setup  # noqa: F401 - a fixture
from waits import scaled

_REAL_DOCKER = maintenance_mod._docker
OWNER = {"Tailscale-User-Login": "owner@example.com"}
KEPT = ("the workspace was not removed: the place in the session's record could not be confirmed as the session's own folder "
        "on this server")


def runs(docker) -> list[str]:
    return [line for line in docker.calls if line.startswith("run ")]


@pytest.fixture
def docker(monkeypatch):
    """Files of another user, on a host where the hand-back works."""
    _foreign(monkeypatch)
    return _fake_docker(monkeypatch)


def left_by_a_sandbox(monkeypatch, docker, *folders: Path) -> list[Path]:
    """`folders` hold files that an erase can't remove before Docker has handed their folder back. Returns what was tried."""
    real, tried = manager_mod.remove_tree, []

    def remove_tree(path):
        tried.append(Path(path))
        handed_back = docker.exit_code == 0 and not docker.hang and not docker.missing \
            and any(f"source={Path(path).resolve()}," in line for line in runs(docker))
        if path in folders and not handed_back:
            raise PermissionError(13, "Permission denied", str(path))
        real(path)
    monkeypatch.setattr(manager_mod, "remove_tree", remove_tree)
    return tried


class Held:
    """The hand-back's container runs until `let_go`."""

    def __init__(self, docker):
        self.running, self._go = threading.Event(), threading.Event()
        docker.on_run = self._run

    def _run(self) -> None:
        self.running.set()
        assert self._go.wait(scaled(30))

    def let_go(self) -> None:
        self._go.set()


# ---------------------------------------------------------------- an erase and files of another user

def test_an_erase_hands_the_sessions_own_folder_back_and_removes_it(app, monkeypatch, docker):  # noqa: F811
    sid, own = app.session()
    tried = left_by_a_sandbox(monkeypatch, docker, own)
    assert app.erase(sid) == 204
    assert not there(own)
    (run,) = runs(docker)
    assert f"--mount type=bind,source={own.resolve()},target=/w " in run and run.endswith(" /w") and " chown -R " in run
    assert tried.count(own) == 2


@pytest.mark.parametrize("fault", ["fails", "takes too long", "is missing"])
def test_an_erase_whose_hand_back_fails_keeps_the_session_and_a_retry_goes_on(app, monkeypatch, docker, fault):  # noqa: F811
    sid, own = app.session()
    left_by_a_sandbox(monkeypatch, docker, own)
    with monkeypatch.context() as patch:
        if fault == "is missing":
            patch.setattr(maintenance_mod, "_docker", _REAL_DOCKER)
            spawned = _no_docker_executable(patch)
        docker.exit_code, docker.hang = int(fault == "fails"), fault == "takes too long"
        assert app.erase(sid) == 503
        assert (own / "stuck").exists()
        assert spawned[0][:2] == ["docker", "run"] if fault == "is missing" else len(runs(docker)) == 1
    docker.exit_code, docker.hang = 0, False
    assert app.erase(sid) == 204 and not there(own)


def test_an_erase_tries_once_more_and_no_third_time(app, monkeypatch, docker):  # noqa: F811
    sid, own = app.session()
    calls = []

    def remove_tree(path):
        calls.append(path)
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(manager_mod, "remove_tree", remove_tree)
    assert app.erase(sid) == 503
    assert calls.count(own) == 2 and len(runs(docker)) == 1 and (own / "stuck").exists()


def test_files_of_the_servers_own_user_are_not_handed_back(app, monkeypatch):  # noqa: F811
    docker = _fake_docker(monkeypatch)
    monkeypatch.setattr(maintenance_mod, "_owned_by_other", lambda path, uid: False)
    monkeypatch.setattr(maintenance_mod, "_daemon_ids", lambda: (1001, 1001))
    sid, own = app.session()
    left_by_a_sandbox(monkeypatch, docker, own)
    assert app.erase(sid) == 503
    assert docker.calls == [] and (own / "stuck").exists()


def test_a_hand_back_holds_up_no_other_request(app, monkeypatch, docker):  # noqa: F811
    """Also none of the same App. Only the session itself is held."""
    (sid, own), (other, others) = app.session(), app.session()
    left_by_a_sandbox(monkeypatch, docker, own)
    held = Held(docker)
    with ThreadPoolExecutor(1) as pool:
        erased = pool.submit(app.client.delete, f"/api/v1/sessions/{sid}", headers=app.auth)
        try:
            until(lambda: held.running.is_set() or erased.done(), what="the container runs")
            assert held.running.is_set(), erased.result().text
            assert app.erase(other) == 204 and not there(others)
            again = app.client.delete(f"/api/v1/sessions/{sid}", headers=app.auth)
            assert again.status_code == 409 and "an erasure of this session is in progress" in again.text
            assert there(own) and not erased.done()
        finally:
            held.let_go()
        assert erased.result(scaled(30)).status_code == 204
    assert not there(own) and app.m.db.sessions.get_session(sid) is None


def test_an_erase_waits_for_no_other_hand_back(app, monkeypatch, docker):  # noqa: F811
    """Each needs a thread for as long as its container runs, and so do other requests. So only some run at once, and one
    more isn't done and can be repeated."""
    made = [app.session() for _ in range(manager_mod.MOST_HAND_BACKS + 1)]
    left_by_a_sandbox(monkeypatch, docker, *(own for _, own in made))
    held, (last, own) = Held(docker), made.pop()
    with ThreadPoolExecutor(len(made)) as pool:
        erased = [pool.submit(app.client.delete, f"/api/v1/sessions/{sid}", headers=app.auth) for sid, _ in made]
        try:
            until(lambda: len(runs(docker)) == len(made) or any(one.done() for one in erased), what="the containers run")
            assert app.erase(last) == 503
            assert there(own) and len(runs(docker)) == len(made) and not any(one.done() for one in erased)
        finally:
            held.let_go()
        assert [one.result(scaled(30)).status_code for one in erased] == [204] * len(made)
    assert app.erase(last) == 204 and not any(there(folder) for _, folder in [*made, (last, own)])


def test_an_erase_cancelled_during_its_hand_back_blocks_no_later_one(app, monkeypatch, docker):  # noqa: F811
    """The session stays held until the container has ended, and no receipt of an erase is left open."""
    (sid, own), (other, _) = app.session(), app.session()
    left_by_a_sandbox(monkeypatch, docker, own)
    held = Held(docker)

    async def cut_short():
        erase = asyncio.create_task(app.m.erase_session(sid))
        while not held.running.is_set() and not erase.done():
            await asyncio.sleep(0.01)
        assert held.running.is_set()
        erase.cancel()
        await asyncio.sleep(0.05)
        assert app.m.operations == {sid: "erase"} and not erase.done()
        held.let_go()
        with pytest.raises(asyncio.CancelledError):
            await erase
        assert app.m.operations == {}
    try:
        app.client.portal.call(cut_short)
    finally:
        held.let_go()
    assert app.m.db.sessions.get_session(sid) is not None and there(own)
    assert app.erase(other) == 204
    assert app.erase(sid) == 204 and not there(own)


def test_no_message_is_taken_between_a_hand_back_and_the_second_try(app, monkeypatch, docker):  # noqa: F811
    """The second try waits for another erase of the same App. The first has removed files already, so the session is held."""
    sid, own = app.session()
    left_by_a_sandbox(monkeypatch, docker, own)
    held = Held(docker)

    async def erase():
        erased = asyncio.create_task(app.m.erase_session(sid))
        while not held.running.is_set() and not erased.done():
            await asyncio.sleep(0.01)
        async with app.m._erase_lock(app.id):
            held.let_go()
            for _ in range(20):
                with pytest.raises(HarnessError) as refused:
                    await app.m.send(sid, "still in use")
                assert refused.value.status == 409
                await asyncio.sleep(0.01)
        return await erased
    try:
        assert app.client.portal.call(erase) is True
    finally:
        held.let_go()
    assert not there(own) and app.m.operations == {}


@pytest.mark.parametrize("by", ["the clean-up", "a request"])
def test_a_cancelled_hand_back_ends_with_its_container(app, monkeypatch, docker, by):  # noqa: F811
    """The container is asked to go by its name, so neither the server's stop nor the session waits for its whole time."""
    sid, own = app.session()
    expire(app, sid)
    left_by_a_sandbox(monkeypatch, docker, own)
    held = Held(docker)
    docker.on_rm = held.let_go

    async def stop():
        cleanup = app.m.maintenance
        work = asyncio.create_task(cleanup.cleanup() if by == "the clean-up" else app.m.erase_session(sid))
        while not held.running.is_set() and not work.done():
            await asyncio.sleep(0.01)
        assert held.running.is_set()
        if by == "the clean-up":
            cleanup._task = work
            stopped = asyncio.create_task(cleanup.stop())
        else:
            work.cancel()
            stopped = asyncio.gather(work, return_exceptions=True)
        await asyncio.wait([stopped], timeout=scaled(10))
        return stopped.done() and work.cancelled()
    try:
        assert app.client.portal.call(stop)
    finally:
        held.let_go()
    assert f"rm -f {docker.helper()}" in docker.calls
    docker.on_run = None
    assert app.m.operations == {} and there(own) and app.erase(sid) == 204


@pytest.mark.parametrize("by", ["the clean-up", "a request"])
def test_an_erase_cancelled_while_it_removes_files_starts_no_hand_back(app, monkeypatch, docker, by):  # noqa: F811
    """The refusal comes after the cancel, and must not hide it: a server that stops starts no container."""
    sid, own = app.session()
    expire(app, sid)
    removing, go_on = threading.Event(), threading.Event()

    def refused_late(path):
        removing.set()
        go_on.wait(scaled(30))
        _refused(path)
    _foreign(monkeypatch)
    monkeypatch.setattr(manager_mod, "remove_tree", refused_late)

    async def stop():
        work = asyncio.create_task(app.m.sweep_app_data() if by == "the clean-up" else app.m.erase_session(sid))
        while not removing.is_set() and not work.done():
            await asyncio.sleep(0.01)
        work.cancel()
        await asyncio.sleep(0.05)
        go_on.set()
        await asyncio.wait([work], timeout=scaled(30))
        return work.cancelled()
    try:
        assert app.client.portal.call(stop)
    finally:
        go_on.set()
    assert runs(docker) == [] and app.m.operations == {}
    assert "started" in receipts(app) and len(receipts(app)) == 2       # begun and settled: it blocks no later erase


def test_what_docker_says_in_no_text_ends_like_any_failure(app, monkeypatch):  # noqa: F811
    _foreign(monkeypatch)
    sid, own = app.session()
    monkeypatch.setattr(manager_mod, "remove_tree", _refused)
    real = subprocess.run
    says = [sys.executable, "-c", r"import sys; sys.stderr.buffer.write(b'chown: \x81\xff'); sys.exit(1)"]
    monkeypatch.setattr(maintenance_mod.subprocess, "run", lambda args, **kwargs: real(says, **kwargs))
    assert app.erase(sid) == 503 and (own / "stuck").exists()


def _refused(path):
    raise PermissionError(13, "Permission denied", str(path))


# ---------------------------------------------------------------- the retention and a session that is used again

def expire(app, *sids) -> None:  # noqa: F811
    with contextlib.closing(sqlite3.connect(app.m.db.store_path(app.id))) as con, con:
        for sid in sids:
            con.execute("UPDATE sessions SET created_at = 1, retention_days = 1 WHERE id = ?", (sid,))
            con.execute("UPDATE events SET ts = 1 WHERE session_id = ?", (sid,))


def receipts(app) -> list[str]:  # noqa: F811
    return [row["outcome"] for row in namespace_audit._erase_rows(app.m.db, app.id)]


def test_the_retention_spares_a_session_used_during_anothers_hand_back(app, monkeypatch, docker, caplog):  # noqa: F811
    made = dict([app.session(), app.session()])
    expire(app, *made)
    first, second = [r["id"] for r in app.m.db.for_app(app.id).sessions.session_activity() if r["id"] in made]
    left_by_a_sandbox(monkeypatch, docker, made[first])
    held = Held(docker)
    with ThreadPoolExecutor(1) as pool:
        sweep = pool.submit(app.client.portal.call, app.m.sweep_app_data)
        try:
            until(lambda: held.running.is_set() or sweep.done(), what="the container runs")
            assert held.running.is_set()
            sent = app.client.post(f"/api/v1/sessions/{second}/messages", headers=app.auth, json={"content": "still in use"})
            assert sent.status_code == 200, sent.text
            app.m.db.sessions.update_session(second, status="done")      # the run is over, and only the age says it
        finally:
            held.let_go()
        assert sweep.result(scaled(30))["sessions_expired"] == [first]
    assert app.m.db.sessions.get_session(first) is None and not there(made[first])
    assert app.m.db.sessions.get_session(second) is not None and (made[second] / "stuck").exists()
    # Nothing was tried with the second one, so there is nothing to look at.
    assert sorted(receipts(app)) == ["failure", "ok", "started", "started"] and "inspect" not in caplog.text


def test_the_retention_asks_once_more_when_the_session_is_held(app, monkeypatch, caplog):  # noqa: F811
    """A message can come after the first look, up to the moment when the session is held."""
    sid, own = app.session()
    expire(app, sid)
    claim = app.m._erase_claim

    @contextlib.asynccontextmanager
    async def after_a_message(sid_, kept):
        await app.m.send(sid_, "still in use")
        async with claim(sid_, kept):
            yield
    monkeypatch.setattr(app.m, "_erase_claim", after_a_message)
    assert app.client.portal.call(app.m.sweep_app_data)["sessions_expired"] == []
    assert (own / "stuck").exists() and app.m.db.sessions.get_session(sid)["status"] == "queued"
    assert "inspect" not in caplog.text and app.m.operations == {}
    monkeypatch.setattr(app.m, "_erase_claim", claim)
    assert app.erase(sid) == 204        # a delete that is asked for doesn't look at the age


async def sweep_beside_a_run(app, sid):  # noqa: F811
    """A clean-up while session `sid` has a run in the server, one that nothing ends."""
    run = app.m.tasks[sid] = asyncio.create_task(asyncio.Event().wait())
    try:
        return await app.m.sweep_app_data()
    finally:
        app.m.tasks.pop(sid, None)
        run.cancel()


def test_a_run_that_goes_on_keeps_its_session_whatever_its_age(app):  # noqa: F811
    sid, own = app.session()
    expire(app, sid)
    app.m.db.sessions.update_session(sid, status="running")
    assert app.client.portal.call(sweep_beside_a_run, app, sid)["sessions_expired"] == [] and (own / "stuck").exists()
    assert receipts(app) == []
    app.m.db.sessions.update_session(sid, status="done")
    assert app.client.portal.call(app.m.sweep_app_data)["sessions_expired"] == [sid] and not there(own)


@pytest.mark.parametrize("state", ["queued", "waiting_target", "waiting_approval", "waiting_app", "waiting_limit"])
def test_a_run_that_only_waits_goes_by_the_age_of_its_session(app, state):  # noqa: F811
    """Some of these waits never end, so they can't keep a session. A message does, since it makes the age new."""
    sid, own = app.session()
    expire(app, sid)
    app.m.db.sessions.update_session(sid, status=state)

    async def after_a_message():
        app.m.tasks[sid] = waits = asyncio.create_task(asyncio.Event().wait())
        await app.m.send(sid, "still in use")
        waits.cancel()
        return await sweep_beside_a_run(app, sid)
    assert app.client.portal.call(after_a_message)["sessions_expired"] == [] and (own / "stuck").exists()
    expire(app, sid)
    assert app.client.portal.call(sweep_beside_a_run, app, sid)["sessions_expired"] == [sid] and not there(own)


def test_a_target_that_never_comes_back_does_not_keep_a_session(app, monkeypatch):  # noqa: F811
    """The run stands in the runner's own wait, which has no limit."""
    sid, own = app.session()

    async def never(name):
        await asyncio.Event().wait()
    monkeypatch.setattr(app.m.runner.hub, "wait_online", never)
    monkeypatch.setattr(app.m.runner.hub, "startup_grace", lambda: 0)
    app.m.db.sessions.update_session(sid, status="queued", target="gone")

    async def sweep():
        app.m._spawn_task(sid, app.m.runner._wait_for_target(sid))
        while sid in app.m.tasks and app.m.db.sessions.get_session(sid)["status"] != "waiting_target":
            await asyncio.sleep(0.01)
        expire(app, sid)
        return await app.m.sweep_app_data()
    assert app.client.portal.call(sweep)["sessions_expired"] == [sid]
    assert app.m.db.sessions.get_session(sid) is None and sid not in app.m.tasks


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_run_that_can_not_be_taken_up_goes_by_the_age_of_its_session(app, monkeypatch, status):  # noqa: F811
    """After a start the row can still say `running`, but the server works on nothing."""
    sid, own = app.session()
    expire(app, sid)
    app.m.db.sessions.update_session(sid, status=status)

    async def can_not(s):
        raise OSError("made up")
    monkeypatch.setattr(app.m.runner, "mark_recovered_place", can_not)
    app.m.not_resumed[sid] = "made up"
    assert app.client.portal.call(app.m.sweep_app_data)["sessions_expired"] == [sid] and not there(own)


def test_a_spared_session_does_not_hide_that_the_clean_up_is_cancelled(app, monkeypatch):  # noqa: F811
    made = dict([app.session(), app.session()])
    expire(app, *made)
    asked = []

    async def used_again(sid, **kwargs):
        asked.append(sid)
        asyncio.current_task().cancel()
        raise manager_mod.UsedAgain()
    monkeypatch.setattr(app.m, "erase_session", used_again)

    async def sweep():
        work = asyncio.create_task(app.m.sweep_app_data())
        await asyncio.wait([work], timeout=scaled(30))
        return work.cancelled()
    assert app.client.portal.call(sweep) and len(asked) == 1


@pytest.mark.parametrize("days", [None, 1e6])
def test_the_retention_goes_by_the_apps_default_of_now(app, monkeypatch, docker, days):  # noqa: F811
    """The owner makes it longer, or takes it away, while another session's container runs."""
    made = dict([app.session(), app.session()])
    expire(app, *made)
    with contextlib.closing(sqlite3.connect(app.m.db.store_path(app.id))) as con, con:
        con.execute("UPDATE sessions SET retention_days = NULL")
    app.m.db.main.apps.set_app_retention(app.id, 1)
    first, second = [r["id"] for r in app.m.db.for_app(app.id).sessions.session_activity() if r["id"] in made]
    left_by_a_sandbox(monkeypatch, docker, made[first])
    held = Held(docker)
    with ThreadPoolExecutor(1) as pool:
        sweep = pool.submit(app.client.portal.call, app.m.sweep_app_data)
        try:
            until(lambda: held.running.is_set() or sweep.done(), what="the container runs")
            app.m.db.main.apps.set_app_retention(app.id, days)
        finally:
            held.let_go()
        assert sweep.result(scaled(30))["sessions_expired"] == [first]
    assert app.m.db.sessions.get_session(second) is not None and (made[second] / "stuck").exists()


def test_a_message_that_an_ended_run_left_behind_does_not_keep_a_session_for_good(app):  # noqa: F811
    """No run is going to take it: only its age counts."""
    sid, own = app.session(inbox=["never read"])
    expire(app, sid)
    assert app.client.portal.call(app.m.sweep_app_data)["sessions_expired"] == [sid] and not there(own)


# ---------------------------------------------------------------- whose folder is handed back

def test_a_link_to_another_sessions_folder_is_not_handed_back(tmp_path, monkeypatch, docker):
    m = _manager(tmp_path, monkeypatch)
    try:
        others = _expired(m, "other")
        link = m.cfg.workspaces_dir / "one"
        _dir_link(link, others)
        _refuse(monkeypatch, {"one"})
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(link, m.cfg.workspaces_dir)
        assert docker.calls == [] and (others / "out" / "result.txt").exists()
    finally:
        m.db.close()


def test_a_folder_swapped_for_a_link_before_the_hand_back_is_not_followed(app, tmp_path, monkeypatch, docker):  # noqa: F811
    (sid, own), (other, others) = app.session(), app.session()
    real = manager_mod.remove_tree

    def remove_tree(path):
        if path == own and not (tmp_path / "moved").exists():
            own.rename(tmp_path / "moved")
            _dir_link(own, others)
            raise PermissionError(13, "Permission denied", str(path))
        real(path)
    monkeypatch.setattr(manager_mod, "remove_tree", remove_tree)
    assert app.erase(sid) == 503
    assert docker.calls == [] and (others / "stuck").exists()
    assert app.erase(sid) == 204 and not there(own)      # the link alone
    assert (others / "stuck").exists() and app.m.db.sessions.get_session(other) is not None


@pytest.mark.parametrize("whose", ["its own", "another session's"])
def test_only_the_sessions_own_git_folder_is_handed_back(tmp_path, monkeypatch, docker, whose):
    m = _manager(tmp_path, monkeypatch)
    try:
        others = _expired(m, "other")
        own = _expired(m, "one", workspace=None if whose == "its own" else others)
        for folder in (own, others):
            (folder / ".git").mkdir()

        def work():
            if not docker.calls:
                raise projects.LoginStays(PermissionError(13, "Permission denied"), denied=True)
        ran = m.runner._with_own_git_dir(m.db.sessions.get_session("one"), work)
        if whose == "its own":
            asyncio.run(ran)
            assert len(runs(docker)) == 1 and f"source={own.resolve()}," in runs(docker)[0]
        else:
            with pytest.raises(projects.LoginStays):
                asyncio.run(ran)
            assert docker.calls == []
    finally:
        m.db.close()


# ---------------------------------------------------------------- a workspace that was kept

@pytest.fixture
def wrong(tmp_path, monkeypatch):
    """The record of session `wrong` names the workspace of session `other`."""
    m = _manager(tmp_path, monkeypatch)
    m.cfg.projects["proj"] = Project(name="proj", repo="https://example.invalid/repo.git")
    others = _expired(m, "other")
    own = m.cfg.workspaces_dir / "wrong"
    own.mkdir()

    async def remove():
        pass
    monkeypatch.setattr(projects, "discard", lambda project, branch, **_: None)
    monkeypatch.setattr(m.runner, "sandbox", lambda s: SimpleNamespace(remove=remove))

    def insert(**fields) -> None:
        m.db.sessions.insert_session(_session("wrong", **{"workspace": str(others), "project": "proj",
                                                          "branch": "agent/wrong", "base_branch": "main", **fields}))
        m.db.sessions.add_checkpoint("wrong", 1, "a" * 40, "b" * 40, "main")
        (storage.checkpoints_dir(m.cfg, "owner") / "wrong").mkdir(parents=True)

    def kept() -> dict:
        assert (others / "out" / "result.txt").exists() and own.exists()
        row = m.db.sessions.get_session("wrong")
        assert row["workspace_removed"] == 0 and row["review"] == "discarded"
        # The session is still there, and so is what it can go back to.
        assert (storage.checkpoints_dir(m.cfg, "owner") / "wrong").is_dir()
        assert m.db.sessions.checkpoints("wrong", hidden=None)
        return row
    yield SimpleNamespace(m=m, insert=insert, kept=kept, own=own)
    m.db.close()


def test_a_discard_that_kept_the_workspace_says_so(wrong):
    wrong.insert(base_commit="a" * 40)
    said = asyncio.run(wrong.m.review("wrong", "discard"))["review_detail"]
    assert said == wrong.kept()["review_detail"] == f"branch deleted; {KEPT}"
    with pytest.raises(HarnessError) as again:
        asyncio.run(wrong.m.review("wrong", "discard"))
    assert again.value.status == 409 and str(again.value) == "this session was discarded already"


def test_a_discard_that_removed_the_workspace_says_so(wrong):
    wrong.insert(base_commit="a" * 40, workspace=str(wrong.own))
    assert asyncio.run(wrong.m.review("wrong", "discard"))["review_detail"] == "branch deleted and workspace removed"
    assert not wrong.own.exists() and wrong.m.db.sessions.get_session("wrong")["workspace_removed"] == 1
    with pytest.raises(HarnessError, match="the session's workspace is gone"):
        asyncio.run(wrong.m.review("wrong", "discard"))


def test_a_compared_session_dropped_before_its_checkout_says_that_its_workspace_was_kept(wrong):
    wrong.insert(base_commit="")
    asyncio.run(wrong.m._compare_drop("wrong"))
    assert wrong.kept()["review_detail"] == f"stopped before its repository was checked out; {KEPT}"


def test_a_comparison_that_did_not_start_says_that_a_workspace_was_kept(wrong, monkeypatch):
    wrong.insert(base_commit="", compare_group="g")

    async def fails(sid, context=None):
        raise OSError("made up")
    monkeypatch.setattr(wrong.m, "_compare_drop", fails)
    asyncio.run(wrong.m._compare_rollback([{"id": "wrong"}]))
    assert wrong.kept()["review_detail"] == f"compare group failed to start; {KEPT}"


# ---------------------------------------------------------------- a deleted chat

@pytest.mark.parametrize("place", ["its own", "another session's", "outside"])
def test_a_deleted_chat_takes_its_own_checkpoints_and_says_what_was_kept(setup, tmp_path, place):  # noqa: F811
    m, client, *_ = setup
    others = _expired(m, "other")
    own, outside = m.cfg.workspaces_dir / "chat1", tmp_path / "before" / "chat1"
    for folder in (own, outside):
        folder.mkdir(parents=True)
        (folder / "file").write_text("x", encoding="utf-8")
    named = {"its own": own, "another session's": others, "outside": outside}[place]
    m.db.sessions.insert_session(_session("chat1", workspace=str(named), kind="chat"))
    m.db.sessions.add_checkpoint("chat1", 1, "a" * 40, "b" * 40, "main")
    checkpoints = storage.checkpoints_dir(m.cfg, "owner")
    (checkpoints / "chat1" / "turns").mkdir(parents=True)

    answer = client.delete("/chats/chat1", headers=OWNER)
    assert answer.status_code == 200
    assert answer.json() == {"deleted": "chat1", **({} if place == "its own" else {"note": KEPT})}
    assert m.db.sessions.get_session("chat1") is None
    assert not there(checkpoints / "chat1") and (checkpoints / "other").is_dir()
    assert there(own) == (place != "its own")
    assert (outside / "file").exists() and (others / "out" / "result.txt").exists()


def test_a_chat_stays_while_its_checkpoints_can_not_be_removed(tmp_path, monkeypatch):
    """Without the chat nothing would name them any more."""
    m = _manager(tmp_path, monkeypatch)
    try:
        others = _expired(m, "other")
        _expired(m, "chat1", workspace=others, kind="chat")
        with monkeypatch.context() as patch:
            _refuse(patch, {"chat1"})
            with pytest.raises(PermissionError):
                m.delete_chat("chat1")
        assert m.db.sessions.get_session("chat1") and m.db.sessions.checkpoints("chat1", hidden=None)
        assert m.delete_chat("chat1") == KEPT
        assert m.db.sessions.get_session("chat1") is None
    finally:
        m.db.close()


def test_the_clean_up_keeps_the_checkpoints_of_a_session_whose_workspace_it_kept(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        outside = tmp_path / "before" / "one"
        outside.mkdir(parents=True)
        _expired(m, "one", workspace=outside)
        _, report = _cleanup(m)
        assert [entry["session"] for entry in report["kept"]] == ["one"] and outside.is_dir()
        assert (storage.checkpoints_dir(m.cfg, "owner") / "one").is_dir() and m.db.sessions.checkpoints("one", hidden=None)
    finally:
        m.db.close()


# ---------------------------------------------------------------- the end of a tools-only run

@pytest.mark.parametrize("place", ["its own", "another session's", "below its own", "the workspaces folder", "outside",
                                   "a link out"])
def test_the_end_of_a_tools_only_run_removes_only_the_sessions_own_folder(tmp_path, monkeypatch, caplog, place):
    m = _manager(tmp_path, monkeypatch)
    try:
        others, own, outside = _expired(m, "other"), m.cfg.workspaces_dir / "one", tmp_path / "before"
        outside.mkdir()
        (outside / "file").write_text("x", encoding="utf-8")
        if place == "a link out":
            _dir_link(own, outside)
        else:
            (own / "sub").mkdir(parents=True)
        named = {"another session's": others, "below its own": own / "sub", "the workspaces folder": own.parent,
                 "outside": outside}.get(place, own)
        m.db.sessions.insert_session(_session("one", workspace=str(named), kind="tools_only"))
        m.runner._clear_tools_only_workspace(m.db.sessions.get_session("one"))
        assert there(own) == (place != "its own")
        assert (others / "out" / "result.txt").exists() and (outside / "file").exists()
        assert ("not removing the working directory of one" in caplog.text) == (place != "its own")
    finally:
        m.db.close()
