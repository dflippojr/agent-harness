"""What a session, an answer of the API or a tool result says of an error from git: the harness's own words, which name
no folder of the host. What git said is in the log, and an error that doesn't say whose words it has counts as git's.
Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from harness import changes, checkpoints, clone, projects, secret_scan
from harness.config import Project
from harness.manager import HarnessError, Manager
from harness.projects import GitError, GitResult
from harness.runner_contract import RunnerError
from harness.tools import ToolError, Workspace
from macrunner import harness_runner

from host_git import needs_host_git
from test_app_stores import _session
from test_checkpoints import later_work
from test_daemon import Script, events, make_cfg
from test_phase3 import edit_steps, finished, make_repo, project_cfg, sh
from test_remote_secret_scan import session as remote_session

SID = "0123456789"
BRANCH = f"agent/{SID}"
FOLDER = "/srv/somewhere/data"
TEXT = f"error: object file {FOLDER}/objects/ab/cd is empty"      # as git says it


@pytest.fixture(autouse=True)
def whole_log(caplog):
    caplog.set_level(logging.INFO)


def own_words(said: str, tmp_path: Path) -> str:
    """`said`, once it is checked that it holds nothing of git's or of the host's."""
    for foreign in (str(tmp_path), tempfile.gettempdir(), FOLDER, "fatal: ", "Command '"):
        assert foreign not in said, said
    assert said and not re.search(r"(?<!_)error: ", said), said
    return said


def everything_shown(m: Manager, sid: str) -> str:
    """What a session's events and its row say of how things went."""
    row = m.db.sessions.get_session(sid)
    told = [e["data"] for e in m.db.sessions.events(sid) if e["type"] in ("error", "status", "run_finished", "checkpoint")]
    return "\n".join([*map(json.dumps, told), json.dumps(row["run"]), row["stop_reason"], row["review_detail"]])


def failing(message: str = TEXT):
    """A call in which git fails with `message` on stderr."""
    def fail(*_args, **_kwargs):
        raise projects._failed(["x"], GitResult(128, "", message))
    return fail


# The error itself ----------------------------------------------------------------------------------------------
def test_an_error_that_says_nothing_about_itself_counts_as_git_s(tmp_path):
    assert str(GitError(TEXT)) == TEXT
    assert "the log" in own_words(GitError(f"git gc failed: {FOLDER} is odd").shown, tmp_path)
    assert own_words(RunnerError(f"{FOLDER} is odd", kind="git").shown, tmp_path) == GitError(f"{FOLDER} is odd").shown


def test_an_error_in_the_harness_s_words_is_shown_as_it_is():
    assert projects.Refusal("nothing to publish", 400).shown == "nothing to publish"
    assert projects.NotSaved(["git~1"], [], False).shown == str(projects.NotSaved(["git~1"], [], False))
    assert "more than" in projects.ObjectsLimit("more than 4 MB").shown
    assert projects.Refusal("refusing \udcff and \ud800").shown == "refusing \ufffd and \ufffd"      # names from a disk
    assert RunnerError("the macbook runner restarted", kind="restarted").shown == "the macbook runner restarted"


@pytest.mark.parametrize("text, says", [
    (TEXT, "damaged"),
    ("fatal: bad object HEAD", "damaged"),
    ("fatal: loose object 1f (stored in /srv/x/objects/1f) is corrupt", "damaged"),
    ("fatal: write error: No space left on device", "disk is full"),
    ("fatal: could not read Username for 'https://example.invalid': terminal prompts disabled", "login"),
    ("fatal: unable to access 'https://example.invalid/r.git/': The requested URL returned error: 403", "login"),
    ("git@example.invalid: Permission denied (publickey).\nfatal: Could not read from remote repository.", "login"),
    ("fatal: unable to access 'https://example.invalid/r.git/': Could not resolve host: example.invalid", "reached"),
    ("remote: Repository not found.\nfatal: repository 'https://example.invalid/r.git/' not found", "not found"),
    ("fatal: '/srv/x/gone.git' does not appear to be a git repository", "not found"),
    ("fatal: Remote branch gone not found in upstream origin", "no such branch"),
    (" ! [rejected]        a -> a (non-fast-forward)", "commits that this one doesn't have"),
    (" ! [remote rejected] a -> a (pre-receive hook declined)", "a rule or a hook there"),
    ("fatal: Unable to create '/srv/x/.git/index.lock': File exists.", "another git"),
    ("error: Your local changes to the following files would be overwritten by merge:\n\tapp.py", "in the way"),
])
def test_a_known_failure_of_git_is_told_with_what_to_do(text, says, tmp_path):
    said = own_words(projects.git_could_not("it", GitResult(128, "", text)).shown, tmp_path)
    assert says in said and "/srv" not in said and "example.invalid" not in said


