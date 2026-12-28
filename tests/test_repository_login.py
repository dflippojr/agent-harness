"""A login in a repository address is used for the clone, and shown nowhere: not in events, errors or logs."""

from __future__ import annotations

import asyncio
import base64
import functools
import http.server
import json
import os
import stat
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from harness import local_owner, maintenance, projects
from harness.api import create_app
from harness.config import Project, RunnerConfig
from harness.llm import Completion
from harness.manager import Manager
from harness.runner_contract import RunnerError
from harness.tools import ToolError
from harness_modules.memory_library import service as memory_service
from harness_modules.runners.service import RunnerHub

from host_git import needs_host_git
from test_daemon import Script, events, make_cfg, needs_pinned_dirs, wait_status
from test_phase3 import make_repo, sh

TOKEN = "madeup-t0ken"  # a login made up for these tests


class _Private(http.server.SimpleHTTPRequestHandler):
    """Serves a folder to requests that carry the login `alice:madeup-t0ken`; everyone else gets a 401."""

    def do_GET(self):
        wanted = base64.b64encode(f"alice:{TOKEN}".encode()).decode()
        if self.headers.get("Authorization") == f"Basic {wanted}":
            super().do_GET()
            return
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="test"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args):
        """Quiet."""


@pytest.fixture
def host(tmp_path, monkeypatch):
    """`127.0.0.1:port` of a server with the private repository `/o/r.git`; git asks nobody for a password."""
    bare = make_repo(tmp_path / "www" / "o" / "r.git", bare=True)
    sh(bare, "update-server-info")
    empty = tmp_path / "gitconfig"
    empty.write_bytes(b"")
    for key, value in {"GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                       "GIT_ASKPASS": "", "SSH_ASKPASS": "", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}.items():
        monkeypatch.setenv(key, value)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_Private, directory=str(tmp_path / "www")))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def run_session(tmp_path: Path, repo: str) -> SimpleNamespace:
    """One session on a project at `repo`, and all that the Server tells about it, as one text."""
    cfg = make_cfg(tmp_path)
    cfg.projects["proj"] = Project(name="proj", repo=repo)
    m = Manager(cfg, chat=Script([Completion(content="done")]))

    async def body():
        await m.start()
        try:
            sid = m.create("look around", project="proj")["id"]
            s = await wait_status(m, sid, "done", "failed")
            told = [m.db.sessions.events(sid), s, m.summary(s)]
            transcripts = [p.read_text(encoding="utf-8") for p in cfg.data_dir.rglob("*.md")]
            return SimpleNamespace(session=s, ready=events(m, sid, "workspace_ready"), errors=events(m, sid, "error"),
                                   told=json.dumps(told, default=str) + "\n".join(transcripts))
        finally:
            await m.stop()
    return asyncio.run(body())


@needs_host_git
def test_a_session_on_an_address_with_a_login_works_and_does_not_show_it(tmp_path, host, caplog):
    caplog.set_level("DEBUG")
    ran = run_session(tmp_path, f"http://alice:{TOKEN}@{host}/o/r.git")
    assert ran.session["status"] == "done"
    assert [ready["repo"] for ready in ran.ready] == [f"http://{host}/o/r.git"]
    for text in (ran.told, caplog.text):
        assert TOKEN not in text and "alice" not in text


@needs_host_git
@pytest.mark.parametrize("login", ["alice:wrong-t0ken@", "wrong-t0ken@"])
def test_a_failed_clone_names_the_repository_without_the_login(tmp_path, host, caplog, login):
    caplog.set_level("DEBUG")
    ran = run_session(tmp_path, f"http://{login}{host}/o/r.git")
    assert ran.session["status"] == "failed"
    assert [error["code"] for error in ran.errors] == ["workspace_error"]
    for text in (ran.errors[0]["message"], ran.session["stop_reason"]):
        assert f"could not clone http://{host}/o/r.git: " in text
    for text in (ran.told, caplog.text):
        assert "wrong-t0ken" not in text and "alice" not in text


@needs_host_git
def test_a_clone_that_takes_too_long_does_not_show_the_login(tmp_path, host, caplog, monkeypatch):
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if "clone" in cmd:
            raise subprocess.TimeoutExpired(cmd, 600)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(projects.subprocess, "run", run)
    caplog.set_level("DEBUG")
    ran = run_session(tmp_path, f"http://alice:{TOKEN}@{host}/o/r.git")
    assert ran.session["status"] == "failed"
    assert "time limit" in ran.session["stop_reason"] and f"http://{host}/o/r.git" in caplog.text
    for text in (ran.told, caplog.text):
        assert TOKEN not in text and "alice" not in text


@needs_host_git
def test_fetch_and_push_do_not_show_the_login(tmp_path, host, caplog):
    workspace = tmp_path / "ws"
    good = Project(name="proj", repo=f"http://alice:{TOKEN}@{host}/o/r.git")
    branch = projects.prepare(good, workspace, "login01")["branch"]
    assert projects.refresh_origin(good, workspace) == ""

    refused = Project(name="proj", repo=f"http://wrong-t0ken@{host}/o/r.git")
    message = projects.refresh_origin(refused, workspace)
    assert "asks for a login" in message and host in caplog.text
    assert "wrong-t0ken" not in message + caplog.text
    with pytest.raises(projects.GitError, match="push failed") as e:
        projects.push(refused, workspace, branch)
    assert host in str(e.value) and "wrong-t0ken" not in str(e.value)

    # A push that works, over a local path that git takes for the address.
    (tmp_path / "gitconfig").write_text(
        f'[url "{(tmp_path / "www").as_posix()}/"]\n\tinsteadOf = http://alice:{TOKEN}@{host}/\n', encoding="utf-8")
    assert projects.push(good, workspace, branch) == f"pushed {branch} to http://{host}/o/r.git"
    assert sh(tmp_path / "www" / "o" / "r.git", "rev-parse", branch) == projects.head(workspace)


