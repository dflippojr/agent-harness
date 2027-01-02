"""Merge and Push of a session on a Mac publish the session's own branch or nothing (#1362).

The agent can leave the workspace on another branch, or switch while a review runs. The runner is the real one, in
process, with made-up repositories; `test_remote_secret_scan.session` starts it.
"""
from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from harness import projects
from harness.changes import MAX_DIFF_CHARS, MAX_SCAN_COMMITS, SCAN_COVERS, repo_diffs
from harness.manager import HarnessError, Manager
from host_git import needs_host_git
from test_phase3 import edit_steps, finished, make_repo, project_cfg, sh
from test_phase4 import harness_runner
from test_remote_secret_scan import session
from waits import scaled

both_actions = pytest.mark.parametrize("action", ["merge", "push"])


def words(action: str, branch: str) -> str:
    """What a session on the Server's own computer is told."""
    return f"{action} refused: the workspace is not on {branch}; ask the agent to switch back to it"


def refs(repo) -> str:
    return sh(repo, "for-each-ref", "--format=%(refname) %(objectname)")


def commit(ws, name: str) -> None:
    (ws / name).write_text(f"{name}\n")
    sh(ws, "add", name)
    sh(ws, "commit", "-qm", name)


def go_to(ws, place: str, base: str) -> None:
    if place == "main":
        sh(ws, "checkout", "-q", "-B", "main", base)
    elif place == "trial":
        sh(ws, "checkout", "-q", "-b", "trial", base)
        commit(ws, "trial.py")
    elif place == "trial at the same commit":
        sh(ws, "checkout", "-q", "-b", "trial")
    else:
        assert place == "detached"
        sh(ws, "checkout", "-q", "--detach", base)


@asynccontextmanager
async def worked(tmp_path, action):
    """A session on the Mac whose own work, own.py, is on its branch and saved."""
    async with session(tmp_path, url=action == "push") as (m, s, ws, src, ex, runner):
        commit(ws, "own.py")
        await m.runner.save_branch(s["id"])
        if action == "merge":
            assert sh(src, "rev-parse", s["branch"]) == sh(ws, "rev-parse", "HEAD")
        yield m, s, ws, src, ex, runner


async def refused(m, s, src, action) -> HarnessError:
    """The refusal of a review that changed nothing in the project's repository."""
    before, files = refs(src), sh(src, "ls-tree", "-r", "--name-only", "main")
    with pytest.raises(HarnessError) as error:
        await m.review(s["id"], action)
    assert refs(src) == before and sh(src, "ls-tree", "-r", "--name-only", "main") == files
    assert m.db.sessions.get_session(s["id"])["review"] == ""
    return error.value


async def publishes_its_own_work(m, s, src, action) -> None:
    done = await m.review(s["id"], action)
    assert done["review"] == ("merged" if action == "merge" else "pushed")
    files = sh(src, "ls-tree", "-r", "--name-only", "main" if action == "merge" else s["branch"]).split()
    assert "own.py" in files and "trial.py" not in files
    if action == "merge":
        assert not sh(src, "for-each-ref", f"refs/heads/{s['branch']}")


@both_actions
@pytest.mark.parametrize("place", ["main", "trial", "trial at the same commit", "detached"])
@needs_host_git
def test_a_review_from_another_branch_is_refused(tmp_path, action, place):
    async def body():
        async with worked(tmp_path, action) as (m, s, ws, src, ex, runner):
            go_to(ws, place, s["base_commit"])
            (ws / "draft.txt").write_text("not committed\n")
            there = sh(ws, "rev-parse", "HEAD")
            error = await refused(m, s, src, action)
            assert (error.status, str(error)) == (409, words(action, s["branch"]))
            assert action not in runner.seen_ops
            # Nothing was committed on the branch that the workspace is on.
            assert sh(ws, "rev-parse", "HEAD") == there and sh(ws, "status", "--porcelain") == "?? draft.txt"
            sh(ws, "checkout", "-q", s["branch"])
            await publishes_its_own_work(m, s, src, action)
    asyncio.run(body())