@pytest.mark.parametrize("error, says", [
    (subprocess.TimeoutExpired(["git", "-C", FOLDER, "status"], 60), "time limit"),
    (PermissionError(13, "Permission denied", f"{FOLDER}/config"), "Permission denied (config)"),
    (OSError(f"{FOLDER} is odd"), "file"),
])
def test_other_errors_around_git_name_no_folder(error, says, tmp_path, caplog):
    assert says in own_words(projects.tell("saving", error), tmp_path)
    assert FOLDER in caplog.text


def test_the_log_has_both_and_no_login(caplog):
    said = projects.tell("could not save it", GitError(f"{TEXT} https://me:t0ken@example.invalid/r.git"),
                         "https://me:t0ken@example.invalid/r.git")
    assert FOLDER in caplog.text and said in caplog.text and "could not save it" in caplog.text
    assert "t0ken" not in caplog.text


# The end of a run and a review ---------------------------------------------------------------------------------
async def with_branch(m: Manager) -> tuple[str, Path, str]:
    await m.start(maintenance=False)
    s = await finished(m, m.create("bump the value", project="proj")["id"])
    assert s["status"] == "done", s["stop_reason"]
    return s["id"], Path(s["workspace"]), s["branch"]


def damage_tip(ws: Path) -> None:
    tip = sh(ws, "rev-parse", "HEAD")
    damaged = ws / ".git" / "objects" / tip[:2] / tip[2:]
    damaged.chmod(0o644)
    damaged.write_bytes(b"")


def in_a_run(tmp_path: Path, body, repo: Path | str = "", chat=None) -> None:
    async def whole():
        src = repo or make_repo(tmp_path / "src")
        m = Manager(project_cfg(tmp_path, str(src)), chat=chat or edit_steps())
        try:
            await body(m, src)
        finally:
            await m.stop()
    asyncio.run(whole())


@needs_host_git
def test_a_branch_that_could_not_be_saved(tmp_path, caplog):
    async def body(m, src):
        sid, ws, _ = await with_branch(m)
        damage_tip(ws)
        await m.runner.save_branch(sid)
        said = own_words(events(m, sid, "error")[-1]["message"], tmp_path)
        assert said.startswith("could not save the session branch: ") and "damaged" in said and "git fsck" in said
        assert "is empty" in caplog.text
        own_words(everything_shown(m, sid), tmp_path)
    in_a_run(tmp_path, body)


