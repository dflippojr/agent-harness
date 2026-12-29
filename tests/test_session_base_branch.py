"""Which branch a session starts from: the project's own base branch. Only the Server's route for pull requests names
another, for the owner's own session. All repositories are made up."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from harness import github_tasks, local_owner, projects
from harness.api import create_app
from harness.config import Project, RunnerConfig
from harness.llm import Completion
from harness.manager import Manager
from harness.runner import BASE_IS_THE_PROJECTS, _app_base_only
from host_git import needs_host_git
from test_app_scope_toolkits import _has_object, _source_with_session_branch
from test_daemon import Script, call, events
from test_phase3 import finished, project_cfg, sh
from test_phase4 import executor

METADATA = {"github_base_branch": "feat/x", "github_item": {"repo": "o/r", "kind": "pr", "number": 6}, "ticket": [1, None]}


@contextlib.asynccontextmanager
async def server(tmp_path: Path, repo: str, **project):
    cfg = project_cfg(tmp_path, repo, **project)
    secret = tmp_path / "runner.token"
    secret.write_text("made up\n", encoding="utf-8")
    cfg.runners["macbook"] = RunnerConfig(name="macbook", token_file=str(secret))
    steps = [step for i in range(4) for step in (
        Completion(tool_calls=[call("write_file", i, path=f"new{i}.txt", content="x")]), Completion(content="done"))]
    m = Manager(cfg, chat=Script(steps))
    await m.start(maintenance=False)
    app = create_app(m)
    app.state.manager = m
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=f"http://127.0.0.1:{cfg.port}") as client:
            yield m, client
    finally:
        await m.stop()


def token(m: Manager, kind: str) -> dict:
    _, secret = m.db.main.credentials.create_api_key("shop", "sessions", kind=kind)
    return {"Authorization": f"Bearer {secret}"}


async def post(client, path: str, headers: dict, **body) -> dict:
    answer = await client.post(path, json=body, headers=headers)
    assert answer.status_code in (200, 201), answer.text
    return answer.json()


def source(tmp_path: Path) -> tuple[Path, str]:
    """A repository with `main` and two branches at another commit."""
    src, other = _source_with_session_branch(tmp_path)
    sh(src, "branch", "feat/x", other)
    return src, other


def commit_on(src: Path, branch: str) -> str:
    """One more commit on `branch` of the source."""
    sh(src, "checkout", "-q", branch)
    sh(src, "commit", "-q", "--allow-empty", "-m", "later")
    sh(src, "checkout", "-q", "main")
    return sh(src, "rev-parse", branch)


def holds_only_main(s: dict, other: str) -> None:
    ws = Path(s["workspace"])
    assert s["status"] == "done" and s["base_branch"] == "main"
    refs = sh(ws, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes").split()
    assert set(refs) <= {"main", "HEAD"} and not _has_object(ws, other)


@needs_host_git
@pytest.mark.parametrize("scheme", ["", "file://"])
@pytest.mark.parametrize("kind", ["app", "device"])
def test_a_session_of_an_app_starts_from_the_projects_base_branch(tmp_path, kind, scheme):
    src, other = source(tmp_path)

    async def body():
        async with server(tmp_path, f"{scheme}{src}") as (m, client):
            key = token(m, kind)
            made = await post(client, "/api/v1/sessions", key, prompt="go", project="proj", metadata=METADATA)
            assert made["metadata"] == METADATA
            s = await finished(m, made["id"])
            holds_only_main(s, other)

            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            s = await finished(m, s["id"])
            holds_only_main(s, other)

            again = await post(client, f"/api/v1/sessions/{s['id']}/rerun", key)
            holds_only_main(await finished(m, again["id"]), other)
            fork = await m.fork(s["id"], 1, "and now")
            holds_only_main(await finished(m, fork["id"]), other)
            for sid in (s["id"], again["id"], fork["id"]):
                shown = (await client.get(f"/api/v1/sessions/{sid}", headers=key)).json()
                assert shown["metadata"] == METADATA and shown["app_metadata"] == METADATA
    asyncio.run(body())


@needs_host_git
def test_a_file_address_gives_an_app_the_base_branch_alone(tmp_path):
    """Without a word in the metadata; the owner's own session has every branch, as from any address."""
    src, other = source(tmp_path)

    async def body():
        async with server(tmp_path, f"file://{src}") as (m, client):
            key = token(m, "app")
            app = await post(client, "/api/v1/sessions", key, prompt="go", project="proj")
            s = await finished(m, app["id"])
            holds_only_main(s, other)
            newer, base = commit_on(src, "agent/other"), commit_on(src, "main")
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            s = await finished(m, s["id"])
            holds_only_main(s, newer)
            assert sh(Path(s["workspace"]), "rev-parse", "origin/main") == base
            own = await finished(m, m.create("go", project="proj")["id"])
            assert _has_object(Path(own["workspace"]), newer)
    asyncio.run(body())