@both_actions
@pytest.mark.parametrize("broken", ["another branch", "no repository"])
@needs_host_git
def test_a_mac_and_the_servers_own_computer_say_the_same(tmp_path, action, broken):
    async def said(m, s, ws) -> tuple:
        if broken == "no repository":
            (ws / ".git").rename(ws.parent / f"{ws.name}-git")
        else:
            go_to(ws, "trial", s["base_commit"])
        with pytest.raises(HarnessError) as error:
            await m.review(s["id"], action)
        last = m.db.sessions.events(s["id"])[-1]
        return (error.value.status, error.value.code, str(error.value).replace(s["branch"], "BRANCH"), last["type"],
                json.dumps(last["data"]).replace(s["branch"], "BRANCH"))

    async def body():
        here, mac = tmp_path / "here", tmp_path / "mac"
        here.mkdir()
        mac.mkdir()
        src = make_repo(here / "src", bare=action == "push")
        m = Manager(project_cfg(here, src.as_uri() if action == "push" else str(src)), chat=edit_steps())
        await m.start(maintenance=False)
        try:
            s = await finished(m, m.create("bump", project="proj")["id"])
            own = await said(m, s, Path(s["workspace"]))
        finally:
            await m.stop()
        async with worked(mac, action) as (m, s, ws, _src, _ex, _runner):
            assert await said(m, s, ws) == own
        assert own[3] == "error" and "refused" in own[2]
    asyncio.run(body())


@both_actions
@pytest.mark.parametrize("place", ["trial", "trial at the same commit"])
@pytest.mark.parametrize("moment", ["while the scan reads", "after the scan", "as the runner publishes"])
@needs_host_git
def test_a_switch_during_the_review_is_refused(tmp_path, monkeypatch, action, moment, place):
    async def body():
        async with worked(tmp_path, action) as (m, s, ws, src, ex, runner):
            real_scan, real_snapshot, snapshots = ex.op_scan_input, projects.snapshot, []

            def switch() -> None:
                go_to(ws, place, s["base_commit"])

            def scan(params):
                data = real_scan(params)
                if moment == "after the scan":
                    switch()
                return data

            def snapshot(*args):
                snapshots.append(args)
                done = real_snapshot(*args)
                if len(snapshots) == {"while the scan reads": 1, "as the runner publishes": 2}.get(moment):
                    switch()
                return done

            monkeypatch.setattr(ex, "op_scan_input", scan)
            monkeypatch.setattr(projects, "snapshot", snapshot)
            error = await refused(m, s, src, action)
            assert (error.status, str(error)) == (409, words(action, s["branch"]))
            assert sh(ws, "symbolic-ref", "--short", "HEAD") == "trial"     # the moment came
    asyncio.run(body())


@both_actions
@needs_host_git
def test_a_scan_of_another_branch_is_not_published_from_the_right_one(tmp_path, monkeypatch, action):
    """The workspace is on the trial only while the scan reads it."""
    async def body():
        async with worked(tmp_path, action) as (m, s, ws, src, ex, runner):
            real_snapshot, snapshots = projects.snapshot, []

            def snapshot(*args):
                snapshots.append(args)
                done = real_snapshot(*args)
                if len(snapshots) == 1:
                    go_to(ws, "trial", s["base_commit"])
                return done

            def scan(params, op=ex.op_scan_input):
                data = op(params)
                sh(ws, "checkout", "-q", s["branch"])
                return data

            monkeypatch.setattr(projects, "snapshot", snapshot)
            monkeypatch.setattr(ex, "op_scan_input", scan)
            error = await refused(m, s, src, action)
            assert (error.status, error.code) == (409, "secret_scan_head_changed")
    asyncio.run(body())