@needs_host_git
def test_a_save_that_takes_too_long(tmp_path, monkeypatch):
    async def body(m, src):
        sid, ws, _ = await with_branch(m)

        def slow(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(["git", "-C", str(ws), "push"], 600)
        monkeypatch.setattr(projects, "publish_local", slow)
        await m.runner.save_branch(sid)
        assert "time limit" in own_words(events(m, sid, "error")[-1]["message"], tmp_path)
    in_a_run(tmp_path, body)


def staged(src: Path) -> str:
    (src / "other.py").write_text("x\n")
    sh(src, "add", "other.py")
    return "the project's repository has staged changes"


def on_another_branch(src: Path) -> str:
    sh(src, "checkout", "-q", "-b", "other")
    return "the project's repository is on branch 'other', not main"


def changed_meanwhile(src: Path) -> str:
    (src / "app.py").write_text("VALUE = 9\n")
    return "in the way"


def conflicting(src: Path) -> str:
    (src / "app.py").write_text("VALUE = 9\n")
    sh(src, "commit", "-q", "-a", "-m", "meanwhile")
    return "merge conflicts in 'app.py'"


@needs_host_git
@pytest.mark.parametrize("obstacle", [staged, on_another_branch, changed_meanwhile, conflicting])
def test_a_merge_that_is_refused_says_why(tmp_path, obstacle):
    async def body(m, src):
        sid, _, _ = await with_branch(m)
        why = obstacle(src)
        with pytest.raises(HarnessError) as e:
            await m.review(sid, "merge")
        assert why in own_words(str(e.value), tmp_path)
        assert events(m, sid, "error")[-1]["message"] == f"merge failed: {e.value}"
        own_words(everything_shown(m, sid), tmp_path)
    in_a_run(tmp_path, body)


@needs_host_git
def test_a_push_that_is_refused_says_why(tmp_path, caplog):
    remote = make_repo(tmp_path / "remote.git", bare=True)

    async def body(m, src):
        sid, _, branch = await with_branch(m)
        hook = remote / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\npwd >&2\nexit 1\n")
        hook.chmod(0o755)
        with pytest.raises(HarnessError) as e:
            await m.review(sid, "push")
        assert "a rule or a hook there" in own_words(str(e.value), tmp_path)
        assert events(m, sid, "error")[-1]["message"] == f"push failed: {e.value}"
        assert str(remote) in caplog.text
    in_a_run(tmp_path, body, remote.as_uri())


# A run that can't start ----------------------------------------------------------------------------------------
@needs_host_git
@pytest.mark.parametrize("problem", ["no repository", "clone fails", "too slow"])
def test_a_run_that_cannot_start(tmp_path, problem, monkeypatch, caplog):
    src = tmp_path / "src"
    if problem == "clone fails":
        make_repo(src)
        (src / ".git" / "HEAD").write_text("nothing\n")
    elif problem == "too slow":
        def slow(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(["git", "clone", str(src)], 600)
        make_repo(src)
        monkeypatch.setattr(projects, "prepare", slow)

    async def body(m, _src):
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump the value", project="proj")["id"])
        assert s["status"] == "failed"
        said = own_words(everything_shown(m, s["id"]), tmp_path)
        assert {"no repository": "doesn't exist", "clone fails": "repository", "too slow": "time limit"}[problem] in said
        assert s["run"]["failure"]["message"] in s["stop_reason"]
        assert str(src) in caplog.text
    in_a_run(tmp_path, body, src)


@needs_host_git
def test_an_origin_that_could_not_be_refreshed(tmp_path, caplog):
    src, ws = make_repo(tmp_path / "src"), tmp_path / "ws"
    project = Project(name="p", repo=str(src))
    projects.prepare(project, ws, SID)
    src.rename(tmp_path / "moved")
    for error in (projects.refresh_origin(project, ws), clone.isolated_refresh_origin(ws, src, tmp_path)):
        assert "not found" in own_words(error, tmp_path)
    assert caplog.text.count("does not appear to be a git repository") == 2


def test_a_login_that_stays_names_no_folder(tmp_path):
    for reason in (PermissionError(13, "Permission denied", f"{FOLDER}/.git/config"), GitError(TEXT)):
        said = own_words(projects.LoginStays(reason).shown, tmp_path)
        assert said.startswith("the run did not start") and "start a new session" in said


# Checkpoints ---------------------------------------------------------------------------------------------------
@needs_host_git
def test_a_rewind_that_fails(tmp_path, monkeypatch, caplog):
    async def body():
        m, sid, _, _ = await later_work(tmp_path)
        try:
            monkeypatch.setattr("harness.checkpointer.reset_branch", failing())
            with pytest.raises(HarnessError) as e:
                await m.rewind(sid, 1)
            said = own_words(str(e.value), tmp_path)
            assert said.startswith("nothing was rewound: ") and "damaged" in said
            assert TEXT in caplog.text
            monkeypatch.setattr("harness.checkpointer.put_git_state", failing(f"{FOLDER} is odd"))
            with pytest.raises(HarnessError, match="could not be put back") as e:
                await m.rewind(sid, 1)
            own_words(str(e.value), tmp_path)
        finally:
            monkeypatch.undo()
            await m.stop()
    asyncio.run(body())


@needs_host_git
def test_files_that_a_rewind_cannot_remove_are_named_without_their_folder(tmp_path, monkeypatch):
    ws, store = tmp_path / "ws", checkpoints.Store(tmp_path / "store")
    ws.mkdir()
    sha = store.snapshot(ws, SID, 1, "", "")
    (ws / "later.txt").write_text("x")

    def refused(self, *_args, **_kwargs):
        raise PermissionError(13, "Permission denied", str(self))
    monkeypatch.setattr(Path, "unlink", refused)
    failures = store.restore(ws, sha)
    monkeypatch.undo()
    assert failures == ["'later.txt': Permission denied"]


@needs_host_git
@pytest.mark.parametrize("error", [failing(), None])
def test_a_fork_that_fails(tmp_path, monkeypatch, error):
    def no_disk(*_args):
        raise OSError(28, "No space left on device", f"{FOLDER}/workspaces/x")

    async def body():
        m, sid, _, _ = await later_work(tmp_path)
        try:
            monkeypatch.setattr(m.runner.checkpointer, "prepare_fork", error or no_disk)
            with pytest.raises(HarnessError) as e:
                await m.fork(sid, 1, "again")
            assert ("damaged" if error else "No space left on device") in own_words(str(e.value), tmp_path)
        finally:
            monkeypatch.undo()
            await m.stop()
    asyncio.run(body())


@needs_host_git
def test_a_checkpoint_that_was_skipped(tmp_path, monkeypatch, caplog):
    async def body():
        m, sid, _, _ = await later_work(tmp_path)
        try:
            monkeypatch.setattr(checkpoints.Store, "snapshot", failing())
            event = m.runner.checkpointer.take(sid)
            assert event["status"] == "skipped" and "damaged" in own_words(event["reason"], tmp_path)
            assert TEXT in caplog.text
        finally:
            monkeypatch.undo()
            await m.stop()
    asyncio.run(body())


# Answers of the API and a tool ---------------------------------------------------------------------------------
@pytest.mark.parametrize("ask", ["changes", "published"])
def test_the_changes_of_a_session(tmp_path, monkeypatch, ask):
    m = Manager(make_cfg(tmp_path), chat=Script([]))
    m.db.sessions.insert_session(_session(SID, workspace=str(tmp_path / "ws"), branch=BRANCH, base_commit="1" * 40))
    s = m.db.sessions.get_session(SID)
    monkeypatch.setattr("harness.manager.workspace_changes", failing())
    monkeypatch.setattr("harness.manager.published", failing())
    try:
        with pytest.raises(HarnessError) as e:
            asyncio.run(m.changes(SID) if ask == "changes" else
                        m._on_remote(s, [], {"repo": ".", "commit": "1" * 40}))
        assert "damaged" in own_words(str(e.value), tmp_path)
    finally:
        m.db.close()


def test_a_member_s_project_that_could_not_be_cloned(tmp_path, monkeypatch, caplog):
    m = Manager(make_cfg(tmp_path), chat=Script([]))
    monkeypatch.setattr(clone, "clone_public", failing(f"could not clone: Cloning into '{FOLDER}'...\nfatal: "
                                                       "repository 'https://github.com/a/b' not found"))
    m.db.accounts.insert_account({"user_id": "u1", "role": "member", "login": "made-up", "display_name": "made-up",
                                "enabled": 1, "disk_quota_bytes": 0, "max_running": 1, "max_queued": 1,
                                "created_at": 1, "updated_at": 1, "last_activity_at": 0})
    monkeypatch.setattr(m, "_account_disk_used", lambda *_a, **_k: 0)
    try:
        with pytest.raises(HarnessError) as e:
            m._clone_member_repo("u1", "b", {"disk_quota_bytes": 10**9}, "https://github.com/a/b",
                                 m.member_clones.generation("u1"))
        assert "not found" in own_words(str(e.value), tmp_path) and FOLDER in caplog.text
    finally:
        m.db.close()


@needs_host_git
@pytest.mark.parametrize("public", [False, True])
def test_the_clone_tool_names_no_folder_of_the_host(tmp_path, monkeypatch, public, caplog):
    source, root = make_repo(tmp_path / "repos" / "demo"), tmp_path / "workspaces" / "s1"
    root.mkdir(parents=True)
    monkeypatch.setattr(clone, "public_https_url", lambda _url: str(source))
    tools = Workspace(root, None, tmp_path / "repos", 8000, public_clone_only=public,
                      local_sources=lambda: True)
    with pytest.raises(ToolError) as e:
        asyncio.run(tools.git_clone("https://github.com/a/demo" if public else "local:demo", branch="gone"))
    assert "no such branch" in own_words(str(e.value), tmp_path)
    assert "Remote branch gone not found" in caplog.text


@needs_host_git
@pytest.mark.parametrize("scheme", ["file", "FILE"])
def test_a_folder_given_as_an_address_is_not_named(tmp_path, scheme):
    project = Project(name="proj", repo=f"{scheme}://{tmp_path}/gone.git")
    with pytest.raises(GitError) as e:
        projects.prepare(project, tmp_path / "ws", SID)
    assert own_words(e.value.shown, tmp_path).startswith("could not clone the project's repository: ")


# Files that can't be read ---------------------------------------------------------------------------------------
def closed_file(ws: Path, name: str) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    (ws / name).parent.mkdir(exist_ok=True)
    (ws / name).write_text("nobody reads it\n")
    (ws / name).chmod(0)


def refused_read(ws: Path, tmp_path: Path, **named) -> str:
    with pytest.raises(GitError) as e:
        changes.repo_diffs(ws, sh(ws, "rev-parse", "HEAD"), strict=True, **named)
    return own_words(e.value.shown, tmp_path)


@needs_host_git
@pytest.mark.parametrize("name", ["app.py", "new.txt", "sub/new.txt"])
def test_the_scan_of_a_file_that_cannot_be_read_names_it_and_says_what_to_do(tmp_path, name):
    ws = make_repo(tmp_path / "ws" / "src")
    closed_file(ws, name)
    for net in (False, True):
        said = refused_read(ws, tmp_path, net=net)
        assert f"could not read '{name}': Permission denied" in said and "Ask the agent" in said


@needs_host_git
def test_a_file_whose_folder_cannot_be_opened_is_named(tmp_path):
    ws = make_repo(tmp_path / "ws" / "src")
    (ws / "sub").mkdir()
    (ws / "sub" / "kept.txt").write_text("kept\n")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "a folder")
    if os.geteuid() == 0:
        pytest.skip("root opens every folder")
    (ws / "sub").chmod(0)
    try:
        said = refused_read(ws, tmp_path)
    finally:
        (ws / "sub").chmod(0o755)
    assert "sub/kept.txt" in said and "Ask the agent" in said


@needs_host_git
def test_a_repository_inside_that_cannot_be_opened_is_named(tmp_path):
    ws = make_repo(tmp_path / "ws" / "src").parent      # a workspace without a repository of its own
    if os.geteuid() == 0:
        pytest.skip("root opens every folder")
    (ws / "src").chmod(0)
    try:
        with pytest.raises(GitError) as e:
            changes.repo_diffs(ws, strict=True)
    finally:
        (ws / "src").chmod(0o755)
    said = own_words(e.value.shown, tmp_path)
    assert "could not read 'src'" in said and "Ask the agent" in said


@needs_host_git
@pytest.mark.parametrize("command, says", [("diff", "changes"), ("log", "commits")])
def test_a_scan_that_git_cannot_do_says_what_was_read_and_the_log_has_git_s_text(tmp_path, monkeypatch, command, says):
    ws = make_repo(tmp_path / "ws" / "src")
    base = sh(ws, "rev-parse", "HEAD")
    sh(ws, "commit", "-q", "--allow-empty", "-m", "another")
    real = changes._run_diff

    def run(*args, **named):
        if command in named.get("command", ("diff",)):
            return projects.GitResult(128, "", TEXT)
        return real(*args, **named)
    monkeypatch.setattr(changes, "_run_diff", run)
    with pytest.raises(GitError) as e:
        changes.repo_diffs(ws, base, strict=True)
    said = own_words(e.value.shown, tmp_path)
    assert says in said and "damaged" in said and TEXT in str(e.value)


@needs_host_git
def test_a_merge_with_a_file_that_cannot_be_read_names_it(tmp_path):
    async def body():
        m = Manager(project_cfg(tmp_path, str(make_repo(tmp_path / "ws" / "src"))), chat=Script(edit_steps()))
        await m.start()
        try:
            sid = m.create("bump the value", project="proj")["id"]
            ws = Path((await finished(m, sid))["workspace"])
            closed_file(ws, "new.txt")
            with pytest.raises(HarnessError) as e:
                await m.review(sid, "merge")
            for said in (str(e.value), events(m, sid, "error")[-1]["message"]):
                assert "could not read 'new.txt': Permission denied" in own_words(said, tmp_path)
                assert "Ask the agent" in said
        finally:
            await m.stop()
    asyncio.run(body())


@needs_host_git
def test_unread_names_can_be_sent(tmp_path):
    """The view and the scan name a file as the list of files does, whatever its name holds."""
    ws, name = make_repo(tmp_path / "ws" / "src"), os.fsdecode(b"\xff.txt")
    (ws / name).write_text("one\n")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "an odd name")
    closed_file(ws, name)
    view = changes.workspace_changes(ws, sh(ws, "rev-parse", "HEAD"),
                                     lambda diffs: (secret_scan.Scanner(tmp_path).scan(diffs, "s"), ["" for _ in diffs]))
    json.dumps(view, ensure_ascii=False).encode()
    [repo] = view["repos"]
    assert repo["unread"] == [repo["files"][0]["path"]] == ["\ufffd.txt"]


