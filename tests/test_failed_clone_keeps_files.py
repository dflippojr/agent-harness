"""A session's first clone that fails removes only what it made itself: files that were in the workspace, or that
appear there meanwhile, stay, and the session can try again."""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path

import pytest

from harness.manager import EraseIncomplete
from harness import manager, clone, projects, sandbox
from harness.config import Project
from harness.llm import Completion
from harness.storage import workspaces_dir
from host_git import needs_host_git
from test_daemon import call, events
from test_household import ALICE, H, create_member, household
from waits import scaled

pytestmark = needs_host_git
SID = "abcdef0123"
MINE = {"notes.txt": b"mine\r\n\x00\xff", "deep/er/plan.md": b"a plan\n"}


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@example.com", *args],
                          check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


def repository(path: Path) -> Path:
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", "one")
    return path


def put(ws: Path) -> None:
    for name, content in MINE.items():
        (ws / name).parent.mkdir(parents=True, exist_ok=True)
        (ws / name).write_bytes(content)


def files(ws: Path) -> dict[str, bytes]:
    return {p.relative_to(ws).as_posix(): p.read_bytes() for p in ws.rglob("*") if p.is_file()}


def until(true, what: str) -> None:
    deadline = time.monotonic() + scaled(30)
    while not true():
        assert time.monotonic() < deadline, f"not within the time: {what}"
        time.sleep(0.02)


class Case:
    """A session's first clone, a member's or the owner's, and what may happen while it runs."""

    def __init__(self, way: str, tmp_path: Path, monkeypatch):
        self.way, self.source = way, repository(tmp_path / "source")
        self.ws = tmp_path / "workspaces" / SID
        self.ws.mkdir(parents=True)
        self.meanwhile, self.limits = (lambda: None), {}
        module, name = (clone, "_run_clone") if way == "member" else (projects, "git")
        real = getattr(module, name)

        def cloning(*args, **kwargs):
            if way == "member" or "clone" in args:
                self.meanwhile()
                kwargs |= self.limits
            return real(*args, **kwargs)
        monkeypatch.setattr(module, name, cloning)

    def prepare(self, source: Path | None = None, max_bytes: int | None = None) -> dict:
        source = source or self.source
        if self.way == "member":
            return clone.isolated_prepare(self.ws, source, SID, self.ws.parent, max_bytes)
        return projects.prepare(Project(name="p", repo=str(source)), self.ws, SID, shared=self.way == "shared")

    def beside(self) -> list[str]:
        return sorted(p.name for p in self.ws.parent.iterdir() if p != self.ws)

    def works(self) -> None:
        mode = self.ws.stat().st_mode
        info = self.prepare()
        assert info == {"branch": f"agent/{SID}", "base_branch": "main", "base_commit": sh(self.source, "rev-parse", "HEAD")}
        assert sh(self.ws, "symbolic-ref", "--short", "HEAD") == info["branch"]
        assert sh(self.ws, "status", "--porcelain") == "" and (self.ws / "app.py").read_bytes() == b"VALUE = 1\n"
        assert self.ws.stat().st_mode == mode and self.beside() == []


@pytest.fixture(params=["member", "owner", "shared"])
def case(request, tmp_path, monkeypatch) -> Case:
    return Case(request.param, tmp_path, monkeypatch)