@needs_host_git
def test_a_merge_that_waited_for_the_repository_looks_again(tmp_path, monkeypatch):
    """Another call holds the project's repository; the agent switches while the merge waits for it."""
    async def body():
        async with worked(tmp_path, "merge") as (m, s, ws, src, ex, runner):
            checked, real = threading.Event(), ex._review_head

            def review_head(*args):
                real(*args)
                checked.set()

            monkeypatch.setattr(ex, "_review_head", review_head)
            held, let_go = threading.Event(), threading.Event()

            def hold() -> None:
                with projects.hold_repository(src):
                    held.set()
                    let_go.wait(scaled(60))

            holder = threading.Thread(target=hold)
            holder.start()
            try:
                assert await asyncio.to_thread(held.wait, scaled(30))
                asked = asyncio.create_task(refused(m, s, src, "merge"))
                assert await asyncio.to_thread(checked.wait, scaled(30))
                go_to(ws, "trial", s["base_commit"])
            finally:
                let_go.set()
                await asyncio.to_thread(holder.join)
            error = await asked
            assert (error.status, str(error)) == (409, words("merge", s["branch"]))
    asyncio.run(body())


@both_actions
@needs_host_git
def test_what_is_published_after_the_last_look_is_the_scanned_commit(tmp_path, monkeypatch, action):
    """No look can be the very last thing. A switch and a commit after it change nothing: the commit goes by its id."""
    async def body():
        async with worked(tmp_path, action) as (m, s, ws, src, ex, runner):
            scanned, step = sh(ws, "rev-parse", "HEAD"), "push" if action == "push" else "_publish_local"
            real, late = getattr(projects, step), []

            def late_switch(*args, **kwargs):
                if not late:
                    late.append(go_to(ws, "trial", s["base_commit"]))
                return real(*args, **kwargs)

            monkeypatch.setattr(projects, step, late_switch)
            await publishes_its_own_work(m, s, src, action)
            assert late
            [review] = [e["data"] for e in m.db.sessions.events(s["id"]) if e["type"] == "review"]
            assert review["head"] == scanned[:12]
            if action == "push":
                assert sh(src, "rev-parse", s["branch"]) == scanned
    asyncio.run(body())


class RunnerBefore(harness_runner.Executor):
    """A runner installed before it looked at the branch: these methods are copied unchanged from 23fe0631."""

    def op_merge(self, p: dict):
        project, ws, sid = self.project(p), self.workspace(p["session"]), p["session"]
        self._review_head(ws, sid, p)
        try:
            result = projects.merge(project, ws, sid, p["branch"], p["base_branch"], p["title"],
                                    source_ref=p["expect_head"], last_saved=p.get("saved") or "",
                                    start=p.get("base_commit") or "")      # an older Server doesn't send it
        except projects.GitError as e:
            if not e.saved or "saved" not in p:     # a Server that keeps no record of it takes the error as such
                raise
            result = {"merged": False, "message": "", "error": str(e), "shown": e.shown, "saved": e.saved[:12]}
        result["head"] = p["expect_head"]
        return result

    def op_push(self, p: dict):
        project, ws, sid = self.project(p), self.workspace(p["session"]), p["session"]
        self._review_head(ws, sid, p)
        return {"message": projects.push(project, ws, p["branch"], source_ref=p["expect_head"]),
                "head": p["expect_head"]}

    @staticmethod
    def _review_head(ws, sid: str, p: dict) -> None:
        projects.snapshot(ws, f"Work in progress from session {sid}")
        if not p.get("expect_head") or projects.head(ws) != p["expect_head"]:
            raise harness_runner.OpError("the branch changed; review again", "head_changed")

    def op_scan_input(self, p: dict):
        """No scanner on the runner: send a complete bounded snapshot to the tower."""
        ws, sid = self.workspace(p["session"]), p["session"]
        if p.get("snapshot", True):
            projects.snapshot(ws, f"Work in progress from session {sid}")
        head = projects.head(ws)
        diffs = [{k: v for k, v in d.items() if k != "repo"}
                 for d in repo_diffs(ws, p.get("base_commit") or None, strict=True, net=bool(p.get("net")))]
        data = {"head": head, "diffs": diffs, "covers": list(SCAN_COVERS)}
        if (sum(len(d["commits"]) for d in diffs) > MAX_SCAN_COMMITS
                or len(json.dumps(data).encode("utf-8")) > MAX_DIFF_CHARS):
            return {"unavailable": True, "message": "the scan input exceeds the runner limit"}
        if projects.head(ws) != data["head"] or any(d["head"] != data["head"] for d in diffs if d["path"] == "."):
            raise harness_runner.OpError("the branch changed; review again", "head_changed")
        return data