@needs_host_git
def test_a_repository_that_is_gone_is_named_by_its_folder(tmp_path):
    with pytest.raises(GitError) as e:
        projects.git(tmp_path, "status")
    assert own_words(e.value.shown, tmp_path).startswith(f"'{tmp_path.name}' is not a git repository. Ask the agent")


# The scanner ----------------------------------------------------------------------------------------------------
def test_a_scanner_that_is_missing_or_wrong_is_named_without_its_folder(tmp_path, caplog, monkeypatch):
    scanner = secret_scan.Scanner(tmp_path)
    said = own_words(scanner.scan([], "s")["message"], tmp_path)
    assert "is not installed" in said and str(scanner.binary) in caplog.text and str(scanner.binary) in scanner.problem()
    monkeypatch.setattr(scanner, "problem", lambda: f"gitleaks at {scanner.binary} is version 1, pinned 2")
    assert "is version 1, pinned 2" in own_words(scanner.scan([], "s")["message"], tmp_path)


def test_what_the_scanner_says_is_in_the_log(tmp_path, caplog, monkeypatch):
    scanner = secret_scan.Scanner(tmp_path)
    monkeypatch.setattr(scanner, "problem", lambda: "")
    monkeypatch.setattr(secret_scan.subprocess, "run", lambda *_args, **_named: subprocess.CompletedProcess(
        [], 2, b"", f"cannot open {FOLDER}/rules.toml".encode()))
    result = scanner.scan([{"path": ".", "head": "", "diff": "diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n+x\n"}], "s")
    assert result["status"] == "error" and "exited 2" in own_words(result["message"], tmp_path)
    assert f"{FOLDER}/rules.toml" in caplog.text