def ends_inside_the_login(address: str, kept: int) -> str:
    """Output whose last `kept` characters begin in the middle of the login of `address`."""
    rest = address[address.index(TOKEN) + 3:]
    return "x" * kept + address + "y" * (kept - len(rest))


@needs_host_git
def test_long_output_is_cut_after_the_login_is_gone(tmp_path, host, monkeypatch, caplog):
    project = Project(name="proj", repo=f"http://alice:{TOKEN}@{host}/o/r.git")
    workspace = tmp_path / "ws"
    branch = projects.prepare(project, workspace, "login02")["branch"]
    real = projects.git

    def git(repo, *args, **kwargs):
        for command, kept in (("clone", 1500), ("fetch", 500), ("push", 1500)):
            if command in args:
                return projects.GitResult(128, "", ends_inside_the_login(project.repo, kept))
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(projects, "git", git)
    with pytest.raises(projects.GitError, match="could not clone") as clone:
        projects.prepare(project, tmp_path / "ws2", "login03")
    with pytest.raises(projects.GitError, match="push failed") as push:
        projects.push(project, workspace, branch)
    assert projects.refresh_origin(project, workspace)
    logged = next(r.args[1] for r in caplog.records if r.args and r.args[0] == "could not refresh origin")
    for text in (str(clone.value), str(push.value), logged):
        assert TOKEN[3:] not in text and text.endswith("yyy")


@pytest.mark.parametrize("address, shown", [
    ("https://alice:pw@example.com/o/r.git", "https://example.com/o/r.git"),
    ("https://t0ken@example.com:8443/o/r", "https://example.com:8443/o/r"),
    ("https://:pw@example.com/o/r", "https://example.com/o/r"),
    ("https://alice:p@w@example.com/o/r", "https://example.com/o/r"),
    ("https://alice:p%2Fw@example.com/o/r", "https://example.com/o/r"),
    ("https://alice:p/w@example.com/o/r", "https://example.com/o/r"),
    ("https://alice:p#w?x@example.com/o/r", "https://example.com/o/r"),
    ("https://alice:p w@example.com/o/r", "https://example.com/o/r"),
    ("ssh://alice@example.com/o/r", "ssh://example.com/o/r"),
    ("ssh://alice@[::1]:2222/o/r", "ssh://[::1]:2222/o/r"),
    ("https://git:pw@example.com/o/r", "https://example.com/o/r"),
    ("https://alice:alice@example.com/o/r", "https://example.com/o/r"),
    ("https://git@pw@example.com/o/r", "https://example.com/o/r"),
    # no login, or only the name `git`, which holds no secret: unchanged
    ("ssh://git@example.com:2222/o/r", "ssh://git@example.com:2222/o/r"),
    ("https://example.com/o/r.git", "https://example.com/o/r.git"),
    ("https://example.com:8443/@scope/r", "https://example.com:8443/@scope/r"),
    ("https://example.com/o/r@v1", "https://example.com/o/r@v1"),
    ("http://[::1]:8443/o/r@v1", "http://[::1]:8443/o/r@v1"),
    ("file:///srv/a@b/r.git", "file:///srv/a@b/r.git"),
    ("git@example.com:o/r.git", "git@example.com:o/r.git"),
    ("/srv/a@b/r", "/srv/a@b/r"),
    ("C:\\repos\\a@b", "C:\\repos\\a@b"),
    ("", ""),
])
def test_an_address_is_shown_with_its_host_owner_and_repository(address, shown):
    assert projects.without_login(address, address) == shown


@pytest.mark.parametrize("address, text, shown", [
    # what git prints: the user name alone, the rest of a password, the name decoded
    ("https://t0ken@example.com/o/r", "could not read Password for 'https://t0ken@example.com': no", None),
    ("https://a:p@w@example.com/o/r", "unable to access 'https://w@example.com/o/r/': Bad hostname",
     "unable to access 'https://example.com/o/r/': Bad hostname"),
    ("https://t0%2Fken@example.com/o/r", "could not read Password for 'https://t0/ken@example.com': no", None),
    ("https://a:p/w@example.com/o/r", "unable to access 'https://a:p/w@example.com/o/r/': Bad port",
     "unable to access 'https://example.com/o/r/': Bad port"),
    ("ssh://t0ken@example.com/o/r", "t0ken@example.com: Permission denied", "example.com: Permission denied"),
    # ssh leaves out the port, and the brackets of an IPv6 address
    ("ssh://t0ken@example.com:2222/o/r", "t0ken@example.com: Permission denied", "example.com: Permission denied"),
    ("ssh://t0ken@[2001:db8::1]:2222/o/r", "t0ken@2001:db8::1: Permission denied", "2001:db8::1: Permission denied"),
    ("ssh://t0ken@[2001:db8::1]/o/r", "t0ken@[2001:db8::1]: Permission denied", "[2001:db8::1]: Permission denied"),
    ("ssh://git@example.com/o/r", "git@example.com: Permission denied", "git@example.com: Permission denied"),
    # an address that git's own settings put in place of the project's
    ("https://example.com/o/r", "could not read Password for 'https://t0ken@example.com': no", None),
    ("/srv/r", "fatal: mail a@b.example, see https://example.com/x@y",
     "fatal: mail a@b.example, see https://example.com/x@y"),
])
def test_git_output_is_shown_without_the_login(address, text, shown):
    assert projects.without_login(text, address) == (shown or "could not read Password for 'https://example.com': no")