@pytest.mark.parametrize("repo, alone", [
    ("/srv/repo", True), ("D:/src/repo", True), ("file:///srv/repo", True), ("FILE:///srv/repo", True),
    ("https://github.com/o/r", False), ("git@github.com:o/r", False), ("ssh://git@example.com/file://r", False)])
def test_which_sources_give_an_app_the_base_branch_alone(repo, alone):
    project = Project(name="p", repo=repo)
    assert _app_base_only({"app_id": "ha-test"}, project) == alone and not _app_base_only({"app_id": ""}, project)


@pytest.mark.parametrize("repo", ["/Users/me/Projects/repo", "file:///Users/me/Projects/repo"])
@pytest.mark.parametrize("base", ["", "develop"])
def test_a_runner_is_asked_for_the_projects_base_branch(tmp_path, repo, base):
    async def body():
        async with server(tmp_path, repo, base_branch=base, target="macbook") as (m, client):
            asked = []

            async def runner(_target, op, params, **_named):
                if op == "prepare":
                    asked.append(params)
                    raise projects.Refusal("no runner here")
                return {}
            m.runner.hub.call, m.runner.hub.online = runner, lambda _target: True
            key = token(m, "app")
            s = await post(client, "/api/v1/sessions", key, prompt="go", project="proj", metadata=METADATA)
            await finished(m, s["id"])
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            await finished(m, s["id"])
            again = await post(client, f"/api/v1/sessions/{s['id']}/rerun", key)
            await finished(m, again["id"])
            assert [(p["base_branch"], p["base_only"]) for p in asked] == [(base, True)] * 3
    asyncio.run(body())


def as_stored_before(m: Manager, sid: str, **fields) -> None:
    """The row as an earlier version left it: without the mark of the first clone."""
    m.db.sessions.unset_run(sid, BASE_IS_THE_PROJECTS)
    m.db.sessions.update_session(sid, **fields)


@needs_host_git
@pytest.mark.parametrize("bare", [False, True])
def test_a_stored_session_whose_base_is_not_the_projects_stays_as_it_is(tmp_path, bare):
    """A row of an App's session that has another base branch, and a fork of it: nothing is fetched, and Merge leaves
    that branch alone. A rerun is a new session."""
    src, _ = source(tmp_path)
    repo = src
    if bare:
        sh(tmp_path, "clone", "-q", "--bare", str(src), "bare.git")
        repo = tmp_path / "bare.git"

    async def body():
        async with server(tmp_path, str(repo)) as (m, client):
            key = token(m, "device")
            s = await finished(m, (await post(client, "/api/v1/sessions", key, prompt="go", project="proj",
                                              metadata=METADATA))["id"])
            as_stored_before(m, s["id"], base_branch="feat/x")
            if not bare:
                sh(src, "checkout", "-q", "feat/x")
                sh(src, "commit", "-q", "--allow-empty", "-m", "later")
            newer = sh(repo, "rev-parse", "feat/x")
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            s = await finished(m, s["id"])
            fork = await finished(m, (await m.fork(s["id"], 1, "and now"))["id"])
            for one in (s, fork):
                assert one["status"] == "done" and not _has_object(Path(one["workspace"]), newer)
                (said,) = [e["message"] for e in events(m, one["id"], "error")]
                assert "start a new session" in said
                refused = await client.post(f"/api/v1/sessions/{one['id']}/review/merge", headers=key)
                assert refused.status_code == 409 and f"merge {one['branch']} there yourself" in refused.text
                assert sh(repo, "rev-parse", one["branch"])     # which is where the sentence says
            assert sh(repo, "rev-parse", "feat/x") == newer
            again = await post(client, f"/api/v1/sessions/{s['id']}/rerun", key)
            again = await finished(m, again["id"])
            assert again["run"][BASE_IS_THE_PROJECTS] and not events(m, again["id"], "error")
    asyncio.run(body())


