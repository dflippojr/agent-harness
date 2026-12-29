"""A workspace is removed only when git has said that it holds no work that exists only there, and an answer that git
could not give is named as such: by the scheduled clean-up on the Server and on a runner, at the end of a run, before a merge and for a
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
from harness.clone import isolated_refresh_origin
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


def slow_listing(monkeypatch) -> None:
    """`git rev-list` runs into its time limit; every other command is the real one."""
    real = projects._run

    def run(args, *rest, **options):
        if "rev-list" in args:
            raise subprocess.TimeoutExpired(["git", *args], 600)
        return real(args, *rest, **options)
    monkeypatch.setattr(projects, "_run", run)


class Server:
    """The scheduled clean-up of a Server with one finished session, long past its retention."""

    def __init__(self, tmp_path: Path, monkeypatch):
        async def no_docker(args, timeout=60, input_=None):
            return 0, "", ""
        monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)
        self.project: Project | None = Project(name="scratch", repo=REPO)
        monkeypatch.setattr(catalog, "get_project", lambda *_a: self.project)
        self.manager = Manager(make_cfg(tmp_path), chat=Script([]))
        self.ws = self.manager.cfg.workspaces_dir / SID

    def clean_up(self, base: str, review: str, repo: str = REPO, also_removed: list[str] | None = None,
                 head: str = "") -> str:
        """Why the workspace was kept, '' when it was removed. Without `repo` its project isn't configured. `head`: the
        commit of the last review."""
        m, seen = self.manager, {}
        self.project = Project(name="scratch", repo=repo) if repo else None
        m.db.sessions.insert_session(_session(SID, workspace=str(self.ws), branch=BRANCH, base_commit=base,
                                              review=review, created_at=OLD, updated_at=OLD))
        if head:
            m.db.sessions.insert_event(SID, "review", {"action": "merge", "state": review, "detail": "",
                                                       "head": head[:12]})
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
        assert seen["report"]["workspaces_removed"] == [SID] * removed + (also_removed or [])
        assert removed == (SID not in kept)
        return kept.get(SID, "")


class Runner:
    """A runner that is asked to remove a session's workspace."""

    def __init__(self, tmp_path: Path, _monkeypatch):
        (tmp_path / "workspaces").mkdir()
        self.executor = harness_runner.Executor(workspaces=tmp_path / "workspaces", repo_roots=[str(tmp_path)],
                                                profile=None,
                                                home=tmp_path / "home", min_free_gb=0)
        self.ws = self.executor.workspace(SID)

    def clean_up(self, base: str, review: str, repo: str = REPO, head: str = "") -> str:
        done = self.executor.handle("r", "cleanup_workspace", {
            "session": SID, "repo": repo, "branch": BRANCH, "base_commit": base, "review": review,
            "saved": head[:12]})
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
    assert reason.startswith("git could not save or check it: git rev-list: ")


@REVIEW
def test_a_workspace_stays_when_git_takes_too_long(host, review, monkeypatch):
    ids = make_workspace(host.ws)
    if review:
        sh(host.ws, "update-ref", TRACKING, ids[0])
    slow_listing(monkeypatch)
    reason = host.clean_up(ids[0], review)
    assert (host.ws / "a.txt").read_text() == "second"
    assert reason == "git could not save or check it: it ran into the time limit"


@REVIEW
def test_a_workspace_with_unpushed_commits_stays(host, review):
    ids = make_workspace(host.ws)
    sh(host.ws, "update-ref", TRACKING, ids[1])
    assert host.clean_up(ids[0], review) == "it has commits or stashed changes that exist only there"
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
    assert host.clean_up(ids[0], "pushed") == "it has commits or stashed changes that exist only there"
    assert (host.ws / "a.txt").exists()


def test_a_workspace_without_commits_of_its_own_is_removed(host):
    ids = make_workspace(host.ws)
    assert host.clean_up(ids[2], "") == ""
    assert not host.ws.exists()


def test_a_slow_save_of_the_branch_keeps_the_workspace_with_the_reason(tmp_path, monkeypatch):
    server = Server(tmp_path, monkeypatch)
    ids = make_workspace(server.ws)
    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired(["git", "push"], 600)
    monkeypatch.setattr(projects, "publish_local", slow)
    assert "could not save" in server.clean_up(ids[0], "", repo=str(tmp_path / "src"))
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
    assert saved == {"branch": BRANCH, "auto_commit": False, "published": True, "head": ids[2][:12],
                     "saved": ids[2][:12], "commits": []}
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
    assert saved == {"auto_commit": False, "published": False, "head": ids[2][:12], "saved": "", "commits": []}
    assert "commits_error" not in runner.executor.op_save_branch(
        {"session": SID, "repo": REPO, "branch": BRANCH, "base_commit": ids[0]})