def broken(case: Case) -> Path:
    """A repository whose clone git begins and can't finish: an object is missing."""
    blob = sh(case.source, "rev-parse", "HEAD:app.py")
    copy = repository(case.source.parent / "broken")
    (copy / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    return copy


def test_a_new_session_is_cloned_into_its_empty_workspace(case):
    case.works()


def test_a_workspace_that_has_files_is_refused_and_keeps_them(case):
    put(case.ws)
    for _ in range(2):
        with pytest.raises(projects.GitError) as refusal:
            case.prepare()
        assert "not empty" in refusal.value.shown and "files stay" in refusal.value.shown
        assert "new session" in refusal.value.shown and str(case.ws) not in refusal.value.shown
        assert files(case.ws) == MINE and case.beside() == []


@pytest.mark.parametrize("fails", [True, False])
def test_files_that_appear_while_the_clone_runs_stay(case, fails):
    source = broken(case) if fails else case.source
    case.meanwhile = lambda: put(case.ws)
    with pytest.raises(projects.GitError) as error:
        case.prepare(source)
    assert fails or "not empty" in error.value.shown
    assert files(case.ws) == MINE and case.beside() == []


def without_commits(case: Case) -> Path:
    sh(case.source.parent, "init", "-q", "-b", "main", str(case.source.parent / "empty"))
    return case.source.parent / "empty"


@pytest.mark.parametrize("source", [broken, without_commits])
def test_after_a_clone_that_git_could_not_make_the_next_one_works(case, source):
    with pytest.raises(projects.GitError):
        case.prepare(source(case))
    assert list(case.ws.iterdir()) == [] and case.beside() == []
    case.works()


def test_after_a_clone_that_took_too_long_the_next_one_works(case):
    case.limits = {"timeout": 0}
    with pytest.raises((projects.GitError, subprocess.TimeoutExpired)):
        case.prepare()
    assert list(case.ws.iterdir()) == [] and case.beside() == []
    case.limits = {}
    case.works()


def test_after_a_clone_that_was_too_large_the_next_one_works(tmp_path, monkeypatch):
    case = Case("member", tmp_path, monkeypatch)
    with pytest.raises(clone.QuotaExceeded):
        case.prepare(max_bytes=100)
    assert list(case.ws.iterdir()) == [] and case.beside() == []
    case.works()


def test_what_a_stopped_server_left_of_this_sessions_clone_goes_with_the_next_one(case):
    left, other = (case.ws.parent / f".clone-{sid}-x1" / "tree" for sid in (SID, "0123abcdef"))
    for folder in (left, other):
        folder.mkdir(parents=True)
        (folder / "half").write_text("half\n", encoding="utf-8")
    case.prepare()
    assert (case.ws / "app.py").exists() and case.beside() == [other.parent.name]


def test_a_clone_that_can_not_be_removed_is_named_and_the_next_one_works(case, monkeypatch, caplog):
    def refuse(path):
        raise PermissionError(13, "no")
    source = broken(case)
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(projects, "remove_tree", refuse)
        with pytest.raises(projects.GitError, match="could not clone"):
            case.prepare(source)
    left, = case.beside()
    assert left.startswith(f".clone-{SID}-") and left in caplog.text and list(case.ws.iterdir()) == []
    case.works()    # it goes with the next clone


def test_a_failed_git_leaves_a_folder_that_was_there_before(tmp_path):
    put(tmp_path / "there")
    with pytest.raises(projects.GitError):
        clone._run_clone(["git", "clone", "--", str(tmp_path / "none"), str(tmp_path / "there")], tmp_path / "there")
    assert files(tmp_path / "there") == MINE


# ---------------------------------------------------------------- through the API

@pytest.mark.parametrize("container", [False, True])
def test_a_members_files_stay_when_their_project_has_a_repository_later(tmp_path, monkeypatch, container):
    """No route gives a member's project a repository later, so this test writes it to the database itself."""
    client, m = household(tmp_path, [
        Completion(tool_calls=[call("write_file", 0, path="notes.txt", content="mine\n")]),
        Completion(content="written"), Completion(content="done")])

    async def running(sid, install):
        return ["0" * 64] if container else []
    monkeypatch.setattr(sandbox, "running_session_containers", running)

    def settled(sid: str, status: str) -> dict:
        until(lambda: m.db.sessions.get_session(sid)["status"] == status, what=f"the session is {status}")
        return m.db.sessions.get_session(sid)
    with client:
        alice, ah = create_member(client, ALICE, "Alice"), H(ALICE)
        assert client.post("/projects", json={"name": "notes"}, headers=ah).status_code == 201
        made = client.post("/sessions", json={"prompt": "write", "project": "notes"}, headers=ah)
        assert made.status_code == 201, made.text
        sid = made.json()["id"]
        s = settled(sid, "done")
        ws = Path(s["workspace"])
        assert ws.parent == workspaces_dir(m.cfg, alice["user_id"])
        assert files(ws) == {"notes.txt": b"mine\n"} and not s["base_commit"]

        source = repository(tmp_path / "source")
        with m.db.accounts.lock:
            m.db.accounts.conn.execute("UPDATE member_projects SET repo = ? WHERE slug = 'notes'", (str(source),))
            m.db.accounts.conn.commit()
        for sent in (1, 2):
            assert client.post(f"/sessions/{sid}/messages", json={"content": "more"}, headers=ah).status_code < 300
            until(lambda sent=sent: len(events(m, sid, "error")) == sent, what="the run said why it failed")
            settled(sid, "failed")
            assert files(ws) == {"notes.txt": b"mine\n"}
            said = events(m, sid, "error")[-1]["message"]
            assert "not empty" in said and "files stay" in said and "new session" in said
            assert "send the message again" not in said and str(ws) not in said
        fresh = client.post("/sessions", json={"prompt": "go", "project": "notes"}, headers=ah).json()["id"]
        assert (Path(settled(fresh, "done")["workspace"]) / "app.py").exists()


def test_a_members_leftover_clone_is_gone_before_their_room_is_measured(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        uid = create_member(client, ALICE, "Alice")["user_id"]
        root = workspaces_dir(m.cfg, uid)
        left = root / f".clone-{SID}-x1"
        left.mkdir(parents=True)
        seen = []
        monkeypatch.setattr(m.runner, "_member_clone_budget", lambda *a, **k: seen.append(left.exists()))
        project = Project(name="p", repo=str(repository(tmp_path / "source")), owner_id=uid)
        s = {"id": SID, "owner_id": uid, "workspace": str(root / SID), "app_metadata": {}}

        async def nothing(*args):
            return None
        monkeypatch.setattr(m.runner, "_github_refresh", nothing)
        client.portal.call(m.runner._first_prepare, s, project, root / SID, False, True)
        assert seen == [False] and (root / SID / "app.py").exists()


@pytest.mark.parametrize("files_appear", [True, False])
def test_a_members_cancel_waits_for_the_clone_and_keeps_what_appeared_meanwhile(tmp_path, monkeypatch, files_appear):
    client, m = household(tmp_path)
    cloning, real = [], clone._run_clone

    def cancelled_meanwhile(cmd, dest, **kwargs):
        sid = dest.parent.name.split("-")[1]
        cloning.append(sid)
        until(lambda: sid in m.runner.user_cancelled, what="the run is cancelled")
        if files_appear:
            put(Path(m.db.sessions.get_session(sid)["workspace"]))
        return real(cmd, dest, **kwargs)
    monkeypatch.setattr(clone, "_run_clone", cancelled_meanwhile)
    with client:
        alice, ah = create_member(client, ALICE, "Alice"), H(ALICE)
        m.db.accounts.insert_member_project({"user_id": alice["user_id"], "slug": "code",
                                             "repo": str(repository(tmp_path / "source"))})
        sid = client.post("/sessions", json={"prompt": "go", "project": "code"}, headers=ah).json()["id"]
        until(lambda: cloning == [sid], what="the clone runs")
        assert client.post(f"/sessions/{sid}/cancel", headers=ah).status_code == 200
        until(lambda: m.db.sessions.get_session(sid)["status"] not in ("queued", "running"), what="the run has ended")
        s = m.db.sessions.get_session(sid)
        ws = Path(s["workspace"])
        assert [p.name for p in ws.parent.iterdir()] == [sid]
        if files_appear:
            assert files(ws) == MINE and not s["base_commit"]
        else:
            assert s["status"] == "cancelled" and s["base_commit"] == sh(ws, "rev-parse", "HEAD")


# ---------------------------------------------------------------- the disk says no

@pytest.mark.parametrize("step", ["mkdtemp", "list the workspace", "list the folder above"])
def test_a_folder_the_disk_refuses_is_not_named_to_the_member(case, monkeypatch, step):
    def refuse(where: Path):
        raise OSError(28, "No space left on device", str(where))
    real = Path.iterdir
    if step == "mkdtemp":
        monkeypatch.setattr(projects.tempfile, "mkdtemp", lambda *args, **kwargs: refuse(case.ws.parent))
    else:
        bad = case.ws if step == "list the workspace" else case.ws.parent
        monkeypatch.setattr(Path, "iterdir", lambda self: refuse(self) if self == bad else real(self))
    with pytest.raises(projects.GitError) as error:
        case.prepare()
    monkeypatch.undo()
    assert "nothing was cloned" in error.value.shown and str(case.ws.parent) not in error.value.shown
    assert list(case.ws.iterdir()) == [] and case.beside() == []


def test_a_running_container_is_named_also_when_the_workspace_can_not_be_listed(tmp_path, monkeypatch):
    client, m = household(tmp_path)

    async def running(sid, install):
        return ["0" * 64]
    monkeypatch.setattr(sandbox, "running_session_containers", running)

    def refuse(self):
        raise PermissionError(13, "Permission denied", str(self))
    with client:
        ws = tmp_path / "ws"
        ws.mkdir()
        m.runner._recovered_runs.add(SID)
        monkeypatch.setattr(Path, "iterdir", refuse)
        s = {"id": SID, "workspace": str(ws), "target": "tower", "project": "", "app_id": "", "owner_id": "owner"}
        monkeypatch.setattr(m.runner, "sandbox", lambda s: type("Box", (), {"mark_left_running": lambda self: None})())
        with pytest.raises(projects.Refusal, match="a container of this session is still running"):
            client.portal.call(m.runner._no_container_running, s)
        monkeypatch.undo()


# ---------------------------------------------------------------- a leftover goes with its session

def leftovers(root: Path) -> list[Path]:
    """What a stopped Server left of this session's clone and of two others', one with a longer id."""
    made = [root / f".clone-{sid}-x1y2z3_a" for sid in (SID, "0123abcdef", f"{SID}-b")]
    for folder in made:
        (folder / "tree").mkdir(parents=True)
        (folder / "tree" / "half").write_text("half\n", encoding="utf-8")
    return made


def test_a_leftover_goes_when_its_session_is_erased(tmp_path):
    client, m = household(tmp_path)
    with client:
        sid = client.post("/sessions", json={"prompt": "go"}, headers=H("me@example.com")).json()["id"]
        until(lambda: m.db.sessions.get_session(sid)["status"] == "done", what="the session is done")
        root = Path(m.db.sessions.get_session(sid)["workspace"]).parent
        mine, other = (root / f".clone-{one}-x1y2z3_a" for one in (sid, "0123abcdef"))
        for folder in (mine, other):
            folder.mkdir()
            (folder / "half").write_text("half\n", encoding="utf-8")
        m._erase_files(m.db.sessions.get_session(sid))
        assert not mine.exists() and other.exists() and not (root / sid).exists()


@pytest.mark.parametrize("op", ["discard", "cleanup_workspace"])
def test_a_leftover_goes_when_a_runner_removes_the_workspace(tmp_path, op):
    from test_phase4 import executor
    source = repository(tmp_path / "source")
    ex = executor(tmp_path, [tmp_path])
    ws = ex.workspace(SID, create=True)
    mine, *others = leftovers(ws.parent)
    getattr(ex, f"op_{op}")({"session": SID, "repo": str(source), "branch": f"agent/{SID}", "base_commit": ""})
    assert not mine.exists() and not ws.exists() and all(folder.exists() for folder in others)


@pytest.mark.parametrize("how", ["erase", "discard", "cleanup_workspace"])
def test_a_leftover_that_stays_is_not_taken_for_erased(tmp_path, monkeypatch, how):
    """Else the session's rows go, and nothing knows of the part of its repository that is still there."""
    from test_phase4 import executor

    def refuse(path):
        if path.name.startswith(".clone-"):
            raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(projects, "remove_tree", refuse)
    monkeypatch.setattr(manager, "remove_tree", refuse)
    if how == "erase":
        client, m = household(tmp_path)
        with client:
            sid = client.post("/sessions", json={"prompt": "go"}, headers=H("me@example.com")).json()["id"]
            until(lambda: m.db.sessions.get_session(sid)["status"] == "done", what="the session is done")
            (Path(m.db.sessions.get_session(sid)["workspace"]).parent / f".clone-{sid}-x1y2z3_a").mkdir()
            with pytest.raises(EraseIncomplete):
                m._erase_files(m.db.sessions.get_session(sid))
        return
    source = repository(tmp_path / "source")
    ex = executor(tmp_path, [tmp_path])
    leftovers(ex.workspace(SID, create=True).parent)
    with pytest.raises(PermissionError):
        getattr(ex, f"op_{how}")({"session": SID, "repo": str(source), "branch": f"agent/{SID}", "base_commit": ""})


def test_a_leftover_that_stays_does_not_stop_the_next_clone(case, monkeypatch):
    left = case.ws.parent / f".clone-{SID}-x1y2z3_a"
    left.mkdir()
    real = projects.remove_tree

    def refuse(path):
        if path == left:
            raise RecursionError("odd")
        real(path)
    monkeypatch.setattr(projects, "remove_tree", refuse)
    case.prepare()
    assert (case.ws / ".git").is_dir() and left.is_dir()
