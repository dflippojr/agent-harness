"""Which repositories git_clone may read: `local:<name>` is for the owner's own sessions, whatever way a session came to be.
Another session gets one refusal, the same for every name. All repositories are made up."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from harness.config import Project
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness.tools import ToolError, Workspace
from host_git import needs_host_git
from test_api import make_client
from test_app_stores import _session
from test_daemon import Script, call, events, make_cfg, wait_status

APP = {"id": "ha-test", "name": "test app", "kind": "app", "scopes": "sessions", "scope_set": {"sessions"}}
NAMES = ["local:demo", " local:demo", "local:demo.git", "local:missing", "local:../demo", "local:.demo", "local:"]
CALLS = [call("git_clone", i, url=name, dest=f"r{i}", **branch) for i, (name, branch) in enumerate(
    (name, branch) for name in NAMES for branch in ({}, {"branch": "main"}, {"branch": "gone"}))]


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@example.com",
                           "-c", "gc.auto=0", *args], check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=60).stdout.strip()


def repository(path: Path) -> Path:
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    (path / "f").write_text("one\n", encoding="utf-8")
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", "one")
    return path


def manager(tmp_path: Path, steps: list[Completion]) -> Manager:
    cfg = make_cfg(tmp_path)
    for action in ("ask", "allow"):
        cfg.projects[action] = Project(name=action, rules=[{"tool": "git_clone", "action": action}])
    cfg.projects["repo"] = Project(name="repo", rules=cfg.projects["allow"].rules, repo=str(cfg.repos_dir / "demo"))
    if not (cfg.repos_dir / "demo").exists():
        repository(cfg.repos_dir / "demo")
    return Manager(cfg, chat=Script(steps))


def refused_alike(m: Manager, sid: str, count: int) -> None:
    results = events(m, sid, "tool_result")[-count:]
    assert len(results) == count and not any(r["ok"] for r in results)
    (said,) = {r["output"] for r in results}
    assert "https://" in said and "demo" not in said and "missing" not in said and "available" not in said
    s = m.db.sessions.get_session(sid)
    assert [p.name for p in Path(s["workspace"]).iterdir() if p.is_dir() and p.name != ".git"] == []


@pytest.mark.parametrize("way", [
    "created", "message", "rerun", pytest.param("fork", marks=needs_host_git),
    pytest.param("fork of a fork", marks=needs_host_git)])
def test_a_session_of_an_app_never_clones_a_local_repository(tmp_path, way):
    async def body():
        steps = [Completion(tool_calls=CALLS), Completion(content="done")]
        first = {"message": [Completion(content="hello")], "created": [], "rerun": []}.get(
            way, [Completion(tool_calls=[call("write_file", path="new", content="x")])])      # a turn to fork from
        m = manager(tmp_path, first + steps)
        await m.start(maintenance=False)
        s = await wait_status(m, m.create("go", project="repo" if "fork" in way else "allow", app=APP)["id"],
                              "done", "failed")
        if way == "message":
            await m.send(s["id"], "and now")
        elif way == "rerun":
            with pytest.raises(HarnessError, match="is gone"):     # the App's key is not recorded
                m.rerun(s["id"])
            m.db.main.credentials.conn.execute(
                "INSERT INTO api_keys (id, name, prefix, hash, created_at, scopes, kind) "
                "VALUES (?, 'a', '', 'h', 0, 'sessions', 'app')", (APP["id"],))
            s = m.rerun(s["id"])
        elif way != "created":
            s = await m.fork(s["id"], 1, "and now")
            if way == "fork of a fork":
                await wait_status(m, s["id"], "done", "failed")
                s = await m.fork(s["id"], 1, "and now")
        s = await wait_status(m, s["id"], "done", "failed")
        assert s["app_id"] == APP["id"] and s["status"] == "done"
        refused_alike(m, s["id"], len(CALLS))
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("restart", [False, True])
def test_an_approval_does_not_open_a_local_repository_to_an_app(tmp_path, restart):
    async def body():
        steps = [Completion(tool_calls=CALLS[:1]), Completion(content="done")]
        m = manager(tmp_path, steps)
        await m.start(maintenance=False)
        sid = m.create("go", project="ask", app=APP)["id"]
        await wait_status(m, sid, "waiting_approval")
        if restart:
            await m.stop()
            m = manager(tmp_path, steps)
            await m.start(maintenance=False)
        m.decide(sid, None, approve=True)
        await wait_status(m, sid, "done", "failed")
        refused_alike(m, sid, 1)
        await m.stop()
    asyncio.run(body())


def test_what_starts_an_owners_session_takes_no_token_of_an_app(tmp_path):
    """Comparisons and scheduled jobs make sessions of the owner's own."""
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        _, secret = m.db.main.credentials.create_api_key("shop", "sessions,sessions:all,approvals", kind="app")
        for path, body in (("/sessions", {"prompt": "go"}), ("/jobs", {"name": "j", "prompt": "go", "cron": "0 0 * * *"}),
                           ("/compare", {"prompt": "go", "project": "p", "choices": [{"backend": "local"}] * 2})):
            answer = client.post(path, json=body, headers={"Authorization": f"Bearer {secret}"})
            assert answer.status_code in (401, 403), (path, answer.text)
        assert m.db.sessions.list_sessions() == []


