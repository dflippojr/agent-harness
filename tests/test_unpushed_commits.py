"""A workspace is removed only when git has said that it holds no unpushed commit, and an answer that git could not give
is named as such: by the scheduled clean-up on the Server and on a runner, at the end of a run, before a merge and for a
commit that may be on the remote, and before a rewind. Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import pytest

from harness import catalog, checkpoints, projects
from harness import maintenance as maintenance_mod
from harness.changes import published
from harness.config import Project
from harness.manager import Manager
from harness.projects import GitError
from macrunner import harness_runner

from host_git import needs_host_git
from test_app_stores import _session
from test_daemon import Script, make_cfg

SID = "0123456789"
BRANCH = f"agent/{SID}"
TRACKING = f"refs/remotes/origin/{BRANCH}"
REPO = "https://example.invalid/r.git"
OLD = time.time() - 30 * 86400
NOWHERE = "1" * 40          # the id of no commit

pytestmark = needs_host_git


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def commit(repo: Path, text: str) -> str:
    (repo / "a.txt").write_text(text)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", text)
    return sh(repo, "rev-parse", "HEAD")


def make_workspace(path: Path) -> tuple[str, str, str]:
    """A session's workspace with two commits after its base; returns the three ids."""
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", BRANCH)
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("gc.auto", "0"), ("maintenance.auto", "false")):
        sh(path, "config", key, value)
    return commit(path, "base"), commit(path, "first"), commit(path, "second")


def object_file(repo: Path, sha: str) -> Path:
    return repo / ".git" / "objects" / sha[:2] / sha[2:]


# What keeps git from listing the commits after the base (or after what was pushed). Each gets the workspace and the ids.
def broken_head(ws: Path, ids) -> None:
    (ws / ".git" / "refs" / "heads" / BRANCH).write_text(f"{NOWHERE}\n")


def missing_base(ws: Path, ids) -> None:
    object_file(ws, ids[0]).unlink()


def damaged_commit(ws: Path, ids) -> None:
    damaged = object_file(ws, ids[1])
    damaged.chmod(0o644)
    damaged.write_bytes(b"not an object")


DAMAGE = pytest.mark.parametrize("damage", [broken_head, missing_base, damaged_commit])
REVIEW = pytest.mark.parametrize("review", ["", "pushed"])


def slow_log(monkeypatch) -> None:
    """`git log` runs into its time limit; every other command is the real one."""
    real = projects._run

    def run(args, *rest, **options):
        if "log" in args:
            raise subprocess.TimeoutExpired(["git", *args], 600)
        return real(args, *rest, **options)
    monkeypatch.setattr(projects, "_run", run)


class Server:
    """The scheduled clean-up of a Server with one finished session, long past its retention."""

    def __init__(self, tmp_path: Path, monkeypatch):
        async def no_docker(args, timeout=60, input_=None):
            return 0, "", ""
        monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)
        monkeypatch.setattr(catalog, "get_project", lambda *_a: Project(name="scratch", repo=REPO))
        self.manager = Manager(make_cfg(tmp_path), chat=Script([]))
        self.ws = self.manager.cfg.workspaces_dir / SID

    def clean_up(self, base: str, review: str) -> str:
        """Why the workspace was kept, '' when it was removed."""
        m, seen = self.manager, {}
        m.db.sessions.insert_session(_session(SID, workspace=str(self.ws), branch=BRANCH, base_commit=base,
                                              review=review, created_at=OLD, updated_at=OLD))
        sweep = m.maintenance._workspaces

        def workspaces(now, report):
            seen.update(report=report)
            sweep(now, report)
        m.maintenance._workspaces = workspaces
        try:
            asyncio.run(m.maintenance.cleanup())
            removed = bool(m.db.sessions.get_session(SID)["workspace_removed"])
        finally:
            m.db.close()
        kept = {entry["session"]: entry["reason"] for entry in seen["report"]["kept"]}
        assert removed == (seen["report"]["workspaces_removed"] == [SID]) == (SID not in kept)
        return kept.get(SID, "")


class Runner:
    """A runner that is asked to remove a session's workspace."""

    def __init__(self, tmp_path: Path, _monkeypatch):
        (tmp_path / "workspaces").mkdir()
        self.executor = harness_runner.Executor(workspaces=tmp_path / "workspaces", repo_roots=[], profile=None,
                                                home=tmp_path / "home", min_free_gb=0)
        self.ws = self.executor.workspace(SID)

    def clean_up(self, base: str, review: str) -> str:
        try:
            done = self.executor.handle("r", "cleanup_workspace", {
                "session": SID, "repo": REPO, "branch": BRANCH, "base_commit": base, "review": review})
        except harness_runner.OpError as e:         # the Server reports the text as the reason
            assert e.kind == "git"
            return str(e)
        return "" if done["removed"] else done["reason"]


