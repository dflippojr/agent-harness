"""A login in a repository address is used for the clone, and shown nowhere: not in events, errors or logs."""

from __future__ import annotations

import asyncio
import base64
import functools
import http.server
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import projects
from harness.config import Project, RunnerConfig
from harness.llm import Completion
from harness.manager import Manager
from harness.runner_contract import RunnerError
from harness_modules.runners.service import RunnerHub

from host_git import needs_host_git
from test_daemon import Script, events, make_cfg, wait_status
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
    assert f"http://{host}/o/r.git" in ran.session["stop_reason"]
    for text in (ran.told, caplog.text):
        assert TOKEN not in text and "alice" not in text


@needs_host_git
def test_fetch_and_push_do_not_show_the_login(tmp_path, host):
    workspace = tmp_path / "ws"
    good = Project(name="proj", repo=f"http://alice:{TOKEN}@{host}/o/r.git")
    branch = projects.prepare(good, workspace, "login01")["branch"]
    assert projects.refresh_origin(good, workspace) == ""

    refused = Project(name="proj", repo=f"http://wrong-t0ken@{host}/o/r.git")
    message = projects.refresh_origin(refused, workspace)
    assert host in message and "wrong-t0ken" not in message
    with pytest.raises(projects.GitError, match="push failed") as e:
        projects.push(refused, workspace, branch)
    assert host in str(e.value) and "wrong-t0ken" not in str(e.value)

    # A push that works, over a local path that git takes for the address.
    (tmp_path / "gitconfig").write_text(
        f'[url "{(tmp_path / "www").as_posix()}/"]\n\tinsteadOf = http://alice:{TOKEN}@{host}/\n', encoding="utf-8")
    assert projects.push(good, workspace, branch) == f"pushed {branch} to http://{host}/o/r.git"
    assert sh(tmp_path / "www" / "o" / "r.git", "rev-parse", branch) == projects.head(workspace)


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
    # no login: unchanged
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
    # an address that git's own settings put in place of the project's
    ("https://example.com/o/r", "could not read Password for 'https://t0ken@example.com': no", None),
    ("/srv/r", "fatal: mail a@b.example, see https://example.com/x@y",
     "fatal: mail a@b.example, see https://example.com/x@y"),
])
def test_git_output_is_shown_without_the_login(address, text, shown):
    assert projects.without_login(text, address) == (shown or "could not read Password for 'https://example.com': no")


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