def library_manager(tmp_path: Path, monkeypatch, repo: str) -> tuple[Manager, list[dict]]:
    """A Server whose memory library is at `repo`, and the phone notifications it sends."""
    cfg = make_cfg(tmp_path)
    library = cfg.memory_library
    library.enabled, library.writes, library.repo = True, True, repo
    library.clone_dir, library.profile_path = str(tmp_path / "library"), "profile.md"
    sent: list[dict] = []
    monkeypatch.setattr(Manager, "notifier", SimpleNamespace(enabled=True, send=sent.append))
    return Manager(cfg, chat=Script([Completion(content="done")])), sent


def test_a_memory_library_that_can_not_be_cloned_does_not_show_the_login(tmp_path, host, caplog, monkeypatch):
    caplog.set_level("DEBUG")
    m, sent = library_manager(tmp_path, monkeypatch, f"http://wrong-t0ken@{host}/o/r.git")
    library = m.memory_library

    async def body():
        errors = []
        for _ in range(3):  # the third failure in a row sends the notification
            with pytest.raises(ToolError, match="couldn't be cloned") as e:
                await library.refresh(force=True)
            errors.append(str(e.value))
        app = create_app(m)
        app.state.manager = m
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://127.0.0.1:{m.cfg.port}",
                                     headers={local_owner.HEADER: m.local_owner_token}) as client:
            answer = await client.get("/api/admin/v1/memory")
        assert answer.status_code == 200
        return [*errors, answer.json()["refresh_error"]]

    texts = asyncio.run(body())
    texts += [library.memory_index(), sent[0]["message"]]
    m.db.close()
    for text in texts:
        assert host in text and "wrong-t0ken" not in text
    assert "memory library refresh failed" in caplog.text and "wrong-t0ken" not in caplog.text


@needs_pinned_dirs
def test_a_memory_library_that_can_not_be_pushed_does_not_show_the_login(tmp_path, host, monkeypatch):
    m, _ = library_manager(tmp_path, monkeypatch, f"http://alice:{TOKEN}@{host}/o/r.git")
    library = m.memory_library

    async def body():
        await library.refresh(force=True)
        for key, value in (("user.name", "t"), ("user.email", "t@t"),
                           ("remote.origin.url", f"http://wrong-t0ken@{host}/o/r.git")):
            sh(library.root, "config", key, value)
        with pytest.raises(ToolError, match="couldn't be pushed") as e:
            await library.owner_write("profile.md", "new\n", "a note")
        return str(e.value)

    text = asyncio.run(body())
    m.db.close()
    assert host in text and "wrong-t0ken" not in text


def test_a_memory_library_error_is_cut_after_the_login_is_gone(tmp_path, monkeypatch):
    address = f"http://alice:{TOKEN}@example.com/o/r.git"
    m, _ = library_manager(tmp_path, monkeypatch, address)

    async def run_cmd(*_args, **_kwargs):
        return 128, "", "x" * (300 - address.index("@") + 3) + address  # the cut keeps the login but for its end

    monkeypatch.setattr(memory_service, "run_cmd", run_cmd)
    with pytest.raises(ToolError, match="couldn't be cloned"):
        asyncio.run(m.memory_library.refresh(force=True))
    m.db.close()
    assert "xxxhttp://" in m.memory_library.refresh_error
    assert "alice" not in m.memory_library.refresh_error and TOKEN[:4] not in m.memory_library.refresh_error


def test_the_mask_stays_fast_on_long_output():
    text = "://" * 100_000 + "a" * 300_000 + "@" * 100_000
    projects.without_login(text, "https://alice:pw@example.com/o/r")  # a slow pattern would take minutes here


def test_an_answer_from_a_runner_is_shown_without_the_login():
    """A runner that is not updated yet still answers with the whole address."""
    address = f"https://alice:{TOKEN}@example.com/o/r.git"

    async def ask(hub, op, **answer):
        call = asyncio.create_task(hub.call("macbook", op, {"session": "0123456789", "repo": address}))
        request = (await hub.poll("macbook", "inst", [], {}))["requests"][0]
        assert request["params"]["repo"] == address  # the runner needs the login
        assert hub.result("macbook", request["id"], **answer)
        return await call

    async def body():
        hub = RunnerHub({"macbook": RunnerConfig(name="macbook")})
        with pytest.raises(RunnerError, match="^could not clone https://example.com/o/r.git: no$") as e:
            await ask(hub, "prepare", ok=False, error=f"could not clone {address}: no", kind="git")
        assert e.value.kind == "git"
        assert await ask(hub, "refresh_origin", ok=True, value=f"no access to {address}") == \
            "no access to https://example.com/o/r.git"
        pushed = await ask(hub, "push", ok=True, value={"message": f"pushed agent/x to {address}", "head": "abc"})
        assert pushed == {"message": "pushed agent/x to https://example.com/o/r.git", "head": "abc"}
        assert await ask(hub, "size", ok=True, value=7) == 7
    asyncio.run(body())


