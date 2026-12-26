"""Sessions beside each other while host git reads their objects: the clean-up of many workspaces, a rewind that is
undone, the runs of a hosted backend, and an App's sessions beside the owner's."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from host_git import needs_host_git
from test_app_stores import _session
from test_checkpoints import two_edits
from test_daemon import Script, make_cfg, wait_status
from test_phase3 import finished, project_cfg
from test_phase8 import _claude_manager
from test_unpushed_commits import (BRANCH, REPO, SID, add_ignored_worktree, add_nested, make_source, make_workspace,
                                   sh)
from test_workspace_object_limits import without_links

from harness import catalog, checkpoints, projects
from harness import maintenance as maintenance_mod
from harness.config import Project
from harness.manager import Manager
from harness.principal import OWNER_USER_ID

pytestmark = needs_host_git


# ---------------------------------------------------------------- the clean-up

def without_work(root: Path, kind: str) -> tuple[Path, Project, str]:
    """A workspace that can go, with another repository inside it, and a linked worktree if nothing is to be saved."""
    ws = root / SID
    if kind == "local":
        source = make_source(root / "source")
        project = Project(name="p", repo=str(source))
        base = projects.prepare(project, ws, SID)["base_commit"]
    else:
        base = make_workspace(ws)[2]
        project = Project(name="p", repo=REPO)
    add_nested(ws, "nested", pushed=True)
    if kind != "local":
        add_ignored_worktree(ws)
    return ws, project, base


@pytest.mark.parametrize("kind", ["local", "with an address"])
def test_a_workspace_stays_when_there_is_no_room_for_any_step_of_its_check(tmp_path, monkeypatch, kind):
    ws, project, base = without_work(tmp_path, kind)
    real, seen, fails, edits = projects._workspace_objects, [], [], []

    def objects(*args):
        seen.append(args)
        if len(seen) in fails:
            raise projects._no_room("other calls are copying some")
        return real(*args)
    monkeypatch.setattr(projects, "_workspace_objects", objects)

    def check() -> str:
        if kind == "local":     # to be saved in the source each time
            (ws / "late").write_text(f"{len(edits)}\n", encoding="utf-8")
            edits.append(1)
        seen.clear()
        return projects.reason_to_keep(project, ws, SID, BRANCH, base)
    assert check() == ""
    steps = len(seen)
    assert steps >= 3
    if kind == "local":     # the commit and the push are among the steps
        assert sh(tmp_path / "source", "show", f"{BRANCH}:late") == "0"
    for step in range(1, steps + 1):
        fails[:] = [step]
        assert "try again" in check(), step
    assert projects._BYTES.in_all() == 0


def test_a_clean_up_gets_through_many_workspaces(tmp_path, monkeypatch):
    """Each gives back what it took: there is room for the copies of a few of them only."""
    async def no_docker(args, timeout=60, input_=None):
        return 0, "", ""
    monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)
    monkeypatch.setattr(catalog, "get_project", lambda *_a: Project(name="scratch", repo=REPO))
    without_links(monkeypatch)
    m, old = Manager(make_cfg(tmp_path), chat=Script([])), time.time() - 30 * 86400
    sids = [f"{number:010x}" for number in range(1, 13)]
    for sid in sids:
        ws = m.cfg.workspaces_dir / sid
        base = make_workspace(ws)[2]
        m.db.sessions.insert_session(_session(sid, workspace=str(ws), branch=BRANCH, base_commit=base,
                                              created_at=old, updated_at=old))
    most, real = [], projects._Taken.charge

    def charge(self, size, target):
        real(self, size, target)
        most.append(projects._BYTES.in_all())
    monkeypatch.setattr(projects._Taken, "charge", charge)
    monkeypatch.setattr(projects, "_COPIED_IN_ALL", 40 * 9 * 4096)      # nine objects each, and a quarter for a session
    try:
        report = asyncio.run(m.maintenance.cleanup())
        assert report["kept"] == 0 and report["workspaces_removed"] == 12, report
    finally:
        m.db.close()
    assert most and projects._BYTES.in_all() == 0


# ---------------------------------------------------------------- a rewind that is undone

@pytest.mark.parametrize("branch", ["there", "not there"])
def test_head_and_the_index_are_put_back_without_room_for_the_branch(tmp_path, monkeypatch, branch):
    ws = tmp_path / SID
    make_workspace(ws)
    name = BRANCH if branch == "there" else "agent/another"
    before = checkpoints.git_state(ws, name)
    assert before is not None and bool(before["tip"]) is (branch == "there")
    sh(ws, "checkout", "-q", "--detach", "HEAD~1")
    index = (ws / ".git" / "index").read_bytes()
    assert index != before["index"]
    waits = []
    monkeypatch.setattr(projects, "_COPIED_IN_ALL", 0)
    monkeypatch.setattr(projects.time, "sleep", waits.append)
    without_links(monkeypatch)
    with pytest.raises(projects.ObjectsLimit, match="try again"):
        checkpoints.put_git_state(ws, before)
    assert [wait for wait in waits if wait in projects.SHORT_ROOM_WAITS] == list(projects.SHORT_ROOM_WAITS)
    assert (ws / ".git" / "HEAD").read_bytes() == before["head"]
    assert (ws / ".git" / "index").read_bytes() == before["index"]


# ---------------------------------------------------------------- whose session it is

def test_an_apps_sessions_count_for_the_app(tmp_path):
    async def body():
        m = Manager(project_cfg(tmp_path, str(make_source(tmp_path / "source"))), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        users = [projects._session_of(Path(s["workspace"])).user]
        for kind in ("device", "app", "app"):       # a device is the owner's own
            app = m.db.credentials.create_api_key("k", "sessions", kind=kind)[0]["id"]
            m.db.sessions.update_session(s["id"], app_id=app)
            users.append(projects._session_of(Path(s["workspace"])).user)
        assert users[:2] == [OWNER_USER_ID] * 2 and len(set(users)) == 3
        await m.stop()
    asyncio.run(body())


# ---------------------------------------------------------------- the runs of a hosted backend

def test_another_run_has_the_backend_while_a_save_waits(tmp_path):
    """The CLI has ended by then, and no longer uses its login."""
    async def body():
        m, made, _ = _claude_manager(tmp_path, "ask", max_sessions=1)
        turns: list[str] = []
        room, waits, real = asyncio.Event(), [], m.runner.save_branch

        async def until(true) -> None:
            async with asyncio.timeout(15):
                while not true():
                    await asyncio.sleep(0.01)

        async def save(sid):
            if not waits:
                waits.append(sid)
                assert sid not in m.runner._cli_sessions and sid not in m.runner._cli_turns and turns == [sid]
                await room.wait()
            await real(sid)
        class Turn:
            async def release(self) -> None:
                turns.append(first)
        m.runner.save_branch = save
        m.runner._credential_lock = lambda _s: m.runner._locks.hold("login")    # an end user's sessions share one
        await m.start()
        first = m.create("one", backend="claude")["id"]
        await wait_status(m, first, "waiting_approval")
        m.runner._cli_turns[first] = Turn()     # as for a CLI on the local model
        m.decide(first, None, approve=True)
        await until(lambda: waits)
        second = m.create("two", backend="claude")["id"]
        try:
            await asyncio.wait_for(wait_status(m, second, "waiting_approval"), 15)
            assert waits == [first] and len(made) == 2 and first in m.tasks
            m.decide(second, None, approve=True)
            await wait_status(m, second, "done")
        finally:
            room.set()
        await asyncio.gather(*m.tasks.values())
        slot = m.runner._backend_slots["claude"]
        assert slot._value == 1 and not m.runner._held_slots
        await m.stop()
    asyncio.run(body())