@needs_host_git
@pytest.mark.parametrize("scheme", ["", "file://"])
@pytest.mark.parametrize("named", ["main", None])
@pytest.mark.parametrize("stored", [False, True])
def test_a_session_on_the_projects_own_base_is_refreshed(tmp_path, scheme, named, stored):
    """A new session also when its metadata names that branch, and a stored one when nothing says otherwise."""
    if stored and named:
        named, project = "main", {"base_branch": "main"}
    else:
        project = {}
    src, _ = source(tmp_path)

    async def body():
        async with server(tmp_path, f"{scheme}{src}", **project) as (m, client):
            key = token(m, "app")
            metadata = {"github_base_branch": named} if named else {}
            made = await post(client, "/api/v1/sessions", key, prompt="go", project="proj", metadata=metadata)
            s = await finished(m, made["id"])
            if stored:
                as_stored_before(m, s["id"])
            for _again in range(2):
                newer = commit_on(src, "main")
                await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
                s = await finished(m, s["id"])
                assert sh(Path(s["workspace"]), "rev-parse", "origin/main") == newer
            fork = await finished(m, (await m.fork(s["id"], 1, "and now"))["id"])
            assert not events(m, s["id"], "error") and not events(m, fork["id"], "error")
    asyncio.run(body())


def pushed_work(m: Manager, s: dict, repo: str) -> str:
    """What a clean-up says once the workspace holds the pushed commit and nothing newer."""
    ws = Path(s["workspace"])
    sh(ws, "reset", "-q", "--hard", m.db.sessions.pushed_heads(s["id"])[-1])
    return projects.reason_to_keep(Project(name="proj", repo=repo), ws, s["id"], s["branch"], s["base_commit"])


@needs_host_git
@pytest.mark.parametrize("stored", [False, True])
def test_pushed_work_whose_branch_was_deleted_is_kept(tmp_path, stored):
    """A device's session in a file:// project. The record of the push goes with the branch, at the next message."""
    src, other = source(tmp_path)
    repo = f"file://{src}"

    async def body():
        async with server(tmp_path, repo) as (m, client):
            key = token(m, "device")
            made = await post(client, "/api/v1/sessions", key, prompt="go", project="proj", metadata=METADATA)
            s = await finished(m, made["id"])
            if stored:
                as_stored_before(m, s["id"], base_branch="feat/x")
            await m.review(s["id"], "push")
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            s = await finished(m, s["id"])
            assert pushed_work(m, s, repo) == ""         # it is there, and the record was renewed
            sh(src, "branch", "-D", s["branch"])
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            s = await finished(m, s["id"])
            assert "exist only there" in pushed_work(m, s, repo)
            assert not _has_object(Path(s["workspace"]), other)
            assert len(events(m, s["id"], "error")) == (2 if stored else 0)  # a missing branch is no error
    asyncio.run(body())


