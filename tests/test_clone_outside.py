"""The git_clone tool's host clones are made outside the workspace and moved in when they are finished: nothing in the
workspace takes part in the clone."""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest
from host_git import needs_host_git

from harness import clone, projects, sandbox, tools
from harness.config import Project
from harness.llm import Completion
from harness.manager import Manager
from harness.tools import ToolError, Workspace
from test_app_stores import _session
from test_daemon import Script, make_cfg

URL = "https://github.com/octocat/Hello-World"


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    """No settings of this computer's user or system: only what a test sets."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "a")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "a@example.com")
        key = f"GIT_{who}_DATE"     # the same commit ids in every run, but for a date given
        monkeypatch.setenv(key, os.environ.get(key, "@1700000000 +0000"))


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


@pytest.fixture
def source(tmp_path) -> Path:
    """A repository `demo` whose files go through the filter `z`, if a config names one."""
    path = tmp_path / "repos" / "demo"
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    for i in range(300):
        (path / f"f{i}").write_text(f"{i}\n", encoding="utf-8")
    (path / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (path / "run.sh").chmod(0o755)
    (path / ".gitattributes").write_text("f* filter=z\n", encoding="utf-8")
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", "one")
    return path


@pytest.fixture(params=["local", "public"])
def tool(request, tmp_path, source, monkeypatch):
    """(workspace tools, url to clone) for a host clone: the owner's local one and a member's public one."""
    root = tmp_path / "workspaces" / "s1"
    root.mkdir(parents=True)
    if request.param == "public":
        monkeypatch.setattr(clone, "public_https_url", lambda url: str(source))
        monkeypatch.setattr(clone, "PUBLIC_CLONE_HOSTS", frozenset({"github.com"}))
        return Workspace(root, None, tmp_path / "repos", 8000, public_clone_only=True), URL
    return Workspace(root, None, tmp_path / "repos", 8000, local_sources=lambda: True), "local:demo"


def beside(ws: Workspace) -> list[str]:
    """What lies in the folder of the workspaces besides the workspace."""
    return sorted(p.name for p in ws.root.parent.iterdir() if p != ws.root)


@contextmanager
def written_during(change):
    """Make `change` over and over from another thread, until the block ends: git may write a file again."""
    done = threading.Event()

    def other() -> None:
        while not done.is_set():
            try:
                change()
            except OSError:
                pass
    thread = threading.Thread(target=other)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


@needs_host_git
@pytest.mark.parametrize("what", ["hook", "config"])
def test_what_is_written_into_the_target_takes_no_part_in_the_clone(tool, tmp_path, what):
    ws, url = tool
    git_dir, marker = ws.root / "r" / ".git", tmp_path / "marker"

    def hook() -> None:
        path = git_dir / "hooks" / "post-checkout"
        if not path.exists():
            made = path.with_name("made")
            made.write_text(f'#!/bin/sh\ntouch "{marker}"\n', encoding="utf-8")
            made.chmod(0o755)
            made.replace(path)

    def config() -> None:
        with open(git_dir / "config", "r+", encoding="utf-8") as f:   # once git has made it
            if "smudge" not in f.read():
                f.write(f'[filter "z"]\n\tsmudge = "touch \\"{marker}\\"; cat"\n')
    with written_during(hook if what == "hook" else config):
        assert asyncio.run(ws.git_clone(url, dest="r")).endswith(" into r")
    assert not marker.exists()
    assert (ws.root / "r" / "f7").read_text(encoding="utf-8") == "7\n"


def tree(root: Path, packs: bool = True) -> dict[str, tuple[int, bytes]]:
    """Mode and content of every file, except what differs between any two clones. Without `packs`, not the files that
    hold the objects: git may pack the same objects in another way each time."""
    return {p.relative_to(root).as_posix(): (p.stat().st_mode, p.read_bytes() if p.is_file() else b"")
            for p in root.rglob("*") if p.name != "index" and "logs" not in p.parts
            and (packs or "objects" not in p.parts)}


@needs_host_git
@pytest.mark.parametrize("dest", ["r", "new/deep/r", "empty", "link/r"])
def test_the_clone_is_the_one_git_makes(tool, tmp_path, source, dest):
    ws, url = tool
    (ws.root / "empty").mkdir()
    (ws.root / "real").mkdir()
    (ws.root / "link").symlink_to("real")   # inside the workspace: the clone goes where it leads, as before
    made = asyncio.run(ws.git_clone(url, dest=dest))
    assert made == f"cloned {str(source) if url == URL else url} into {dest.replace('link', 'real')}"
    plain = tmp_path / "plain"
    options = ["--config", "core.autocrlf=false"] if url == URL else ["--no-local"]
    sh(tmp_path, "clone", "-q", *options, "--", str(source), str(plain))
    assert tree(ws.root / dest, url == URL) == tree(plain, url == URL)
    objects = "cat-file", "--batch-all-objects", "--batch-check"
    assert sh(ws.root / dest, *objects) == sh(plain, *objects)
    assert (ws.root / dest).stat().st_mode == plain.stat().st_mode
    assert sh(ws.root / dest, "status", "--porcelain") == ""
    assert beside(ws) == []


def before_the_move(ws: Workspace, monkeypatch, change) -> None:
    """Run `change` once the clone is finished, just before it is moved to its place."""
    real = ws.files.move_in

    def move_in(made: Path, target: Path) -> None:
        assert made.parent.parent == ws.root.parent and made.parent.stat().st_mode & 0o777 == 0o700
        assert (made / "f7").exists() and not list(ws.root.rglob(".git"))
        change()
        real(made, target)
    monkeypatch.setattr(ws.files, "move_in", move_in)


def refused(ws: Workspace, url: str, dest: str, why: str) -> None:
    with pytest.raises(ToolError, match=why):
        asyncio.run(ws.git_clone(url, dest=dest))
    assert beside(ws) == ["elsewhere"] and list((ws.root.parent / "elsewhere").iterdir()) == []


@needs_host_git
def test_a_target_that_became_a_link_is_refused(tool, monkeypatch):
    ws, url = tool
    elsewhere = ws.root.parent / "elsewhere"
    elsewhere.mkdir()
    before_the_move(ws, monkeypatch, lambda: (ws.root / "r").symlink_to(elsewhere))
    refused(ws, url, "r", "changed in the meantime")
    assert (ws.root / "r").is_symlink()


@needs_host_git
def test_a_target_that_was_filled_is_refused(tool, monkeypatch):
    ws, url = tool
    (ws.root.parent / "elsewhere").mkdir()

    def fill() -> None:
        (ws.root / "r").mkdir()
        (ws.root / "r" / "mine").write_text("x", encoding="utf-8")
    before_the_move(ws, monkeypatch, fill)
    refused(ws, url, "r", "not empty")
    assert [p.name for p in (ws.root / "r").iterdir()] == ["mine"]


@needs_host_git
@pytest.mark.parametrize("swap", ["link", "file"])
def test_a_folder_above_the_target_that_changed_is_refused(tool, monkeypatch, swap):
    ws, url = tool
    elsewhere = ws.root.parent / "elsewhere"
    elsewhere.mkdir()
    (ws.root / "a" / "b").mkdir(parents=True)

    def change() -> None:
        (ws.root / "a").rename(ws.root / "old")
        if swap == "link":
            (ws.root / "a").symlink_to(elsewhere)
        else:
            (ws.root / "a").write_text("x", encoding="utf-8")
    before_the_move(ws, monkeypatch, change)
    refused(ws, url, "a/b/r", "changed in the meantime")
    assert list((ws.root / "old" / "b").iterdir()) == []


@needs_host_git
def test_a_folder_moved_while_its_path_is_opened_is_refused(tool, monkeypatch):
    ws, url = tool
    (ws.root.parent / "elsewhere").mkdir()
    (ws.root / "a").mkdir()
    real = os.mkdir

    def mkdir(path, *args, **kwargs) -> None:
        if path == "b":   # `a` is open now
            os.rename(ws.root / "a", ws.root / "old")
            real(ws.root / "a")
        real(path, *args, **kwargs)
    before_the_move(ws, monkeypatch, lambda: monkeypatch.setattr(os, "mkdir", mkdir))
    refused(ws, url, "a/b/r", "changed in the meantime")
    assert list((ws.root / "a").iterdir()) == []


@needs_host_git
def test_a_target_on_another_file_system_gets_nothing(tool, monkeypatch):
    ws, url = tool
    (ws.root.parent / "elsewhere").mkdir()

    def rename(*_args, **_kwargs) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
    before_the_move(ws, monkeypatch, lambda: monkeypatch.setattr(os, "rename", rename))
    refused(ws, url, "r", "could not move the finished folder to r")
    assert list(ws.root.iterdir()) == []


@needs_host_git
def test_a_failed_clone_leaves_nothing(tool):
    ws, url = tool
    with pytest.raises(ToolError, match="no such branch"):
        asyncio.run(ws.git_clone(url, dest="new/r", branch="nowhere"))
    assert list(ws.root.iterdir()) == [] and beside(ws) == []


@needs_host_git
def test_a_clone_over_the_size_limit_leaves_nothing(tmp_path, source, monkeypatch):
    monkeypatch.setattr(clone, "public_https_url", lambda url: str(source))
    root = tmp_path / "workspaces" / "s1"
    (root / "r").mkdir(parents=True)
    ws = Workspace(root, None, tmp_path / "repos", 8000, public_clone_only=True, clone_max_bytes=2_000)
    with pytest.raises(ToolError, match="quota"):
        asyncio.run(ws.git_clone(URL, dest="r"))
    assert list((root / "r").iterdir()) == [] and beside(ws) == []


@needs_host_git
def test_a_cancel_stops_git_and_leaves_nothing(tool, tmp_path, monkeypatch):
    ws, url = tool
    pid = tmp_path / "pid"
    stub = tmp_path / "bin" / "git"   # a git that takes long: it makes its target folder, the last argument, and waits
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\nfor last; do :; done\nmkdir -p "$last/.git"\necho $$ > "{pid}.new"\n'
                    f'mv "{pid}.new" "{pid}"\nexec sleep 60\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")

    async def body() -> None:
        task = asyncio.create_task(ws.git_clone(url, dest="r"))
        while not pid.exists():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid.read_text(encoding="utf-8")), 0)
        assert list(ws.root.iterdir()) == [] and beside(ws) == []
    asyncio.run(asyncio.wait_for(body(), 30))


def test_the_cleanup_removes_what_a_stopped_server_left(tmp_path):
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    try:
        for name, age in ((".clone-old", 7200), (".clone-new", 60)):
            made = m.cfg.workspaces_dir / name
            (made / "tree").mkdir(parents=True)
            os.utime(made, (time.time() - age,) * 2)
        report: dict = {"orphans_removed": [], "workspaces_removed": [], "kept": []}
        m.maintenance._workspaces(time.time(), report)
        assert report["orphans_removed"] == [".clone-old"]
        assert [p.name for p in m.cfg.workspaces_dir.iterdir()] == [".clone-new"]
    finally:
        m.db.close()


@needs_host_git
def test_a_first_clone_waits_until_no_container_of_the_session_runs(tmp_path, source, monkeypatch):
    """A session that ran without a repository, and whose project has one now."""
    cfg = make_cfg(tmp_path)
    cfg.projects["demo"] = Project(name="demo", repo=str(source))
    m = Manager(cfg, chat=Script([Completion(content="ok")]))
    answers = []

    async def running(sid, install):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(sandbox, "running_session_containers", running)
    try:
        def session(sid: str) -> dict:
            ws = m.cfg.workspaces_dir / sid
            ws.mkdir(parents=True)
            m.db.sessions.insert_session(_session(sid, workspace=str(ws), project="demo",
                                                  context=[{"role": "system", "content": "on {base_branch}"}]))
            return m.db.sessions.get_session(sid)
        new, old = session("new"), session("old")
        asyncio.run(m.runner._setup_repo(new))   # a new session has no container: Docker isn't asked
        m.bus.emit(old["id"], "tool_result", {"id": "c1", "name": "run_shell", "ok": True})
        ws = Path(old["workspace"])
        for answer, status in ((["0" * 64], 409), (sandbox.SandboxUnavailable("no answer"), 503)):
            answers.append(answer)
            with pytest.raises(projects.GitError, match="was not cloned") as refusal:
                asyncio.run(m.runner._setup_repo(old))
            assert refusal.value.status == status and list(ws.iterdir()) == []
        assert m.runner.sandbox(old)._sweep_running   # the end of this run removes that container
        answers.append([])
        asyncio.run(m.runner._setup_repo(old))
        assert (ws / "f7").exists() and answers == []
    finally:
        m.db.close()


@needs_host_git
@pytest.mark.parametrize("ends", ["cancel", "timeout"])
def test_what_git_started_ends_with_it(tmp_path, source, monkeypatch, ends):
    """A local clone has helpers of its own. One that went on would make its folder again after that was removed."""
    said, folder = tmp_path / "helper", tmp_path / "bin"
    folder.mkdir()
    (folder / "git").write_text(f'#!/bin/sh\nsleep 60 >/dev/null 2>&1 &\necho $! > "{said}.new"\n'
                                f'mv "{said}.new" "{said}"\nwait\n', encoding="utf-8")
    (folder / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(folder), prepend=os.pathsep)
    real = tools.run_cmd
    if ends == "timeout":
        monkeypatch.setattr(tools, "run_cmd", lambda *args, **options: real(*args, **{**options, "timeout": 2}))
    (tmp_path / "workspaces" / "s1").mkdir(parents=True)
    ws = Workspace(tmp_path / "workspaces" / "s1", None, tmp_path / "repos", 8000, local_sources=lambda: True)

    async def body() -> None:
        task = asyncio.create_task(ws.git_clone("local:demo"))
        while not said.exists():
            await asyncio.sleep(0.01)
        if ends == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if ends == "cancel" else ToolError):
            await task
    asyncio.run(body())
    helper = psutil.Process(int(said.read_text())) if psutil.pid_exists(int(said.read_text())) else None
    if helper is not None:
        try:
            helper.wait(5)
        except psutil.TimeoutExpired:
            helper.kill()
            pytest.fail("the helper went on")
    assert beside(ws) == []
