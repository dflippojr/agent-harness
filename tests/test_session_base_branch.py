"""Which branch a session starts from: the project's own base branch. Only the Server's route for pull requests names
another, for the owner's own session. All repositories are made up."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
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
                assert refused.status_code == 409 and f"commit everything on {one['branch']}" in refused.text
                assert sh(repo, "rev-parse", one["branch"])     # in the repository that the sentence names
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


def records(ws: Path) -> dict[str, str]:
    """What the workspace has recorded of its source: the branch to its commit."""
    return dict(line.split() for line in sh(
        ws, "for-each-ref", "--format=%(refname:lstrip=3) %(objectname)", "refs/remotes/origin/").splitlines())


class Work:
    """A session's workspace with one commit of its own, which was pushed to a file:// project, on the Server or on a
    runner. `every`: it holds all branches, as one that an earlier version cloned."""

    def __init__(self, tmp_path: Path, runner: bool = False, every: bool = False):
        self.src, _ = source(tmp_path)
        sh(self.src, "branch", "develop")
        self.project = Project(name="proj", repo=f"file://{self.src}")
        self.runner = executor(tmp_path, [tmp_path]) if runner else None
        self.asked = {"session": "0123456789", "repo": self.project.repo, "base_only": True}
        if self.runner:
            info = self.runner.handle("r1", "prepare", {**self.asked, "base_only": not every, "base_branch": ""})
            self.ws = self.runner.workspace("0123456789")
        else:
            self.ws = tmp_path / "ws"
            info = projects.prepare(self.project, self.ws, "0123456789", base_only=not every)
        self.own, self.start = info["branch"], info["base_commit"]
        sh(self.ws, "commit", "-q", "--allow-empty", "-m", "work")
        self.commit = sh(self.ws, "rev-parse", "HEAD")
        projects.push(self.project, self.ws, self.own)

    def refresh(self, base: str = "main") -> str:
        if self.runner:
            answer = self.runner.handle("r2", "refresh_origin", {**self.asked, "base_branch": base, "shown": True})
            return answer["shown"] if answer else ""
        return projects.refresh_origin(self.project, self.ws, base, self.own)

    def kept_for(self) -> str:
        """Why a clean-up keeps the workspace, '' when it removes it. A runner's clean-up really does."""
        if self.runner:
            return self.runner.handle("r3", "cleanup_workspace", {
                **self.asked, "branch": self.own, "base_commit": self.start}).get("reason", "")
        return projects.reason_to_keep(self.project, self.ws, "0123456789", self.own, self.start)


@needs_host_git
@pytest.mark.parametrize("away", [False, True])
@pytest.mark.parametrize("runner", [False, True])
def test_work_that_only_an_old_record_of_another_branch_names_is_kept(tmp_path, runner, away):
    """It was merged into `develop`, which the workspace recorded, and then both branches were deleted."""
    work = Work(tmp_path, runner, every=True)
    sh(work.src, "branch", "-f", "develop", work.own)
    assert projects.refresh_origin(work.project, work.ws) == ""      # an earlier version's, of every branch
    sh(work.src, "branch", "-D", "develop", work.own)
    assert records(work.ws)["develop"] == work.commit
    if away:
        work.src.rename(tmp_path / "away")
    assert bool(work.refresh()) is away
    assert "exist only there" in work.kept_for()
    assert set(records(work.ws)) == (set() if away else {"main", "HEAD"})


@needs_host_git
def test_a_message_to_a_stored_session_drops_its_old_records(tmp_path):
    """The same through the Server, for a session whose workspace an earlier version made and refreshed."""
    src, _ = source(tmp_path)
    repo = f"file://{src}"

    async def body():
        async with server(tmp_path, repo) as (m, client):
            key = token(m, "device")
            s = await finished(m, (await post(client, "/api/v1/sessions", key, prompt="go", project="proj"))["id"])
            as_stored_before(m, s["id"])
            await m.review(s["id"], "push")
            sh(src, "branch", "develop", s["branch"])
            ws = Path(s["workspace"])
            assert projects.refresh_origin(Project(name="proj", repo=repo), ws) == "" and "develop" in records(ws)
            sh(src, "branch", "-D", "develop", s["branch"])
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="and now")
            s = await finished(m, s["id"])
            assert "exist only there" in pushed_work(m, s, repo)
            assert set(records(ws)) == {"main", "HEAD"} and not events(m, s["id"], "error")
    asyncio.run(body())