@pytest.fixture(params=[Server, Runner], ids=["server", "runner"])
def host(request, tmp_path, monkeypatch):
    return request.param(tmp_path, monkeypatch)


@DAMAGE
@REVIEW
def test_a_workspace_stays_when_git_cannot_list_its_commits(host, damage, review):
    ids = make_workspace(host.ws)
    if review:
        sh(host.ws, "update-ref", TRACKING, ids[0])
    damage(host.ws, ids)
    reason = host.clean_up(ids[0], review)
    assert (host.ws / "a.txt").read_text() == "second"
    assert "git could not list the commits" in reason


@REVIEW
def test_a_workspace_stays_when_git_takes_too_long(host, review, monkeypatch):
    ids = make_workspace(host.ws)
    if review:
        sh(host.ws, "update-ref", TRACKING, ids[0])
    slow_log(monkeypatch)
    reason = host.clean_up(ids[0], review)
    assert (host.ws / "a.txt").read_text() == "second"
    assert "git could not list the commits" in reason and "time limit" in reason


@pytest.mark.parametrize("review, reason", [("", "branch was never pushed"),
                                            ("pushed", "branch has commits that weren't pushed")])
def test_a_workspace_with_unpushed_commits_stays(host, review, reason):
    ids = make_workspace(host.ws)
    sh(host.ws, "update-ref", TRACKING, ids[1])
    assert host.clean_up(ids[0], review) == reason
    assert (host.ws / "a.txt").exists()


def test_a_pushed_workspace_is_removed(host):
    ids = make_workspace(host.ws)
    sh(host.ws, "update-ref", TRACKING, ids[2])
    assert host.clean_up(ids[0], "pushed") == ""
    assert not host.ws.exists()


def test_a_tag_named_like_the_remote_branch_does_not_stand_for_it(host):
    ids = make_workspace(host.ws)
    sh(host.ws, "update-ref", TRACKING, ids[1])
    sh(host.ws, "tag", f"origin/{BRANCH}", ids[2])
    assert host.clean_up(ids[0], "pushed") == "branch has commits that weren't pushed"
    assert (host.ws / "a.txt").exists()


def test_a_workspace_without_commits_of_its_own_is_removed(host):
    ids = make_workspace(host.ws)
    assert host.clean_up(ids[2], "") == ""
    assert not host.ws.exists()


def test_a_slow_save_of_the_branch_keeps_the_workspace_with_the_reason(tmp_path, monkeypatch):
    server = Server(tmp_path, monkeypatch)
    ids = make_workspace(server.ws)
    monkeypatch.setattr(catalog, "get_project", lambda *_a: Project(name="scratch", repo=str(tmp_path / "src")))

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired(["git", "push"], 600)
    monkeypatch.setattr(projects, "publish_local", slow)
    assert "could not save the branch" in server.clean_up(ids[0], "")
    assert server.ws.exists()


# The end of a run ---------------------------------------------------------------------------------------------
def make_source(path: Path) -> Path:
    path.mkdir()
    sh(path, "init", "-q", "-b", "main")
    sh(path, "config", "user.name", "t")
    sh(path, "config", "user.email", "t@t")
    commit(path, "base")
    return path


def test_the_branch_is_saved_when_git_cannot_list_its_commits(tmp_path, caplog):
    source = make_source(tmp_path / "src")
    m = Manager(make_cfg(tmp_path), chat=Script([]))
    m.cfg.projects["scratch"] = Project(name="scratch", repo=str(source))
    ws = m.cfg.workspaces_dir / SID
    ids = make_workspace(ws)
    m.db.sessions.insert_session(_session(SID, workspace=str(ws), branch=BRANCH, base_commit=NOWHERE))
    try:
        asyncio.run(m.runner.save_branch(SID))
        events = [(e["type"], e["data"]) for e in m.db.sessions.events(SID)]
    finally:
        m.db.close()
    assert sh(source, "rev-parse", BRANCH) == ids[2]
    (error,), (saved,) = ([data for type_, data in events if type_ == wanted] for wanted in ("error", "branch_saved"))
    assert error["message"] == "the session branch was saved, but git could not list its commits"
    assert saved == {"branch": BRANCH, "auto_commit": False, "published": True, "head": ids[2][:12], "commits": []}
    assert NOWHERE in caplog.text       # what git said is for the log


def test_a_tag_named_like_the_session_branch_does_not_stand_for_it(tmp_path):
    source, ws = make_source(tmp_path / "src"), tmp_path / "ws"
    ids = make_workspace(ws)
    sh(ws, "tag", BRANCH, ids[0])
    assert projects.publish_local(Project(name="p", repo=str(source)), ws, BRANCH)
    assert sh(source, "for-each-ref", "--format=%(refname) %(objectname)", f"refs/heads/{BRANCH}", "refs/tags") == \
        f"refs/heads/{BRANCH} {ids[2]}"