@needs_host_git
def test_a_commit_that_somebody_added_to_the_pushed_branch_reaches_the_workspace(tmp_path):
    """So the advice after a refused push can be followed."""
    src, _ = source(tmp_path)

    async def body():
        async with server(tmp_path, f"file://{src}") as (m, client):
            key = token(m, "device")
            made = await post(client, "/api/v1/sessions", key, prompt="go", project="proj")
            s = await finished(m, made["id"])
            await m.review(s["id"], "push")
            sh(src, "branch", f"{s['branch']}-2", "feat/x")      # a neighbour with a longer name
            added = commit_on(src, s["branch"])
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            ws = Path((await finished(m, s["id"]))["workspace"])
            assert sh(ws, "rev-parse", f"origin/{s['branch']}") == added
            refs = sh(ws, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes").split()
            assert set(refs) <= {"main", "HEAD", s["branch"]}
            sh(ws, "merge", "-q", "--no-edit", f"origin/{s['branch']}")
            assert (await m.review(s["id"], "push"))["review"] == "pushed"
    asyncio.run(body())


@needs_host_git
def test_a_runner_drops_the_record_of_a_deleted_branch_too(tmp_path):
    src, _ = source(tmp_path)
    ex = executor(tmp_path, [tmp_path])
    asked = {"session": "0123456789", "repo": f"file://{src}", "base_only": True}
    info = ex.handle("r1", "prepare", {**asked, "base_branch": ""})
    ws, own = ex.workspace("0123456789"), info["branch"]
    sh(ws, "commit", "-q", "--allow-empty", "-m", "work")
    projects.push(Project(name="proj", repo=asked["repo"]), ws, own)
    keep = {**asked, "branch": own, "base_commit": info["base_commit"]}
    sh(src, "branch", "-D", own)
    assert ex.handle("r2", "refresh_origin", {**asked, "base_branch": "main", "shown": True}) == ""
    assert "exist only there" in ex.handle("r3", "cleanup_workspace", keep)["reason"]


@needs_host_git
def test_the_record_goes_also_when_the_repository_cannot_be_read(tmp_path):
    src, _ = source(tmp_path)
    project, ws = Project(name="proj", repo=f"file://{src}"), tmp_path / "ws"
    info = projects.prepare(project, ws, "s1", base_only=True)
    sh(ws, "commit", "-q", "--allow-empty", "-m", "work")
    projects.push(project, ws, info["branch"])
    src.rename(tmp_path / "away")
    assert projects.refresh_origin(project, ws, "main", info["branch"])
    assert "exist only there" in projects.reason_to_keep(project, ws, "s1", info["branch"], info["base_commit"])


@needs_host_git
def test_the_owners_session_from_a_pull_request_works_on_its_branch(tmp_path, monkeypatch):
    src, other = source(tmp_path)
    monkeypatch.setattr(github_tasks, "repository", lambda _url: "o/r")
    monkeypatch.setattr(github_tasks, "item", lambda _cfg, _repo, number: {
        "kind": "pr", "number": number, "title": "T", "author": "a", "labels": [], "body": "b", "comments": [],
        "base_branch": "feat/x"})

    async def body():
        async with server(tmp_path, str(src)) as (m, client):
            owner = {local_owner.HEADER: m.local_owner_token}
            made = await post(client, "/github/sessions", owner, prompt="x", project="proj", number=6)
            first = await finished(m, made["id"])
            assert first["base_commit"] == other
            newer = commit_on(src, "feat/x")
            await post(client, f"/sessions/{first['id']}/messages", owner, content="and now")
            first = await finished(m, first["id"])
            assert sh(Path(first["workspace"]), "rev-parse", "origin/feat/x") == newer
            again = await post(client, f"/sessions/{first['id']}/rerun", owner)
            fork = await post(client, f"/sessions/{first['id']}/checkpoints/1/fork", owner, prompt="and now")
            for sid in (first["id"], again["id"], fork["id"]):
                s = await finished(m, sid)
                assert s["status"] == "done" and s["base_branch"] == "feat/x"
                m.db.sessions.update_session(sid, review="pushed")
                url = (await client.get(f"/sessions/{sid}", headers=owner)).json()["pull_request_url"]
                assert urlsplit(url).path == f"/o/r/compare/feat/x...{s['branch']}"
    asyncio.run(body())


@pytest.mark.parametrize("row, target", [
    ({"app_id": "", "owner_id": "owner"}, "feat/x"), ({"app_id": "ha-test", "owner_id": "owner"}, "main"),
    ({"app_id": "", "owner_id": "u-1"}, "main"), ({"app_id": None, "owner_id": "owner"}, "main"), ({}, "main")])
def test_the_compare_page_has_the_branch_the_session_started_from(row, target):
    s = {**row, "review": "pushed", "branch": "agent/s1", "base_branch": "main", "title": "t",
         "app_metadata": {"github_base_branch": "feat/x"}}
    url = Manager._pull_request_url(s, Project(name="p", repo="https://github.com/o/r"), None)
    assert urlsplit(url).path == f"/o/r/compare/{target}...agent/s1"