@needs_host_git
@pytest.mark.parametrize("gone", ["renamed", "away", "killed"])
@pytest.mark.parametrize("runner", [False, True])
def test_work_that_only_an_old_record_of_the_base_names_is_kept(tmp_path, monkeypatch, runner, gone):
    """The same with the base branch, when it can't be fetched, or when the fetch never came to its end."""
    work = Work(tmp_path, runner)
    sh(work.src, "checkout", "-q", "develop")
    sh(work.src, "branch", "-f", "main", work.own)
    assert work.refresh() == "" and records(work.ws)["main"] == work.commit
    sh(work.src, "branch", "-D", work.own, "main")
    if gone == "away":
        work.src.rename(tmp_path / "away")
    if gone == "killed":
        with monkeypatch.context() as during:
            during.setattr(projects, "_fetch_origin", lambda *_args, **_named: pytest.exit("killed"))
            with pytest.raises(pytest.exit.Exception):
                projects.refresh_origin(work.project, work.ws, "main", work.own)
    else:
        assert work.refresh()
    assert "exist only there" in work.kept_for()
    assert records(work.ws) == {}


@needs_host_git
@pytest.mark.parametrize("gone", ["deleted", "away", "killed"])
@pytest.mark.parametrize("runner", [False, True])
def test_a_refresh_of_every_branch_leaves_no_old_record_either(tmp_path, monkeypatch, runner, gone):
    """As for the owner's own session in a file:// project."""
    work = Work(tmp_path, runner, every=True)
    assert work.refresh("") == "" and records(work.ws)[work.own] == work.commit and "develop" in records(work.ws)
    sh(work.src, "branch", "-D", work.own)
    if gone == "away":
        work.src.rename(tmp_path / "away")
    if gone == "killed":
        with monkeypatch.context() as during:
            during.setattr(projects, "_fetch_origin", lambda *_args, **_named: pytest.exit("killed"))
            with pytest.raises(pytest.exit.Exception):
                projects.refresh_origin(work.project, work.ws)
    else:
        assert bool(work.refresh("")) is (gone == "away")
    assert "exist only there" in work.kept_for()
    assert ("develop" in records(work.ws)) is (gone == "deleted") and work.own not in records(work.ws)


@needs_host_git
@pytest.mark.parametrize("base", ["main", "HEAD"])
@pytest.mark.parametrize("runner", [False, True])
def test_the_sessions_own_branch_is_fetched_when_its_base_is_gone(tmp_path, runner, base):
    """The base was renamed, or there was never a branch: its error is shown, and the clean-up isn't held up for good."""
    work = Work(tmp_path, runner)
    sh(work.src, "branch", "-m", "main", "trunk")
    sh(work.src, "checkout", "-q", work.own)
    sh(work.src, "commit", "-q", "--allow-empty", "-m", "added")
    added = sh(work.src, "rev-parse", work.own)
    assert "there is no such branch" in work.refresh(base)
    assert records(work.ws) == {work.own: added}
    assert work.kept_for() == ""


@needs_host_git
@pytest.mark.parametrize("hangs", [False, True])
def test_the_first_error_of_a_refresh_is_the_one_shown(tmp_path, monkeypatch, hangs):
    """After a time limit the second branch isn't tried: a source that hangs would hold up the run for as long again."""
    work, asked = Work(tmp_path), []

    def fetch(_project, _workspace, branch, **named):
        asked.append((branch, named["may_be_missing"]))
        if hangs:
            raise subprocess.TimeoutExpired("git", 300)
        return "the first error" if branch == "main" else "the second error"
    monkeypatch.setattr(projects, "_fetch_origin", fetch)
    assert ("time limit" if hangs else "the first error") in work.refresh()
    assert asked == [("main", False), (work.own, True)][:1 if hangs else 2]
    assert records(work.ws) == {}


def many_files(src: Path, branch: str) -> None:
    """A commit on `branch` of the source with so many objects that git keeps them as a pack."""
    sh(src, "checkout", "-q", branch)
    for n in range(120):
        (src / f"many{n}").write_text(f"{n}\n", encoding="utf-8")
    sh(src, "add", "-A")
    sh(src, "commit", "-q", "-m", "many")
    sh(src, "checkout", "-q", "main")


@needs_host_git
@pytest.mark.parametrize("runner", [False, True])
@pytest.mark.parametrize("every", [False, True])
def test_a_refresh_does_not_download_again_what_the_workspace_has(tmp_path, every, runner):
    """The commits of the records that it drops are told to the source: of the base for an App's session, and of
    branches that aren't merged for the owner's."""
    work = Work(tmp_path, runner, every=every)
    many_files(work.src, "develop" if every else "main")
    base = "" if every else "main"
    packs = work.ws / ".git" / "objects" / "pack"
    before = len(list(packs.glob("*.pack")))
    assert work.refresh(base) == "" and len(list(packs.glob("*.pack"))) == before + 1
    for _again in range(3):
        newer = commit_on(work.src, "main")
        assert work.refresh(base) == "" and records(work.ws)["main"] == newer
    assert len(list(packs.glob("*.pack"))) == before + 1