def test_a_runner_saves_the_branch_when_git_cannot_list_its_commits(tmp_path):
    runner = Runner(tmp_path, None)
    ids = make_workspace(runner.ws)
    saved = runner.executor.op_save_branch({"session": SID, "repo": REPO, "branch": BRANCH, "base_commit": NOWHERE})
    assert saved.pop("commits_error") == "git could not list its commits"
    assert saved == {"auto_commit": False, "published": False, "head": ids[2][:12], "commits": []}
    assert "commits_error" not in runner.executor.op_save_branch(
        {"session": SID, "repo": REPO, "branch": BRANCH, "base_commit": ids[0]})


# A merge ------------------------------------------------------------------------------------------------------
def test_a_merge_keeps_the_branch_when_git_cannot_compare_it_with_the_base(tmp_path):
    source, ws = make_source(tmp_path / "src"), tmp_path / "ws"
    ids = make_workspace(ws)
    project = Project(name="p", repo=str(source))
    with pytest.raises(GitError, match="gone"):
        projects.merge(project, ws, SID, BRANCH, "gone", "title")       # the source has no such base branch
    assert sh(source, "rev-parse", BRANCH) == ids[2]


def test_a_merge_with_nothing_beyond_the_base_removes_the_branch(tmp_path):
    source, ws = make_source(tmp_path / "src"), tmp_path / "ws"
    sh(tmp_path, "clone", "-q", str(source), str(ws))
    sh(ws, "checkout", "-q", "-b", BRANCH)
    done = projects.merge(Project(name="p", repo=str(source)), ws, SID, BRANCH, "main", "title")
    assert done["merged"] is False and "nothing to merge" in done["message"]
    assert sh(source, "for-each-ref", "--format=%(refname)") == "refs/heads/main"


# Whether a commit is on the remote ----------------------------------------------------------------------------
def test_a_commit_counts_as_published_only_at_or_before_a_tip(tmp_path):
    ws = tmp_path / "ws"
    ids = make_workspace(ws)
    assert not published(ws, ids[1], [TRACKING])                # no such remote branch
    sh(ws, "update-ref", TRACKING, ids[1])
    assert [published(ws, sha, [TRACKING]) for sha in ids] == [True, True, False]
    assert published(ws, ids[2], [TRACKING, ids[2]])


@pytest.mark.parametrize("tip", ["damaged history", "tip without its commit", "unreadable tip"])
def test_a_commit_counts_as_published_when_git_cannot_tell(tmp_path, tip):
    ws = tmp_path / "ws"
    ids = make_workspace(ws)
    ref = ws / ".git" / TRACKING
    if tip == "damaged history":
        sh(ws, "update-ref", TRACKING, ids[2])
        damaged_commit(ws, ids)
    else:
        ref.parent.mkdir(parents=True)
        ref.write_text(f"{NOWHERE}\n" if tip == "tip without its commit" else "not a commit id\n")
    assert published(ws, ids[0], [TRACKING])


# A rewind ----------------------------------------------------------------------------------------------------
def test_the_state_of_a_branch_is_not_read_as_absent_when_git_is_killed(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    make_workspace(ws)
    real = projects._run
    monkeypatch.setattr(projects, "_run", lambda args, *rest, **options: (
        projects.GitResult(-9, "", "") if "rev-parse" in args else real(args, *rest, **options)))
    with pytest.raises(GitError, match="session branch"):
        checkpoints.git_state(ws, BRANCH)


def test_a_branch_whose_commit_is_missing_can_be_left_behind_by_a_rewind(tmp_path):
    ws = tmp_path / "ws"
    ids = make_workspace(ws)
    object_file(ws, ids[2]).unlink()
    assert checkpoints.git_state(ws, BRANCH)["tip"] == ids[2]
    checkpoints.reset_branch(ws, ids[1], BRANCH)
    assert sh(ws, "rev-parse", BRANCH) == ids[1]


def test_a_branch_that_did_not_exist_is_gone_again_after_an_undone_rewind(tmp_path):
    ws = tmp_path / "ws"
    ids = make_workspace(ws)
    sh(ws, "checkout", "-q", "--detach")
    sh(ws, "branch", "-q", "-D", BRANCH)
    before = checkpoints.git_state(ws, BRANCH)
    checkpoints.reset_branch(ws, ids[0], BRANCH)
    checkpoints.put_git_state(ws, before)
    assert sh(ws, "for-each-ref") == "" and sh(ws, "rev-parse", "HEAD") == ids[2]