# A runner ------------------------------------------------------------------------------------------------------
def test_a_runner_s_own_folders_are_not_shown(tmp_path):
    ex = harness_runner.Executor(workspaces=tmp_path / "workspaces", repo_roots=[str(tmp_path / "allowed")], profile=None,
                                 home=tmp_path / "home", min_free_gb=0)
    with pytest.raises(harness_runner.OpError) as e:
        ex.project({"repo": str(tmp_path / "elsewhere")})
    assert "config.json" in own_words(RunnerError(str(e.value), e.value.kind, shown=e.value.shown).shown, tmp_path)
    (tmp_path / "file").write_text("")
    with pytest.raises(harness_runner.OpError) as e:
        ex.check_private(tmp_path / "file")
    own_words(RunnerError(str(e.value), e.value.kind, shown=e.value.shown).shown, tmp_path)


@needs_host_git
@pytest.mark.parametrize("old", [False, True], ids=["this runner", "one that doesn't say whose words it sends"])
def test_a_runner_s_errors(tmp_path, old, caplog):
    async def body():
        async with remote_session(tmp_path) as (m, s, ws, src, ex, runner):
            sid, name = s["id"], next(p.name for p in src.iterdir() if p.is_file())
            if old:
                result = m.hub.result
                m.hub.result = lambda *args, shown="", **named: result(*args, **named)
            (ws / name).write_text("changed\n")
            await m.runner.save_branch(sid)
            (src / name).write_text("in the way\n")
            with pytest.raises(HarnessError) as e:
                await m.review(sid, "merge")
            said = own_words(str(e.value), tmp_path)
            assert "in the way" in said and "would be overwritten" in caplog.text
            sh(src, "commit", "-q", "-a", "-m", "meanwhile")
            sh(src, "checkout", "-q", "-b", "other")
            sh(ws, "commit", "-q", "--allow-empty", "-m", "nowhere else")      # the clone borrows what the source has
            damage_tip(ws)
            await m.runner.save_branch(sid)
            said = own_words(events(m, sid, "error")[-1]["message"], tmp_path)
            assert said.startswith("could not save the session branch: ") and ("the log" if old else "damaged") in said
            assert "is empty" in caplog.text
            own_words(everything_shown(m, sid), tmp_path)
    asyncio.run(body())