@needs_host_git
def test_the_base_and_the_newest_records_are_the_ones_told(tmp_path, monkeypatch):
    """A command line can't hold any number of commits. One that the workspace doesn't have isn't told."""
    work, run, told = Work(tmp_path, every=True), projects._run, []
    made = []
    for n in range(4):
        with monkeypatch.context() as during:
            during.setenv("GIT_COMMITTER_DATE", f"2090-01-0{n + 1}T00:00:00Z")
            made.append(sh(work.ws, "commit-tree", "HEAD^{tree}", "-m", f"record {n}"))
        sh(work.ws, "update-ref", f"refs/remotes/origin/old{n}", made[-1])
    main = records(work.ws)["main"]
    (work.ws / ".git" / "refs" / "remotes" / "origin" / "lost").write_text("1" * 40 + "\n", encoding="utf-8")

    def watched(args, *more, **named):
        if "fetch" in args:
            told.append([arg.partition("=")[2] for arg in args if arg.startswith("--negotiation-tip=")])
        return run(args, *more, **named)
    monkeypatch.setattr(projects, "_run", watched)
    monkeypatch.setattr(projects, "_TOLD_COMMITS", 3)
    assert work.refresh() == ""
    assert told == [[main, made[3], made[2], "refs/*"]] * 2


@needs_host_git
def test_a_session_without_work_of_its_own_is_not_kept_when_its_base_is_gone(tmp_path):
    work = Work(tmp_path)
    sh(work.ws, "reset", "-q", "--hard", work.start)
    commit_on(work.src, "main")
    assert work.refresh() == ""
    sh(work.src, "branch", "-D", work.own)
    sh(work.src, "branch", "-m", "main", "trunk")
    assert "there is no such branch" in work.refresh()
    assert records(work.ws) == {} and work.kept_for() == ""


@needs_host_git
def test_only_the_own_record_comes_back_when_nothing_else_is_asked_for(tmp_path):
    """As for a stored session whose base branch may not be the project's own: both names are its own branch."""
    work = Work(tmp_path, every=True)
    assert projects.refresh_origin(work.project, work.ws) == "" and "develop" in records(work.ws)
    assert work.refresh(work.own) == ""
    assert records(work.ws) == {work.own: work.commit} and work.kept_for() == ""
    sh(work.src, "branch", "-D", work.own)
    assert work.refresh(work.own) == ""
    assert records(work.ws) == {} and "exist only there" in work.kept_for()


@needs_host_git
@pytest.mark.parametrize("base", ["main", "nope"])
def test_a_missing_branch_is_told_from_an_error_in_any_language(tmp_path, monkeypatch, base):
    work, run, said = Work(tmp_path), projects._run, []
    sh(work.src, "branch", "-D", work.own)

    def translated(args, *more, **named):
        result = run(args, *more, **named)
        if "fetch" in args and result.code:         # whatever language git speaks here
            said.append(args)
            result.err = "Schwerwiegend: konnte Remote-Referenz nicht finden\n"
        return result
    monkeypatch.setattr(projects, "_run", translated)
    shown = work.refresh(base)
    assert shown == "" if base == "main" else "there is no such branch" in shown
    assert len(said) == (1 if base == "main" else 2)
    work.src.rename(tmp_path / "away")
    assert work.refresh()


@needs_host_git
@pytest.mark.parametrize("stuck", ["packed-refs.lock", "own.lock"])
@pytest.mark.parametrize("runner", [False, True])
@pytest.mark.parametrize("own_work", [False, True])
def test_a_record_that_cannot_be_removed_does_not_count(tmp_path, own_work, runner, stuck):
    """Git left a lock behind. Work that was pushed to a branch which is gone is kept, and a workspace without work of its
    own still goes."""
    work = Work(tmp_path, runner)
    folder = work.ws / ".git" / "refs" / "remotes" / "origin" / "agent"
    if stuck == "packed-refs.lock":
        sh(work.ws, "pack-refs", "--all")
    sh(work.src, "branch", "-D", work.own)
    if not own_work:
        sh(work.ws, "reset", "-q", "--hard", work.start)
    (work.ws / ".git" / "packed-refs.lock" if stuck == "packed-refs.lock"
     else folder / f"{work.own.partition('/')[2]}.lock").touch()
    assert "locked by another git process" in work.refresh()
    assert ("exist only there" in work.kept_for()) is own_work