# A merge ------------------------------------------------------------------------------------------------------
def test_a_merge_keeps_the_branch_when_git_cannot_compare_it_with_the_base(tmp_path):
    source, ws = make_source(tmp_path / "src"), tmp_path / "ws"
    ids = make_workspace(ws)
    project = Project(name="p", repo=str(source))
    with pytest.raises(GitError) as e:
        projects.merge(project, ws, SID, BRANCH, "gone", "title")       # the source has no such base branch
    assert str(e.value) == f"git could not compare {BRANCH} with gone in the project's repository"
    assert sh(source, "rev-parse", BRANCH) == ids[2]


def test_a_merge_with_nothing_beyond_the_base_removes_the_branch(tmp_path):
    source, ws = make_source(tmp_path / "src"), tmp_path / "ws"
    sh(tmp_path, "clone", "-q", str(source), str(ws))
    sh(ws, "checkout", "-q", "-b", BRANCH)
    done = projects.merge(Project(name="p", repo=str(source)), ws, SID, BRANCH, "main", "title",
                          start=sh(source, "rev-parse", "main"))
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


# All work in a workspace counts -------------------------------------------------------------------------------
def add_nested(ws: Path, name: str, *, pushed: bool) -> Path:
    """A repository inside the workspace that its branch records, as a commit of all files does."""
    nested = ws / name
    make_workspace(nested)
    if pushed:
        sh(nested, "update-ref", TRACKING, "HEAD")
    sh(ws, "-c", "advice.addEmbeddedRepo=false", "add", name)
    sh(ws, "commit", "-q", "-m", "a repository inside")
    return nested


def head_elsewhere(ws: Path, ids) -> None:
    sh(ws, "checkout", "-q", "--detach", ids[0])