# ---------------------------------------------------------------- the workspace itself, which the agent can read

def files_with_the_login(root: Path, *others: str) -> list[str]:
    """The files under `root` that hold the made-up login, or its user name in an address, or one of `others`."""
    marks = [mark.encode() for mark in (TOKEN, "alice:", "alice@", *others)]
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*")
                  if path.is_file() and any(mark in path.read_bytes() for mark in marks))


def config(workspace: Path, *args: str) -> str:
    return sh(workspace, "config", *args)


@needs_host_git
@pytest.mark.parametrize("base_only", [False, True])
def test_a_new_workspace_does_not_hold_the_login(tmp_path, host, base_only):
    project = Project(name="proj", repo=f"http://alice:{TOKEN}@{host}/o/r.git")
    workspace = tmp_path / "ws"
    info = projects.prepare(project, workspace, "login04", base_only=base_only)
    assert files_with_the_login(workspace) == []
    assert config(workspace, "remote.origin.url") == f"http://{host}/o/r.git"
    assert (workspace / "app.py").is_file() and sh(workspace, "branch", "--show-current") == info["branch"]
    # The Server still fetches, and that leaves nothing behind either (FETCH_HEAD, reflogs).
    bare = tmp_path / "www" / "o" / "r.git"
    seed = tmp_path / "www" / "o" / "r.git-seed"
    sh(seed, "commit", "-q", "--allow-empty", "-m", "two")
    sh(seed, "push", "-q", str(bare), "main")
    sh(bare, "update-server-info")
    assert projects.refresh_origin(project, workspace, info["base_branch"] if base_only else "") == ""
    assert sh(workspace, "rev-parse", "origin/main") == sh(bare, "rev-parse", "main") != info["base_commit"]
    assert files_with_the_login(workspace) == []