@needs_host_git
@pytest.mark.parametrize("stopped", ["by a lock", "by a kill", "by a login that stays"])
@pytest.mark.parametrize("runner", [False, True])
def test_records_that_a_refresh_could_not_remove_do_not_count_later_either(tmp_path, monkeypatch, runner, stopped):
    """The lock is gone before the clean-up: the agent removed it. Only a refresh that removes the records ends that."""
    work = Work(tmp_path, runner)
    sh(work.ws, "pack-refs", "--all")
    sh(work.src, "branch", "develop2", work.own)
    sh(work.src, "branch", "-D", work.own)
    lock = work.ws / ".git" / "packed-refs.lock"
    if stopped == "by a lock":
        lock.touch()
        assert "locked by another git process" in work.refresh()
        lock.unlink()
    else:
        def stop(*_args, **_named):
            raise pytest.exit.Exception("killed") if stopped == "by a kill" else projects.LoginStays("made up")
        with monkeypatch.context() as during:
            during.setattr(projects, "_drop_records" if stopped == "by a kill" else "drop_login", stop)
            with pytest.raises((pytest.exit.Exception, projects.LoginStays)):
                projects.refresh_origin(work.project, work.ws, "main", work.own)
    assert work.own in records(work.ws) and "exist only there" in work.kept_for()
    sh(work.src, "branch", work.own, "develop2")
    assert work.refresh() == "" and work.kept_for() == ""


@needs_host_git
def test_a_login_goes_out_of_the_workspace_also_when_its_records_cannot_be_marked(tmp_path):
    work = Work(tmp_path)
    sh(work.ws, "config", "remote.origin.url", "https://user:madeup@example.com/x")
    (work.ws / ".git" / "harness-old-records").mkdir()       # in the place of the mark
    assert work.refresh()
    assert "madeup" not in (work.ws / ".git" / "config").read_text(encoding="utf-8")


@needs_host_git
@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("asked", ["own and base", "base", "every branch"])
@pytest.mark.parametrize("name", ["main", "OWN", "other", "HEAD"])
@pytest.mark.parametrize("target", ["OWN", "later"])
def test_a_symbolic_record_never_touches_a_local_branch(tmp_path, name, target, asked, deleted):
    """Only an agent makes one. `later` is a branch that isn't there, and that no refresh may make."""
    work = Work(tmp_path)
    if deleted:
        sh(work.src, "branch", "-D", work.own)
    sh(work.ws, "commit", "-q", "--allow-empty", "-m", "newer")
    name, target = name.replace("OWN", work.own), target.replace("OWN", work.own)
    sh(work.ws, "symbolic-ref", f"refs/remotes/origin/{name}", f"refs/heads/{target}")
    before = sh(work.ws, "for-each-ref", "refs/heads")
    args = {"own and base": ("main", work.own), "base": ("main",), "every branch": ()}[asked]
    assert projects.refresh_origin(work.project, work.ws, *args) == ""
    assert sh(work.ws, "for-each-ref", "refs/heads") == before
    assert "refs/heads/" not in sh(work.ws, "for-each-ref", "--format=%(symref)", "refs/remotes")
    assert "exist only there" in work.kept_for()


@needs_host_git
def test_a_push_does_not_write_through_a_symbolic_record(tmp_path):
    work = Work(tmp_path)
    sh(work.ws, "symbolic-ref", f"refs/remotes/origin/{work.own}", "refs/heads/main")
    before = sh(work.ws, "rev-parse", "main")
    projects.push(work.project, work.ws, work.own)
    assert sh(work.ws, "rev-parse", "main") == before != work.commit
    assert records(work.ws)[work.own] == work.commit


@needs_host_git
def test_the_refusal_of_merge_does_not_say_that_all_work_is_saved(tmp_path):
    """The workspace has a commit that no run's end has saved."""
    src, _ = source(tmp_path)

    async def body():
        async with server(tmp_path, str(src)) as (m, client):
            key = token(m, "device")
            made = await post(client, "/api/v1/sessions", key, prompt="go", project="proj", metadata=METADATA)
            s = await finished(m, made["id"])
            as_stored_before(m, s["id"], base_branch="feat/x")
            ws = Path(s["workspace"])
            sh(ws, "commit", "-q", "--allow-empty", "-m", "not saved")
            newer = sh(ws, "rev-parse", "HEAD")
            refused = await client.post(f"/api/v1/sessions/{s['id']}/review/merge", headers=key)
            assert refused.status_code == 409 and sh(src, "rev-parse", s["branch"]) != newer
            assert "Its work is in the project's repository" not in refused.text
            assert f"ask the agent to commit everything on {s['branch']}, and wait until the session shows that the " \
                "branch is saved, without an error about it" in refused.text
            await post(client, f"/api/v1/sessions/{s['id']}/messages", key, content="commit everything")   # as it says
            await finished(m, s["id"])
            assert events(m, s["id"], "branch_saved")[-1]["saved"] == sh(src, "rev-parse", s["branch"])[:12]
            sh(src, "merge-base", "--is-ancestor", newer, s["branch"])
    asyncio.run(body())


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