def another_branch(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    sh(ws, "checkout", "-q", "-b", "side/line")
    commit(ws, "aside")
    sh(ws, "checkout", "-q", BRANCH)


def detached_commit(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    sh(ws, "checkout", "-q", "--detach")
    commit(ws, "on no branch")


def linked_worktree(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    sh(ws, "worktree", "add", "-q", "--detach", str(ws.parent.parent / "elsewhere"))
    commit(ws.parent.parent / "elsewhere", "in a linked worktree")


def stash(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / "a.txt").write_text("put aside")
    sh(ws, "stash")


def new_file(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / "new.txt").write_text("x")


def changed_file(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / "a.txt").write_text("changed")


def untracked_repository(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    make_workspace(ws / "nested")


def commit_in_nested(ws: Path, ids) -> None:
    add_nested(ws, "nested", pushed=False)
    sh(ws, "update-ref", TRACKING, "HEAD")


def file_in_nested(ws: Path, ids) -> None:
    (add_nested(ws, "nested", pushed=True) / "new.txt").write_text("x")
    sh(ws, "update-ref", TRACKING, "HEAD")


def nested_without_its_repository(ws: Path, ids) -> None:
    nested = add_nested(ws, "nested", pushed=True)
    sh(ws, "update-ref", TRACKING, "HEAD")
    (nested / ".git").rename(ws.parent.parent / "taken")


def commit_in_submodule(ws: Path, ids, name: str = "sub") -> None:
    source = ws.parent.parent / "sub-source"
    make_workspace(source)
    sh(ws, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), name)
    sh(ws, "commit", "-q", "-m", "a submodule")
    sh(ws, "update-ref", TRACKING, "HEAD")
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        sh(ws / name, "config", key, value)
    sh(ws / name, "checkout", "-q", "-b", "aside")
    commit(ws / name, "in the submodule")
    sh(ws / name, "checkout", "-q", "-")


def submodule_taken_out(ws: Path, ids) -> None:
    commit_in_submodule(ws, ids, "libs/sub")
    sh(ws, "rm", "-q", "-f", "libs/sub")
    sh(ws, "commit", "-q", "-m", "without the submodule")
    sh(ws, "update-ref", TRACKING, "HEAD")


def file_git_is_told_to_skip(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / "a.txt").write_text("changed")
    sh(ws, "update-index", "--assume-unchanged", "a.txt")


def modules_elsewhere(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / ".git" / "modules").symlink_to(ws.parent)


def autostash_of_a_paused_rebase(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / "a.txt").write_text("put aside by the rebase")
    sh(ws, "-c", "sequence.editor=sed -i 1s/pick/edit/", "rebase", "-q", "-i", "--autostash", ids[1])
    assert sh(ws, "status", "--porcelain") == "" and sh(ws, "stash", "list") == ""


def autostash_of_the_other_rebase(ws: Path, ids) -> None:
    sh(ws, "update-ref", TRACKING, ids[2])
    (ws / "a.txt").write_text("put aside by the rebase")
    aside = sh(ws, "stash", "create")
    sh(ws, "checkout", "-q", "--", "a.txt")
    (ws / ".git" / "rebase-apply").mkdir()
    (ws / ".git" / "rebase-apply" / "autostash").write_text(f"{aside}\n")


def add_ignored_worktree(ws: Path) -> Path:
    """A linked worktree in a folder that git ignores."""
    (ws / ".gitignore").write_text("trees/\n")
    commit(ws, "ignore the worktrees")
    sh(ws, "update-ref", TRACKING, "HEAD")
    sh(ws, "worktree", "add", "-q", "--detach", str(ws / "trees" / "x"))
    return ws / "trees" / "x"


def as_the_sandbox_writes_it(ws: Path, tree: Path) -> None:
    """The worktree's two pointers as git in the sandbox writes them, where the workspace is /workspace."""
    for pointer in (tree / ".git", ws / ".git" / "worktrees" / tree.name / "gitdir"):
        pointer.write_text(pointer.read_text().replace(str(ws), "/workspace"))


def file_in_ignored_worktree(ws: Path, ids) -> None:
    (add_ignored_worktree(ws) / "new.txt").write_text("x")


def file_in_ignored_worktree_of_the_sandbox(ws: Path, ids) -> None:
    tree = add_ignored_worktree(ws)
    (tree / "a.txt").write_text("changed")
    as_the_sandbox_writes_it(ws, tree)


def submodule_moved_to_a_commit_of_its_own(ws: Path, ids) -> None:
    commit_in_submodule(ws, ids)
    sh(ws / "sub", "checkout", "-q", "--detach", "aside")
    sh(ws / "sub", "branch", "-q", "-D", "aside")
    sh(ws, "add", "sub")
    sh(ws, "commit", "-q", "-m", "the submodule moves")
    sh(ws, "update-ref", TRACKING, "HEAD")


COMMITS, FILES = "commits or stashed changes that exist only there", "files that were not committed"


@pytest.mark.parametrize("work, reason", [
    (head_elsewhere, f"it has {COMMITS}"), (another_branch, f"it has {COMMITS}"),
    (detached_commit, f"it has {COMMITS}"), (linked_worktree, f"it has {COMMITS}"), (stash, f"it has {COMMITS}"),
    (new_file, f"it has {FILES}"), (changed_file, f"it has {FILES}"), (untracked_repository, f"it has {FILES}"),
    (commit_in_nested, f"a repository inside it has {COMMITS}"),
    (file_in_nested, f"a repository inside it has {FILES}"),
    (nested_without_its_repository, "a repository inside it has lost its .git, but not its files"),
    (commit_in_submodule, f"a repository inside it has {COMMITS}"),
    (file_git_is_told_to_skip, "it has files that git was told not to look at"),
    (modules_elsewhere, "git could not save or check it: '.git/modules' is not a folder"),
    (autostash_of_a_paused_rebase, f"it has {COMMITS}"), (autostash_of_the_other_rebase, f"it has {COMMITS}"),
    (file_in_ignored_worktree, f"a linked worktree inside it has {FILES}"),
    (file_in_ignored_worktree_of_the_sandbox, f"a linked worktree inside it has {FILES}"),
    (submodule_moved_to_a_commit_of_its_own, f"a repository inside it has {COMMITS}"),
    (submodule_taken_out, "it has the repository of a submodule that is no longer checked out"),
])
def test_a_workspace_with_work_that_exists_only_there_stays(host, work, reason):
    ids = make_workspace(host.ws)
    work(host.ws, ids)
    assert host.clean_up(ids[0], "") == reason
    assert (host.ws / "a.txt").exists()


def test_a_workspace_without_its_repository_stays(host):
    ids = make_workspace(host.ws)
    (host.ws / ".git").rename(host.ws / "git.bak")
    assert host.clean_up(ids[0], "") == "its git repository is missing"
    assert (host.ws / "git.bak").is_dir()


def test_a_workspace_whose_project_is_gone_stays(host):
    ids = make_workspace(host.ws)
    assert host.clean_up(ids[2], "", repo="") == "its project is no longer set up with a repository"
    assert (host.ws / "a.txt").exists()


def test_a_workspace_that_never_got_a_base_commit_is_removed(host):
    host.ws.mkdir(parents=True)
    (host.ws / "a.txt").write_text("x")
    assert host.clean_up("", "", repo="") == ""
    assert not host.ws.exists()


def test_what_git_ignores_does_not_keep_a_workspace(host):
    ids = make_workspace(host.ws)
    (host.ws / ".gitignore").write_text("build/\n")
    commit(host.ws, "ignore the build")
    make_workspace(host.ws / "build" / "nested")
    (host.ws / "build" / "out.bin").write_text("x")
    sh(host.ws, "update-ref", TRACKING, "HEAD")
    assert host.clean_up(ids[0], "pushed") == ""
    assert not host.ws.exists()


def test_a_repository_inside_that_is_on_its_own_remote_does_not_keep_a_workspace(host):
    ids = make_workspace(host.ws)
    add_nested(host.ws, "nested", pushed=True)
    sh(host.ws, "update-ref", TRACKING, "HEAD")
    assert host.clean_up(ids[0], "pushed") == ""
    assert not host.ws.exists()


@pytest.mark.parametrize("sandbox", [False, True])
def test_a_linked_worktree_without_work_does_not_keep_a_workspace(host, sandbox):
    ids = make_workspace(host.ws)
    tree = add_ignored_worktree(host.ws)
    if sandbox:
        as_the_sandbox_writes_it(host.ws, tree)
    assert host.clean_up(ids[0], "pushed") == ""
    assert not host.ws.exists()


def tagged_source(path: Path) -> str:
    """A repository whose tag `v1` is on no branch; returns the commit."""
    make_workspace(path)
    sh(path, "checkout", "-q", "--detach")
    release = commit(path, "release")
    sh(path, "tag", "-a", "v1", "-m", "v1")
    sh(path, "checkout", "-q", BRANCH)
    return release


def clone_at_a_tag(ws: Path, tmp_path: Path, *options: str) -> Path:
    tagged_source(tmp_path / "library")
    sh(ws, "clone", "-q", *options, "--branch", "v1", f"file://{tmp_path / 'library'}", "library")
    sh(ws, "-c", "advice.addEmbeddedRepo=false", "add", "library")
    sh(ws, "commit", "-q", "-m", "a clone inside")
    sh(ws, "update-ref", TRACKING, "HEAD")
    return ws / "library"


CLONES = pytest.mark.parametrize("options", [(), ("--depth", "1")], ids=["whole", "shallow"])


@CLONES
def test_a_clone_inside_at_a_tag_does_not_keep_a_workspace(host, tmp_path, options):
    ids = make_workspace(host.ws)
    clone_at_a_tag(host.ws, tmp_path, *options)
    assert host.clean_up(ids[0], "pushed") == ""
    assert not host.ws.exists()


@CLONES
def test_a_commit_after_the_tag_keeps_a_workspace(host, tmp_path, options):
    ids = make_workspace(host.ws)
    library = clone_at_a_tag(host.ws, tmp_path, *options)
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        sh(library, "config", key, value)
    commit(library, "after the release")
    sh(library, "tag", "v2")            # a tag made there says nothing about the remote
    sh(host.ws, "add", "library")
    sh(host.ws, "commit", "-q", "-m", "the clone moves")
    sh(host.ws, "update-ref", TRACKING, "HEAD")
    assert host.clean_up(ids[0], "pushed") == f"a repository inside it has {COMMITS}"


def test_a_submodule_at_the_commit_of_the_base_does_not_keep_a_workspace(host, tmp_path):
    make_workspace(host.ws)
    release = tagged_source(tmp_path / "library")
    sh(host.ws, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(tmp_path / "library"), "library")
    sh(host.ws / "library", "checkout", "-q", release)
    sh(host.ws, "add", "library")
    sh(host.ws, "commit", "-q", "-m", "a submodule at a release")
    assert host.clean_up(sh(host.ws, "rev-parse", "HEAD"), "") == ""
    assert not host.ws.exists()


def test_a_workspace_with_too_many_repositories_inside_stays(host, monkeypatch):
    monkeypatch.setattr(projects, "WORK_REPOSITORIES", 2, raising=False)
    ids = make_workspace(host.ws)
    for name in ("one", "two"):
        add_nested(host.ws, name, pushed=True)
    sh(host.ws, "update-ref", TRACKING, "HEAD")
    assert host.clean_up(ids[0], "") == "it has too many repositories inside to check"


def test_a_workspace_that_git_cannot_read_whole_stays(host, monkeypatch):
    ids, real = make_workspace(host.ws), projects._run
    sh(host.ws, "update-ref", TRACKING, "HEAD")

    def run(args, *rest, **options):        # git goes on after a folder it can't open, with exit code 0
        done = real(args, *rest, **options)
        return projects.GitResult(0, done.out, "warning: could not open directory 'closed/'") \
            if "status" in args else done
    monkeypatch.setattr(projects, "_run", run)
    assert "could not open directory" in host.clean_up(ids[0], "pushed")
    assert (host.ws / "a.txt").exists()


@pytest.mark.parametrize("trouble", [RecursionError("too deep"), ValueError("embedded null byte"),
                                     subprocess.TimeoutExpired(["git"], 600)], ids=lambda e: type(e).__name__)
def test_one_workspace_that_cannot_be_checked_does_not_end_the_clean_up(tmp_path, monkeypatch, caplog, trouble):
    server = Server(tmp_path, monkeypatch)
    ids = make_workspace(server.ws)
    other = server.ws.with_name("zzz")
    make_workspace(other)
    server.manager.db.sessions.insert_session(_session("zzz", workspace=str(other), branch=BRANCH, created_at=OLD,
                                                       updated_at=OLD))
    real = projects.snapshot

    def snapshot(workspace, message):
        if workspace == server.ws:
            raise trouble
        return real(workspace, message)
    monkeypatch.setattr(projects, "snapshot", snapshot)
    reason = server.clean_up(ids[0], "", repo=str(make_source(tmp_path / "src")), also_removed=["zzz"])
    assert "could not" in reason and server.ws.exists() and not other.exists()
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("cleanup kept workspace")]
    assert SID in line and "could not" in line       # who was kept and why is in the log, once


def test_a_kept_workspace_can_be_discarded_by_hand(tmp_path, monkeypatch):
    server = Server(tmp_path, monkeypatch)
    ids = make_workspace(server.ws)
    (server.ws / ".git").rename(server.ws / "git.bak")
    m = server.manager
    m.cfg.projects["scratch"] = Project(name="scratch", repo=REPO)
    m.db.sessions.insert_session(_session(SID, workspace=str(server.ws), branch=BRANCH, base_commit=ids[0]))

    class NoSandbox:
        async def remove(self):
            return None
    monkeypatch.setattr(m.runner, "sandbox", lambda s: NoSandbox())
    try:
        assert asyncio.run(m.review(SID, "discard"))["workspace_removed"] == 1
    finally:
        m.db.close()
    assert not server.ws.exists()


# A project with a local source --------------------------------------------------------------------------------
def test_a_local_project_keeps_what_the_session_branch_does_not_hold(host, tmp_path):
    source = make_source(tmp_path / "src")
    ids = make_workspace(host.ws)
    sh(host.ws, "checkout", "-q", "-b", "side")
    (host.ws / "late.txt").write_text("x")
    assert host.clean_up(ids[0], "", repo=str(source)) == f"it has {COMMITS}"
    assert sh(host.ws, "show", "side:late.txt") == "x" and sh(source, "rev-parse", BRANCH) == ids[2]


def test_a_local_project_is_removed_once_its_branch_is_saved(host, tmp_path):
    source = make_source(tmp_path / "src")
    ids = make_workspace(host.ws)
    (host.ws / "late.txt").write_text("x")
    assert host.clean_up(ids[0], "", repo=str(source)) == ""
    assert sh(source, "show", f"{BRANCH}:late.txt") == "x" and not host.ws.exists()


def test_the_clean_up_leaves_a_saved_branch_that_is_ahead_alone(host, tmp_path):
    source, ids = make_source(tmp_path / "src"), make_workspace(host.ws)
    sh(host.ws, "push", "-q", str(source), BRANCH)
    sh(host.ws, "reset", "-q", "--hard", ids[1])
    assert host.clean_up(ids[0], "", repo=str(source)) == ""
    assert sh(source, "rev-parse", BRANCH) == ids[2] and not host.ws.exists()


def test_the_clean_up_does_not_bring_back_the_branch_of_a_merged_session(host, tmp_path):
    source, ids = make_source(tmp_path / "src"), make_workspace(host.ws)
    assert host.clean_up(ids[0], "merged", repo=str(source), head=ids[2]) == ""
    assert sh(source, "branch", "--list", BRANCH) == "" and not host.ws.exists()


def test_the_clean_up_saves_what_came_after_the_merge(host, tmp_path):
    source, ids = make_source(tmp_path / "src"), make_workspace(host.ws)
    (host.ws / "late.txt").write_text("x")
    assert host.clean_up(ids[0], "merged", repo=str(source), head=ids[2]) == ""
    assert sh(source, "show", f"{BRANCH}:late.txt") == "x"


@pytest.mark.parametrize("history", ["other commits", "no common commit"])
def test_the_clean_up_replaces_no_saved_branch(host, tmp_path, history):
    source, ids = make_source(tmp_path / "src"), make_workspace(host.ws)
    sh(host.ws, "push", "-q", str(source), BRANCH)
    if history == "other commits":
        sh(host.ws, "reset", "-q", "--hard", ids[1])
        commit(host.ws, "instead")
    else:
        sh(host.ws, "update-ref", "-d", f"refs/heads/{BRANCH}")
    assert "saved branch" in host.clean_up(ids[0], "", repo=str(source))
    assert sh(source, "rev-parse", BRANCH) == ids[2] and host.ws.exists()


# Saving the branch over the one saved before ------------------------------------------------------------------
@pytest.fixture
def saved(tmp_path):
    """(project, source, workspace, ids) of a session whose branch is saved in the source."""
    source, ws = make_source(tmp_path / "src"), tmp_path / "ws"
    ids, project = make_workspace(ws), Project(name="p", repo=str(source))
    projects.publish_local(project, ws, BRANCH)
    return project, source, ws, ids


def add_in_source(source: Path, text: str = "a person's commit") -> str:
    """A person's commit on the session's branch in the source repository."""
    sh(source, "checkout", "-q", BRANCH)
    (source / "theirs.txt").write_text(text)
    sh(source, "add", "-A")
    sh(source, "commit", "-q", "-m", text)
    sh(source, "checkout", "-q", "main")
    return sh(source, "rev-parse", BRANCH)


def test_a_save_carries_new_commits_and_a_rewritten_branch(saved):
    project, source, ws, ids = saved
    third = commit(ws, "third")
    assert projects.publish_local(project, ws, BRANCH) and sh(source, "rev-parse", BRANCH) == third
    sh(ws, "reset", "-q", "--hard", ids[1])         # as a rewind or `git commit --amend` leaves it
    instead = commit(ws, "instead")
    assert projects.publish_local(project, ws, BRANCH, last_saved=third[:12])
    assert sh(source, "rev-parse", BRANCH) == instead
    sh(ws, "reset", "-q", "--hard", ids[1])         # and without a commit of its own
    assert projects.publish_local(project, ws, BRANCH, last_saved=instead[:12])
    assert sh(source, "rev-parse", BRANCH) == ids[1]


@pytest.mark.parametrize("record", ["none", "older"])
def test_a_rewritten_branch_replaces_only_what_was_saved_last(saved, record):
    project, source, ws, ids = saved
    sh(ws, "reset", "-q", "--hard", ids[1])
    commit(ws, "instead")
    with pytest.raises(GitError, match="saved branch"):
        projects.publish_local(project, ws, BRANCH, last_saved="" if record == "none" else ids[1][:12])
    assert sh(source, "rev-parse", BRANCH) == ids[2]


@pytest.mark.parametrize("fetched", [False, True])
@pytest.mark.parametrize("then", ["a commit", "a rewrite", "nothing"])
def test_a_save_keeps_a_commit_that_was_added_in_the_source(saved, fetched, then):
    project, source, ws, ids = saved
    theirs = add_in_source(source)
    if fetched:                                     # as the start of the next run does
        assert projects.refresh_origin(project, ws) == ""
    if then == "a rewrite":
        sh(ws, "reset", "-q", "--hard", ids[1])
    if then != "nothing":
        commit(ws, "third")
    with pytest.raises(GitError, match="saved branch"):
        projects.publish_local(project, ws, BRANCH, last_saved=ids[2][:12])
    assert sh(source, "rev-parse", BRANCH) == theirs


def test_a_save_keeps_a_commit_that_arrives_during_it(saved, monkeypatch):
    project, source, ws, ids = saved
    sh(ws, "reset", "-q", "--hard", ids[1])
    commit(ws, "instead")
    real, theirs = projects._saved_tip, []

    def then_a_person_commits(*args):
        tip = real(*args)
        theirs.append(add_in_source(source))
        return tip
    monkeypatch.setattr(projects, "_saved_tip", then_a_person_commits)
    with pytest.raises(GitError):
        projects.publish_local(project, ws, BRANCH, last_saved=ids[2][:12])
    assert sh(source, "rev-parse", BRANCH) == theirs[0]


def advised_merge(ws: Path, error: str) -> None:
    """Do what the message asks the agent for. It also says when not to."""
    assert "Merging also brings back" in error and "ask the person who runs the server" in error
    assert f"merge origin/{BRANCH} into its branch" in error and "--allow-unrelated-histories" in error
    assert str(ws.parent) not in error
    sh(ws, "merge", "-q", "--no-edit", "--allow-unrelated-histories", f"origin/{BRANCH}")


@pytest.mark.parametrize("member", [False, True])
def test_merging_the_saved_branch_lets_the_next_save_through(saved, member):
    project, source, ws, ids = saved
    theirs = add_in_source(source)
    (ws / "ours.txt").write_text("x")
    projects.snapshot(ws, "ours")
    with pytest.raises(GitError) as e:
        projects.publish_local(project, ws, BRANCH, last_saved=ids[2][:12])
    # The next run starts with a fetch.
    assert (isolated_refresh_origin(ws, source, ws.parent) if member else projects.refresh_origin(project, ws)) == ""
    advised_merge(ws, str(e.value))
    assert projects.publish_local(project, ws, BRANCH, last_saved=ids[2][:12])
    assert sh(source, "merge-base", BRANCH, theirs) == theirs and sh(source, "show", f"{BRANCH}:ours.txt") == "x"


def test_a_branch_without_a_common_commit_is_saved_once_the_saved_one_is_merged(saved):
    project, source, ws, ids = saved
    sh(ws, "update-ref", "-d", f"refs/heads/{BRANCH}")
    (ws / "ours.txt").write_text("x")
    assert projects.snapshot(ws, "leftovers")
    with pytest.raises(GitError) as e:
        projects.publish_local(project, ws, BRANCH, last_saved=ids[2][:12])
    assert sh(source, "rev-parse", BRANCH) == ids[2]
    assert projects.refresh_origin(project, ws) == ""
    advised_merge(ws, str(e.value))
    assert projects.publish_local(project, ws, BRANCH, last_saved=ids[2][:12])
    assert sh(source, "merge-base", BRANCH, ids[2]) == ids[2] and sh(source, "show", f"{BRANCH}:ours.txt") == "x"


def test_a_merge_takes_a_rewritten_branch_and_no_commit_that_was_added_in_the_source(saved):
    project, source, ws, ids = saved
    sh(source, "checkout", "-q", "-B", "main", ids[0])      # the base that the session started from
    sh(ws, "reset", "-q", "--hard", ids[1])
    instead = commit(ws, "instead")
    theirs = add_in_source(source)
    with pytest.raises(GitError, match="saved branch"):
        projects.merge(project, ws, SID, BRANCH, "main", "title", last_saved=ids[2][:12])
    assert sh(source, "rev-parse", BRANCH, "main").split() == [theirs, ids[0]]
    sh(source, "branch", "-q", "-f", BRANCH, ids[2])
    assert projects.merge(project, ws, SID, BRANCH, "main", "title", source_ref=instead,
                          last_saved=ids[2][:12])["merged"]
    assert sh(source, "show", "main:a.txt") == "instead"


def test_a_runner_is_told_what_was_saved_last(tmp_path):
    runner, source = Runner(tmp_path, None), make_source(tmp_path / "src")
    ids = make_workspace(runner.ws)
    asked = {"session": SID, "repo": str(source), "branch": BRANCH, "base_commit": ids[0]}
    assert runner.executor.op_save_branch(asked)["published"]
    sh(runner.ws, "reset", "-q", "--hard", ids[1])
    instead = commit(runner.ws, "instead")
    with pytest.raises(GitError, match="saved branch"):
        runner.executor.op_save_branch(asked)
    assert runner.executor.op_save_branch({**asked, "saved": ids[2][:12]})["published"]
    assert sh(source, "rev-parse", BRANCH) == instead


ELSEWHERE = pytest.mark.parametrize("elsewhere", ["detached", "another branch"])


def leave_the_branch(ws: Path, elsewhere: str) -> str:
    """End a run with HEAD away from the session branch, at a commit of its own."""
    sh(ws, "checkout", "-q", *(["--detach"] if elsewhere == "detached" else ["-b", "side"]))
    return commit(ws, "aside")


@ELSEWHERE
def test_a_save_records_the_commit_it_saved(tmp_path, monkeypatch, elsewhere):
    source, server = make_source(tmp_path / "src"), Server(tmp_path, monkeypatch)
    ids, m = make_workspace(server.ws), server.manager
    server.project = m.cfg.projects["scratch"] = Project(name="scratch", repo=str(source))
    m.db.sessions.insert_session(_session(SID, workspace=str(server.ws), branch=BRANCH, base_commit=ids[0]))
    try:
        aside = leave_the_branch(server.ws, elsewhere)
        asyncio.run(m.runner.save_branch(SID))
        event = m.db.sessions.events(SID)[-1]
        assert (event["type"], event["data"]["head"], event["data"]["saved"]) == ("branch_saved", aside[:12], ids[2][:12])
        sh(server.ws, "checkout", "-q", BRANCH)
        sh(server.ws, "commit", "-q", "--amend", "-m", "amended")
        asyncio.run(m.runner.save_branch(SID))
        assert [e["type"] for e in m.db.sessions.events(SID)] == ["branch_saved"] * 2
        assert sh(source, "rev-parse", BRANCH) == sh(server.ws, "rev-parse", BRANCH) != ids[2]
    finally:
        m.db.close()


@ELSEWHERE
def test_a_runner_tells_which_commit_it_saved(tmp_path, elsewhere):
    runner, source = Runner(tmp_path, None), make_source(tmp_path / "src")
    ids = make_workspace(runner.ws)
    aside = leave_the_branch(runner.ws, elsewhere)
    asked = {"session": SID, "repo": str(source), "branch": BRANCH, "base_commit": ids[0], "saved": ""}
    for _ in range(2):                  # pushed, then found there
        done = runner.executor.op_save_branch(asked)
        assert (done["head"], done["saved"], done["published"]) == (aside[:12], ids[2][:12], True)


def test_the_last_record_of_a_save_counts():
    def event(type_: str, **data) -> dict:
        return {"type": type_, "data": data}
    old = event("branch_saved", head="a" * 12)          # of a runner that names only HEAD
    assert projects.saved_head([old]) == "a" * 12
    assert projects.saved_head([old, event("branch_saved", head="b" * 12, saved="c" * 12)]) == "c" * 12
    assert projects.saved_head([old, event("error", message="merge failed", saved="d" * 12)]) == "d" * 12
    assert projects.saved_head([old, event("error", message="something else")]) == "a" * 12
    assert projects.saved_head([event("error", message="merge failed", saved="d" * 12),
                                event("review", head="e" * 12)]) == "e" * 12
    assert projects.saved_head([event("error", message="something else")]) == ""


def test_a_runner_tells_what_a_failed_merge_saved(tmp_path):
    runner, source = Runner(tmp_path, None), make_source(tmp_path / "src")
    make_workspace(runner.ws)
    head = sh(runner.ws, "rev-parse", "HEAD")
    asked = {"session": SID, "repo": str(source), "branch": BRANCH, "base_branch": "gone", "title": "t",
             "expect_head": head}
    with pytest.raises(harness_runner.OpError, match="could not compare"):      # a Server that doesn't ask for it
        runner.executor.handle("r", "merge", asked)
    done = runner.executor.handle("r", "merge", {**asked, "saved": ""})
    assert (done["merged"], done["saved"]) == (False, head[:12]) and "could not compare" in done["error"]


def test_the_server_replaces_only_the_branch_that_the_session_saved_last(tmp_path, monkeypatch):
    source, server = make_source(tmp_path / "src"), Server(tmp_path, monkeypatch)
    ids, m = make_workspace(server.ws), server.manager
    project = m.cfg.projects["scratch"] = Project(name="scratch", repo=str(source))
    server.project = project
    m.db.sessions.insert_session(_session(SID, workspace=str(server.ws), branch=BRANCH, base_commit=ids[0]))

    def save() -> list[str]:
        asyncio.run(m.runner.save_branch(SID))
        return [e["data"]["message"] for e in m.db.sessions.events(SID) if e["type"] == "error"]
    try:
        assert projects.saved_head(m.db.sessions.events(SID)) == ""
        assert save() == [] and projects.saved_head(m.db.sessions.events(SID)) == ids[2][:12]
        sh(server.ws, "reset", "-q", "--hard", ids[1])
        instead = commit(server.ws, "instead")
        assert save() == [] and sh(source, "rev-parse", BRANCH) == instead
        theirs = add_in_source(source)
        assert projects.refresh_origin(project, server.ws) == ""
        commit(server.ws, "third")
        (error,) = save()
        assert "could not save the session branch: the saved branch" in error and str(tmp_path) not in error
        assert sh(source, "rev-parse", BRANCH) == theirs and projects.saved_head(m.db.sessions.events(SID)) == instead[:12]
    finally:
        m.db.close()


def test_a_save_refuses_a_branch_that_shares_no_commit_with_the_saved_one(saved):
    project, source, ws, ids = saved
    sh(ws, "update-ref", "-d", f"refs/heads/{BRANCH}")
    assert projects.snapshot(ws, "leftovers")
    with pytest.raises(GitError, match="saved branch"):
        projects.publish_local(project, ws, BRANCH)
    assert sh(source, "rev-parse", BRANCH) == ids[2]


def test_a_save_refuses_to_replace_commits_the_workspace_does_not_have(saved, tmp_path):
    project, source, ws, _ids = saved
    sh(source, "checkout", "-q", BRANCH)
    theirs = commit(source, "added in the source")
    sh(source, "checkout", "-q", "main")
    commit(ws, "third")
    with pytest.raises(GitError, match="saved branch"):
        projects.publish_local(project, ws, BRANCH)
    assert sh(source, "rev-parse", BRANCH) == theirs