@needs_host_git
def test_a_clone_that_is_cut_off_leaves_no_login_on_disk(tmp_path, host, monkeypatch):
    """Nor would a Server that stopped just then: what git had written until then holds none."""
    real, written = subprocess.run, []

    def run(cmd, *args, **kwargs):
        done = real(cmd, *args, **kwargs)
        if "clone" in cmd:
            assert done.returncode == 0
            tree = Path(cmd[-1])
            assert (tree / ".git" / "config").is_file()
            written.append(files_with_the_login(tree))
            raise subprocess.TimeoutExpired(cmd, 600)
        return done

    monkeypatch.setattr(projects.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        projects.prepare(Project(name="proj", repo=f"http://alice:{TOKEN}@{host}/o/r.git"), tmp_path / "ws", "login05")
    assert written == [[]]
    assert not any((tmp_path / "ws").iterdir()) and not list(tmp_path.glob(".clone-*"))


def used_workspace(tmp_path: Path, address: str) -> Path:
    """A workspace as earlier versions left it, `address` with its login as `origin`, with an agent's work in it."""
    workspace = tmp_path / "ws"
    projects.prepare(Project(name="proj", repo=address), workspace, "login06")
    config(workspace, "remote.origin.url", address)
    config(workspace, "user.email", "alice@127.0.0.1")  # no address of a repository
    sh(workspace, "submodule", "--quiet", "add", "../r.git", "lib")  # git takes the login over from `origin`
    sh(workspace, "commit", "-qam", "agent work")
    sh(workspace, "branch", "side")
    sh(workspace, "remote", "add", "copy", address.replace("r.git", "other.git"))
    sh(workspace, "remote", "add", "own", "https://bob:his-0wn@example.com/x/y.git")
    sh(workspace, "remote", "add", "plain", "https://example.com/x/z.git")
    sh(workspace, "fetch", "-q", address)
    (workspace / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    (workspace / "new.txt").write_text("not committed\n", encoding="utf-8")
    return workspace


def work_in(workspace: Path) -> list[str]:
    return [sh(workspace, "for-each-ref", "refs/heads"), sh(workspace, "rev-parse", "HEAD"),
            sh(workspace, "branch", "--show-current"), sh(workspace, "status", "--porcelain"),
            sh(workspace, "ls-files", "--stage"), (workspace / "app.py").read_text(encoding="utf-8"),
            (workspace / "new.txt").read_text(encoding="utf-8"), config(workspace, "--get-regexp", "^(user|branch)[.]")]


@needs_host_git
@pytest.mark.parametrize("address_now, works", [
    ("http://alice:{token}@{host}/o/r.git", True),
    ("http://alice:an0ther@{host}/o/r.git", False),  # the project's login changed since
    ("http://{host}/o/r.git", False),                # its address has none any more
    ("http://127.0.0.1:1/moved/r.git", False),       # the repository moved
])
def test_an_existing_workspace_loses_the_login_and_keeps_its_work(tmp_path, host, address_now, works):
    workspace = used_workspace(tmp_path, f"http://alice:{TOKEN}@{host}/o/r.git")
    assert {".git/config", ".git/modules/lib/config"} <= set(files_with_the_login(workspace))
    before, mode = work_in(workspace), (workspace / ".git" / "config").stat().st_mode

    project = Project(name="proj", repo=address_now.format(token=TOKEN, host=host))
    assert (projects.refresh_origin(project, workspace) == "") is works
    config(workspace, "user.email", "agent@agent-harness.local")  # else found below
    assert files_with_the_login(workspace, "an0ther") == []
    config(workspace, "user.email", "alice@127.0.0.1")

    assert work_in(workspace) == before
    assert (workspace / ".git" / "config").stat().st_mode == mode
    assert sh(workspace, "remote").split() == ["copy", "origin", "own", "plain"]
    assert [config(workspace, f"remote.{name}.url") for name in ("origin", "copy", "own", "plain")] == [
        f"http://{host}/o/r.git", f"http://{host}/o/other.git",
        "https://bob:his-0wn@example.com/x/y.git",  # the agent's own remote, with a login that isn't the project's
        "https://example.com/x/z.git"]
    assert config(workspace, "submodule.lib.url") == f"http://{host}/o/r.git"
    assert config(workspace / "lib", "remote.origin.url") == f"http://{host}/o/r.git"


@needs_host_git
@pytest.mark.parametrize("login", ["alice:p#w;x@", 'alice:p"w\\x@', "t0ken@", "alice:p@w@"])
def test_the_login_goes_however_git_wrote_it(tmp_path, login):
    source = make_repo(tmp_path / "src")
    workspace = tmp_path / "ws"
    projects.prepare(Project(name="proj", repo=str(source)), workspace, "login07")
    address = f"https://{login}example.com/o/r.git"
    for key in ("remote.origin.url", "remote.origin.pushurl", "branch.main.remote", f"url.{address}.insteadOf"):
        config(workspace, key, address)
    config(workspace, "--add", "remote.origin.url", address + "2")
    assert projects.refresh_origin(Project(name="proj", repo=str(source)), workspace) == ""
    listed = config(workspace, "--list")
    assert login not in listed and login[:5] not in listed
    assert config(workspace, "--get-all", "remote.origin.url").split() == [
        "https://example.com/o/r.git", "https://example.com/o/r.git2"]


@needs_host_git
@pytest.mark.parametrize("address", ["https://example.com/o/r.git", "ssh://git@example.com/o/r.git",
                                     "git@example.com:o/r.git", "/srv/a@b/r.git"])
def test_an_address_without_a_login_stays_as_it_is(tmp_path, address):
    source = make_repo(tmp_path / "src")
    workspace = tmp_path / "ws"
    project = Project(name="proj", repo=str(source))
    projects.prepare(project, workspace, "login08")
    assert config(workspace, "remote.origin.url") == str(source)
    config(workspace, "remote.origin.url", address)
    saved = workspace / ".git" / "config"
    before = (saved.read_bytes(), saved.stat().st_ino)
    assert projects.refresh_origin(project, workspace) == ""
    assert (saved.read_bytes(), saved.stat().st_ino) == before


@needs_host_git
def test_a_lock_that_a_killed_git_left_does_not_keep_the_login(tmp_path, host, monkeypatch):
    address = f"http://alice:{TOKEN}@{host}/o/r.git"
    workspace = tmp_path / "ws"
    projects.prepare(Project(name="proj", repo=address), workspace, "login09")
    config(workspace, "remote.origin.url", address)
    (workspace / ".git" / "config.lock").write_bytes(b"")
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.05)
    assert projects.refresh_origin(Project(name="proj", repo=address), workspace) == ""
    assert files_with_the_login(workspace) == []


@needs_host_git
def test_a_config_that_is_a_link_is_not_written_through(tmp_path, host):
    address = f"http://alice:{TOKEN}@{host}/o/r.git"
    workspace = tmp_path / "ws"
    projects.prepare(Project(name="proj", repo=address), workspace, "login10")
    config(workspace, "remote.origin.url", address)
    outside = tmp_path / "outside"
    (workspace / ".git" / "config").rename(outside)
    (workspace / ".git" / "config").symlink_to(outside)
    before = outside.read_bytes()
    with pytest.raises(projects.GitError, match="config") as e:  # the run doesn't start with the login in reach
        projects.refresh_origin(Project(name="proj", repo=address), workspace)
    assert outside.read_bytes() == before and TOKEN not in str(e.value)


@needs_host_git
@pytest.mark.parametrize("project_stays", [True, False])
def test_the_next_run_of_a_session_starts_without_the_login(tmp_path, host, project_stays):
    address = f"http://alice:{TOKEN}@{host}/o/r.git"
    cfg = make_cfg(tmp_path)
    cfg.projects["proj"] = Project(name="proj", repo=address)
    seen: list[list[str]] = []

    def look(_messages):
        seen.append(files_with_the_login(workspace))
        return Completion(content="done")

    m = Manager(cfg, chat=Script([Completion(content="done"), look]))

    async def body():
        nonlocal workspace
        await m.start()
        try:
            sid = m.create("look around", project="proj")["id"]
            workspace = Path((await wait_status(m, sid, "done", "failed"))["workspace"])
            assert files_with_the_login(workspace) == []
            config(workspace, "remote.origin.url", address)  # as an earlier version left it
            if not project_stays:
                del cfg.projects["proj"]
            await m.send(sid, "go on")
            assert (await wait_status(m, sid, "done", "failed"))["status"] == "done"
        finally:
            await m.stop()

    workspace = tmp_path
    asyncio.run(body())
    assert seen == [[]]


@needs_host_git
def test_submodules_in_folders_and_in_submodules_lose_the_login(tmp_path):
    address = f"https://alice:{TOKEN}@example.com/o/r.git"
    workspace = tmp_path / "ws"
    project = Project(name="proj", repo=str(make_repo(tmp_path / "src")))
    projects.prepare(project, workspace, "login11")
    config(workspace, "remote.origin.url", address)
    modules = workspace / ".git" / "modules"
    for path in ("libs/a", "libs/a/modules/inner"):
        subprocess.run(["git", "init", "-q", "--bare", str(modules / path)], check=True)
        config(modules / path, "remote.origin.url", address)
    (modules / "a-file").write_bytes(b"")
    assert projects.refresh_origin(project, workspace) == ""
    assert files_with_the_login(workspace) == []


@needs_host_git
def test_a_run_does_not_start_when_a_submodule_can_not_be_checked(tmp_path):
    workspace = tmp_path / "ws"
    project = Project(name="proj", repo=str(make_repo(tmp_path / "src")))
    projects.prepare(project, workspace, "login12")
    (workspace / ".git" / "modules").mkdir()
    (workspace / ".git" / "modules" / "lib").symlink_to(tmp_path)
    assert projects.refresh_origin(project, workspace) == ""  # no login anywhere: nothing to look for
    config(workspace, "remote.origin.url", f"https://alice:{TOKEN}@example.com/o/r.git")
    with pytest.raises(projects.GitError, match="could not take the repository's login out") as e:
        projects.refresh_origin(project, workspace)
    assert "modules/lib" in str(e.value) and TOKEN not in str(e.value)


@needs_host_git
def test_a_login_written_in_pieces_stops_the_run(tmp_path):
    """Nobody but a hand edit writes it like this; git reads it as the address with the login."""
    workspace = tmp_path / "ws"
    project = Project(name="proj", repo=str(make_repo(tmp_path / "src")))
    projects.prepare(project, workspace, "login13")
    saved = workspace / ".git" / "config"
    saved.write_text(saved.read_text(encoding="utf-8").replace(
        project.repo, f'https://alice:"{TOKEN}"@example.com/o/r.git'), encoding="utf-8")
    with pytest.raises(projects.GitError, match="origin still holds one"):
        projects.refresh_origin(project, workspace)


@needs_host_git
def test_a_workspace_without_a_repository_is_reported(tmp_path):
    (tmp_path / "ws").mkdir()
    project = Project(name="proj", repo=f"https://alice:{TOKEN}@example.com/o/r.git")
    assert "'ws' is not a git repository. Ask the agent" in projects.refresh_origin(project, tmp_path / "ws")


# ---------------------------------------------------------------- what an agent can leave in the way of the clean-up

ADDRESS = f"https://alice:{TOKEN}@example.com/o/r.git"


@pytest.fixture
def workspace(tmp_path) -> Path:
    """A workspace of the login-free project `tmp_path / "src"`; a test puts an old login into it."""
    projects.prepare(local_project(tmp_path), tmp_path / "ws", "login20")
    return tmp_path / "ws"


def local_project(tmp_path: Path) -> Project:
    source = tmp_path / "src"
    return Project(name="proj", repo=str(source if source.exists() else make_repo(source)))


def refused_ref_name(git_dir: Path, address: str) -> None:
    """A ref name with an address in it, placed so that a cut after 100 characters falls inside the login."""
    start = "refs/remotes/"
    name = f"{start}{'x' * (99 - len(start) - address.index(TOKEN) - 6)}/{address}"
    assert name[:100].endswith(TOKEN[:6])
    (git_dir / "packed-refs").write_text(f"{'a' * 40} {name}\n", encoding="utf-8")


def refused_head(git_dir: Path, address: str) -> None:
    (git_dir / "HEAD").write_text(f"ref: {address}\n", encoding="utf-8")


def refused_link(git_dir: Path, _address: str) -> None:
    (git_dir / "objects" / "extra").symlink_to(git_dir.parent)


def refused_link_among_refs(git_dir: Path, address: str) -> None:
    link = git_dir / "refs" / "remotes" / address.removesuffix("/o/r.git")  # in a path: `http:/alice:...@host`
    link.parent.mkdir(parents=True)
    link.symlink_to(git_dir / "HEAD")


@needs_host_git
@pytest.mark.parametrize("refuse", [refused_ref_name, refused_head, refused_link, refused_link_among_refs])
def test_a_workspace_that_host_git_refuses_still_loses_the_login_and_shows_it_nowhere(
        tmp_path, host, caplog, refuse):
    address = f"http://alice:{TOKEN}@{host}/o/r.git"
    cfg = make_cfg(tmp_path)
    cfg.projects["proj"] = Project(name="proj", repo=address)
    m = Manager(cfg, chat=Script([Completion(content="done"), Completion(content="done")]))

    async def body():
        await m.start()
        try:
            sid = m.create("look around", project="proj")["id"]
            workspace = Path((await wait_status(m, sid, "done", "failed"))["workspace"])
            config(workspace, "remote.origin.url", address)  # as an earlier version left it
            add_module(workspace)
            config(workspace / ".git/modules/lib", "remote.origin.url", address)
            refuse(workspace / ".git", address)
            await m.send(sid, "go on")
            s = await wait_status(m, sid, "done", "failed")
            return workspace, events(m, sid, "error"), json.dumps([m.db.sessions.events(sid), s, m.summary(s)], default=str)
        finally:
            await m.stop()

    workspace, errors, told = asyncio.run(body())
    assert "refusing" in errors[0]["message"]
    for config_file in (".git/config", ".git/modules/lib/config"):
        assert TOKEN not in (workspace / config_file).read_text(encoding="utf-8")
    written = "".join(path.read_text(encoding="utf-8") for path in cfg.data_dir.rglob("*.md"))
    assert TOKEN[:6] not in told + caplog.text + written


def test_a_refused_ref_name_is_shown_without_a_login():
    for name in (ADDRESS, f"a/{ADDRESS}", f"alice:{TOKEN}@example.com/x", f"a/alice:p@{TOKEN}@example.com"):
        with pytest.raises(projects.GitError, match="refusing git branch name .*example.com") as e:
            projects.branch_ref(name)
        assert TOKEN not in str(e.value) and "alice" not in str(e.value)
    with pytest.raises(projects.GitError, match=r"'a@\{b'"):
        projects.branch_ref("a@{b")


def add_module(workspace: Path, name: str = "lib") -> Path:
    module = workspace / ".git" / "modules" / name
    subprocess.run(["git", "init", "-q", "--bare", str(module)], check=True)
    config(module, "remote.origin.url", ADDRESS)
    return module


@needs_host_git
@pytest.mark.parametrize("folder, mode", [(".git/modules/lib", 0o555), (".git", 0)], ids=["submodule", "git-dir"])
def test_a_session_whose_git_files_belong_to_the_container_user_goes_on(tmp_path, host, monkeypatch, caplog, folder,
                                                                        mode):
    """The sandbox runs as root, so a submodule the agent added is root's. Stands in for it here: a folder without
    permission, which only the hand-back container (a fake `docker`) can change."""
    cfg = make_cfg(tmp_path)
    cfg.projects["proj"] = Project(name="proj", repo=f"http://alice:{TOKEN}@{host}/o/r.git")
    m = Manager(cfg, chat=Script([Completion(content="done")]))
    real_chmod, docker, up = os.chmod, [], []

    def chmod(path, *args, **kwargs):
        if isinstance(path, int) and stat.S_ISDIR(os.fstat(path).st_mode):
            raise PermissionError(1, "Operation not permitted")
        real_chmod(path, *args, **kwargs)

    def run_docker(args, _timeout):
        if args[0] == "run":
            docker.append(args)
            if up:
                real_chmod(barred, 0o755)
        return subprocess.CompletedProcess(args, 0 if up else 1, "", "docker is down")

    async def body():
        nonlocal barred
        await m.start()
        try:
            sid = m.create("look around", project="proj")["id"]
            workspace = Path((await wait_status(m, sid, "done", "failed"))["workspace"])
            add_module(workspace)
            barred = workspace / folder
            barred.chmod(mode)
            monkeypatch.setattr(os, "chmod", chmod)
            monkeypatch.setattr(maintenance, "_daemon_ids", lambda: (os.getuid() + 1, 7))
            monkeypatch.setattr(maintenance, "_docker", run_docker)
            for status in ("failed", "done"):
                await m.send(sid, "go on")
                s = await wait_status(m, sid, "done", "failed")
                assert s["status"] == status
                if status == "failed":  # it says what to do, and the next try finds everything as it was
                    assert "whether Docker is up" in s["stop_reason"] and "send a message to try again" in s["stop_reason"]
                    assert "docker is down" in caplog.text and "docker is down" not in s["stop_reason"]
                    assert TOKEN not in s["stop_reason"]
                    up.append(True)
            assert files_with_the_login(workspace) == []
            # The mount is the workspace, which the agent can't swap for a link; only its `.git` changes owner.
            assert f"type=bind,source={workspace.resolve()},target=/w" in docker[-1]
            assert docker[-1][-4:] == ["chown", "-R", f"{os.getuid() + 1}:7", "/w/.git"] and len(docker) == 2
        finally:
            await m.stop()

    barred = tmp_path
    asyncio.run(body())


@needs_host_git
def test_a_folder_without_write_permission_does_not_keep_the_login(tmp_path, workspace):
    add_module(workspace).chmod(0o555)
    config(workspace, "remote.origin.url", ADDRESS)
    assert projects.refresh_origin(local_project(tmp_path), workspace) == ""
    assert files_with_the_login(workspace) == []


def refused(tmp_path: Path, workspace: Path, reason: str, repo: str = "", advice: str = "start a new session") -> None:
    project = Project(name="proj", repo=repo) if repo else local_project(tmp_path)
    with pytest.raises(projects.GitError, match=reason) as e:
        projects.refresh_origin(project, workspace)
    assert advice in str(e.value) and TOKEN not in str(e.value)


@needs_host_git
def test_many_addresses_with_one_login_are_cleaned_and_many_logins_are_refused(tmp_path, workspace):
    saved = workspace / ".git" / "config"
    before = saved.read_text(encoding="utf-8")
    saved.write_text(before + '[remote "origin"]\n' + "".join(f"\turl = {ADDRESS}{n}\n" for n in range(4000)),
                     encoding="utf-8")
    assert projects.refresh_origin(local_project(tmp_path), workspace) == ""
    assert files_with_the_login(workspace) == []
    saved.write_text(before + '[remote "origin"]\n' + "".join(
        f"\turl = https://u{n}:{TOKEN}@example.com/r\n" for n in range(4000)), encoding="utf-8")
    refused(tmp_path, workspace, "different logins")


@needs_host_git
def test_the_clean_up_has_a_time_limit(tmp_path, workspace, monkeypatch):
    add_module(workspace)
    config(workspace, "remote.origin.url", ADDRESS)
    monkeypatch.setattr(projects, "_LOGIN_SECONDS", 0, raising=False)
    refused(tmp_path, workspace, "took longer", advice="send a message to go on")


@needs_host_git
@pytest.mark.parametrize("where", ["", "modules/lib"])
def test_a_huge_config_is_refused(tmp_path, workspace, where):
    add_module(workspace)
    config(workspace, "remote.origin.url", ADDRESS)
    os.truncate(workspace / ".git" / where / "config", 2 * 2**20)  # sparse: it takes no space on disk
    refused(tmp_path, workspace, f"'{Path('.git', where).name}/config' is larger than")


@needs_host_git
def test_a_linked_modules_folder_is_refused(tmp_path, workspace):
    add_module(workspace)
    config(workspace, "remote.origin.url", ADDRESS)
    (workspace / ".git" / "modules").rename(workspace / "elsewhere")
    (workspace / ".git" / "modules").symlink_to(workspace / "elsewhere")
    refused(tmp_path, workspace, "modules")


@needs_host_git
def test_a_config_that_git_can_not_read_is_not_taken_for_clean(tmp_path, workspace):
    saved = workspace / ".git" / "config"
    broken = "[bro ken\n" + saved.read_text(encoding="utf-8")
    saved.write_text(broken, encoding="utf-8")
    projects.drop_login(workspace)  # no login in it: the run starts, and the agent can repair it
    assert saved.read_text(encoding="utf-8") == broken
    saved.write_text(broken + f"\turl = {ADDRESS}\n", encoding="utf-8")
    refused(tmp_path, workspace, "git can't read")
    projects.drop_login(workspace, ADDRESS)  # the project's own login is known without git
    assert files_with_the_login(workspace) == []


@needs_host_git
@pytest.mark.parametrize("project_address", ["", ADDRESS])
def test_an_empty_user_name_does_not_stop_the_run(workspace, project_address):
    config(workspace, "remote.origin.url", "https://@example.com/o/r.git")
    projects.drop_login(workspace, project_address)
    assert config(workspace, "remote.origin.url") == "https://example.com/o/r.git"


@needs_host_git
def test_many_leftover_locks_are_waited_for_once(tmp_path, workspace, monkeypatch):
    config(workspace, "remote.origin.url", ADDRESS)
    for number in range(12):
        (add_module(workspace, f"lib{number}") / "config.lock").write_bytes(b"")
    slept, real = [], projects._sleep
    monkeypatch.setattr(projects, "_sleep", lambda seconds: (slept.append(seconds), real(seconds)))
    monkeypatch.setattr(projects, "_REF_LOCK_WAIT", 0.3)
    assert projects.refresh_origin(local_project(tmp_path), workspace) == ""
    assert files_with_the_login(workspace) == []
    assert 0 < sum(slept) <= 0.6  # not 12 times 0.3


@needs_host_git
def test_an_address_inside_an_address_loses_its_login(tmp_path, workspace):
    config(workspace, "remote.origin.url", f"https://proxy.example/{ADDRESS}")
    assert projects.refresh_origin(local_project(tmp_path), workspace) == ""
    assert config(workspace, "remote.origin.url") == "https://proxy.example/https://example.com/o/r.git"


@needs_host_git
def test_folders_nested_too_deep_are_refused(tmp_path, workspace):
    config(workspace, "remote.origin.url", ADDRESS)
    (workspace / ".git" / "modules" / "/".join("d" * 100)).mkdir(parents=True)
    refused(tmp_path, workspace, "nested")


@needs_host_git
def test_an_ssh_user_name_stays(tmp_path, host, monkeypatch):
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")  # should the rule below not match, nothing connects
    address = "ssh://alice@example.com/o/r.git"
    (tmp_path / "gitconfig").write_text(
        f'[url "{(tmp_path / "www").as_posix()}/"]\n\tinsteadOf = ssh://alice@example.com/\n', encoding="utf-8")
    project = Project(name="proj", repo=address)
    projects.prepare(project, tmp_path / "ws", "login21")
    config(tmp_path / "ws", "remote.web.url", f"http://alice:{TOKEN}@example.com/o/r.git")
    assert config(tmp_path / "ws", "remote.origin.url") == address
    projects.drop_login(tmp_path / "ws", f"http://alice:{TOKEN}@example.com/o/r.git")
    assert config(tmp_path / "ws", "remote.origin.url") == address
    assert config(tmp_path / "ws", "remote.web.url") == "http://example.com/o/r.git"


@needs_host_git
def test_a_link_is_not_followed_when_the_config_is_read(tmp_path, workspace):
    """The file behind it holds no login, so only the refusal to follow the link can stop this."""
    outside = tmp_path / "outside"
    (workspace / ".git" / "config").rename(outside)
    (workspace / ".git" / "config").symlink_to(outside)
    refused(tmp_path, workspace, "config", repo=ADDRESS)


@needs_host_git
def test_a_user_name_alone_goes_only_from_its_own_host(tmp_path, workspace):
    config(workspace, "remote.origin.url", ADDRESS)
    for name, url in (("same", "https://alice@example.com/x"), ("other", "https://alice@other.example/x"),
                      ("longer", "https://alice@example.com.other.example/x"), ("port", "https://alice@example.com:8443/x")):
        config(workspace, f"remote.{name}.url", url)
    assert projects.refresh_origin(local_project(tmp_path), workspace) == ""
    assert [config(workspace, f"remote.{name}.url") for name in ("same", "other", "longer", "port")] == [
        "https://example.com/x", "https://alice@other.example/x", "https://alice@example.com.other.example/x",
        "https://alice@example.com:8443/x"]