@needs_host_git
def test_a_runner_sends_what_may_be_shown_beside_its_error(tmp_path):
    ex = harness_runner.Executor(workspaces=tmp_path / "workspaces", repo_roots=[str(tmp_path)], profile=None,
                                 home=tmp_path / "home", min_free_gb=0)
    ws = ex.workspace(SID, create=True)
    sh(tmp_path, "init", "-q", str(ws))
    for error, kind, said in ((projects.git_could_not("it", GitResult(128, "", TEXT)), "git", "damaged"), (projects.Refusal("said here"), "git", "said here"),
                              (PermissionError(13, "Permission denied", f"{FOLDER}/index"), "tool", "(index)")):
        def fail(_params, error=error):
            raise error
        ex.op_scan_input = fail
        with pytest.raises(harness_runner.OpError) as e:
            ex.handle("r", "scan_input", {"session": SID})
        assert e.value.kind == kind and said in own_words(e.value.shown, tmp_path) and str(error) in str(e.value)


@pytest.mark.parametrize("answer, says", [
    ("", None), ({"shown": "the base branch is gone"}, "the base branch is gone"), (TEXT, "the log")])
def test_a_runner_s_answer_about_origin(tmp_path, answer, says, caplog):
    """An answer that is text alone comes from a runner that doesn't say whose words it holds."""
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([]))
        try:
            async def call(_target, op, params, **_named):
                assert op == "refresh_origin" and params["shown"] is True
                return answer
            m.runner.hub.call = call
            s = {"id": SID, "target": "macbook", "base_branch": "main", "run": {}}
            return await m.runner._refresh_origin(s, Project(name="p", repo="https://example.invalid/r"), tmp_path,
                                                  True, False)
        finally:
            m.db.close()
    said = asyncio.run(body())
    if says is None:
        assert not said
    else:
        assert says in own_words(said, tmp_path) and (answer != TEXT or TEXT in caplog.text)


@needs_host_git
def test_a_runner_tells_a_server_about_origin_in_the_form_it_asks_for(tmp_path):
    ex = harness_runner.Executor(workspaces=tmp_path / "workspaces", repo_roots=[str(tmp_path)], profile=None,
                                 home=tmp_path / "home", min_free_gb=0)
    src = make_repo(tmp_path / "src")
    projects.prepare(Project(name="p", repo=str(src)), ex.workspace(SID, create=True), SID)
    params = {"session": SID, "repo": str(src), "base_branch": "gone"}
    said = ex.handle("r", "refresh_origin", params)
    assert "no such branch" in own_words(said, tmp_path)
    assert ex.handle("r", "refresh_origin", {**params, "shown": True}) == {"shown": said}
    assert ex.handle("r", "refresh_origin", {**params, "base_branch": "main", "shown": True}) == ""