def test_the_runner_gives_every_local_name_one_answer(tmp_path):
    from test_phase4 import executor, harness_runner
    repository(tmp_path / "Projects" / "demo")
    ex, said = executor(tmp_path, [tmp_path / "Projects"]), set()
    for name in NAMES:
        with pytest.raises(harness_runner.OpError) as error:
            ex.op_git_clone("r1", {"session": "0123456789", "url": name})
        said.add(str(error.value))
    assert len(said) == 1 and "demo" not in said.pop()


def test_the_question_is_asked_at_the_call(tmp_path):
    """Not when the tools are made: a call can wait long for its approval."""
    repository(tmp_path / "repos" / "demo")
    answers = [False, True]
    ws = Workspace(tmp_path / "ws", None, tmp_path / "repos", 8000, local_sources=lambda: answers.pop(0))
    with pytest.raises(ToolError, match="only for the owner's"):
        ws._clone_source("local:demo")
    assert ws._clone_source("local:demo")[1] == tmp_path / "repos" / "demo"
    with pytest.raises(ToolError, match="only for"):     # nobody said whose session it is
        Workspace(tmp_path / "ws", None, tmp_path / "repos", 8000)._clone_source("local:demo")


def test_only_the_owners_own_session_reads_local_repositories(tmp_path):
    m = manager(tmp_path, [])
    try:
        for sid, app, owner in (("own", "", "owner"), ("app", "ha-test", "owner"), ("member", "", "u-1")):
            m.db.for_app(app).sessions.insert_session({**_session(sid, app), "owner_id": owner})
        allowed = m.runner.reads_local_sources
        assert [allowed(sid) for sid in ("own", "app", "member", "unknown", "")] == [True, False, False, False, False]
        rows = {sid: m.db.sessions.get_session(sid) for sid in ("own", "app")}
        for row, offered in ((rows["own"], True), (rows["app"], False), ({**rows["own"], "id": "unknown"}, False)):
            (clone,) = [t for t in m.runner.workspace(row).schemas() if t["function"]["name"] == "git_clone"]
            assert ("local:" in str(clone)) == offered
    finally:
        m.db.close()


@pytest.mark.parametrize("row", [{"app_id": None}, {"owner_id": None}, {"owner_id": ""}])
def test_a_session_whose_owner_can_not_be_told_reads_none(tmp_path, monkeypatch, row):
    m = manager(tmp_path, [])
    try:
        monkeypatch.setattr(type(m.db.for_app("").sessions), "get_session", lambda *_: {**_session("s"), **row}, raising=False)
        assert not m.runner.reads_local_sources("s")
    finally:
        m.db.close()


@needs_host_git
def test_the_owners_session_clones_a_local_repository_with_all_branches(tmp_path):
    async def body():
        m = manager(tmp_path, [Completion(tool_calls=[call("git_clone", 0, url="local:demo"),
                                                      call("git_clone", 1, url="local:missing")]), Completion(content="done")])
        sh(m.cfg.repos_dir / "demo", "branch", "side")
        sh(m.cfg.repos_dir / "demo", "tag", "v1")
        await m.start(maintenance=False)
        s = await wait_status(m, m.create("go")["id"], "done", "failed")
        cloned, missing = events(m, s["id"], "tool_result")
        assert cloned["ok"] and not missing["ok"] and "available: demo" in missing["output"]
        copy = Path(s["workspace"]) / "demo"
        assert (copy / "f").read_text(encoding="utf-8") == "one\n" and sh(copy, "tag") == "v1"
        assert "origin/side" in sh(copy, "branch", "-r")
        await m.stop()
    asyncio.run(body())


@needs_host_git
@pytest.mark.parametrize("packed", [False, True])
def test_a_copy_has_no_objects_that_no_branch_or_tag_reaches(tmp_path, packed):
    source = repository(tmp_path / "repos" / "demo")
    sh(source, "checkout", "-q", "-b", "gone")
    sh(source, "commit", "-q", "--allow-empty", "-m", "deleted later")
    lost = sh(source, "rev-parse", "HEAD")
    sh(source, "checkout", "-q", "main")
    if packed:
        sh(source, "repack", "-a", "-d", "-q")
    sh(source, "branch", "-q", "-D", "gone")
    (tmp_path / "ws").mkdir()
    ws = Workspace(tmp_path / "ws", None, tmp_path / "repos", 8000, local_sources=lambda: True)
    assert asyncio.run(ws.git_clone("local:demo")) == "cloned local:demo into demo"
    everything = sh(tmp_path / "ws" / "demo", "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
    assert sh(source, "cat-file", "-t", lost) == "commit" and lost not in everything
    assert sh(source, "rev-parse", "main") in everything