@both_actions
@pytest.mark.parametrize("place", ["main", "trial", "detached", "its own branch"])
@needs_host_git
def test_an_older_runner_has_to_be_updated_first(tmp_path, action, place):
    async def body():
        async with worked(tmp_path, action) as (m, s, ws, src, ex, runner):
            runner.executor = RunnerBefore(tmp_path / "mac-workspaces", [tmp_path], None, tmp_path, min_free_gb=0)
            if place != "its own branch":
                go_to(ws, place, s["base_commit"])
            error = await refused(m, s, src, action)
            assert (error.status, error.code) == (503, "secret_scan_unavailable")
            assert str(error) == (f"{action} is blocked: this runner's build does not check that the workspace is on the "
                                  "session's branch; update the runner with harness update and review again")
            assert action not in runner.seen_ops
            assert (await m.changes(s["id"]))["secret_scan"]["status"] == "ok"      # Changes needs no update
            runner.executor = ex
            if place != "its own branch":
                sh(ws, "checkout", "-q", s["branch"])
            await publishes_its_own_work(m, s, src, action)
    asyncio.run(body())


@both_actions
@pytest.mark.parametrize("place", ["main", "trial", "trial at the same commit", "detached", "its own branch"])
@needs_host_git
def test_an_older_server_is_refused_by_the_runner(tmp_path, monkeypatch, action, place):
    """It names no branch for the scan and knows no answer to that; what it sends to publish is the same."""
    async def body():
        async with worked(tmp_path, action) as (m, s, ws, src, ex, runner):
            real = m.hub.call

            async def call(name, op, params, **kwargs):
                if op != "scan_input":
                    return await real(name, op, params, **kwargs)
                asked = {k: v for k, v in params.items() if k not in ("branch", "action")}
                data = await real(name, op, asked, **kwargs)
                assert "branch" not in data and "refused" not in data
                return {**data, "branch": s["branch"]}      # what the newer Server here looks at

            monkeypatch.setattr(m.hub, "call", call)
            if place == "its own branch":
                return await publishes_its_own_work(m, s, src, action)
            go_to(ws, place, s["base_commit"])
            error = await refused(m, s, src, action)
            assert (error.status, str(error)) == (409, words(action, s["branch"]))
            assert action in runner.seen_ops
    asyncio.run(body())


@pytest.mark.parametrize("answer", [{"branch": "main"}, {"branch": None}, {"branch": ["x"]}, {"refused": 1}, {"refused": ""}],
                         ids=json.dumps)
@needs_host_git
def test_an_answer_that_names_another_branch_publishes_nothing(tmp_path, monkeypatch, answer):
    async def body():
        async with worked(tmp_path, "merge") as (m, s, ws, src, ex, runner):
            real = ex.op_scan_input
            monkeypatch.setattr(ex, "op_scan_input",
                lambda params: {**{k: v for k, v in real(params).items() if k != "branch"}, **answer})
            error = await refused(m, s, src, "merge")
            assert (error.status, error.code) == (503, "secret_scan_unavailable")
            assert "merge" not in runner.seen_ops
    asyncio.run(body())
