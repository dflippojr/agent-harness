"""A hosted CLI that ends right after its start: the error has its exit code and what it wrote to stderr, whether the
harness was reading from it or writing to it. Each test holds the moment it is about."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time

import pytest

from harness import cli_backends
from harness.backends.claude import ClaudeSession
from harness.backends.codex import CodexSession
from harness.cli_backends import CliBackendError
from harness.config import BackendConfig, SandboxConfig
from waits import scaled

SAID = "the login is not valid any more"
# `go()` waits for the test's file; `end()` says why and exits with code 3.
PRELUDE = f"""
import os, subprocess, sys, time
def go():
    until = time.monotonic() + 120
    while not os.path.exists(sys.argv[1]) and time.monotonic() < until:
        time.sleep(0.01)
def end():
    sys.stderr.write({SAID!r} + "\\n")
    sys.stderr.flush()
    os._exit(3)
"""


class Stdin:
    """The CLI's stdin; calls `refused` when it doesn't take a write."""

    def __init__(self, real, refused):
        self.real, self.refused = real, refused

    def write(self, text: str) -> None:
        try:
            self.real.write(text)
            self.real.flush()
        except OSError:
            self.refused()
            raise

    def flush(self) -> None:
        pass


@pytest.fixture(autouse=True)
def slow_computer(monkeypatch):
    """The limits only stop a hang here, except in the tests that are about them."""
    for limit in ("EXIT_SECONDS", "STDERR_SECONDS"):
        monkeypatch.setattr(cli_backends, limit, scaled(30), raising=False)


@pytest.fixture(params=[ClaudeSession, CodexSession])
def cli(request, tmp_path):
    """Starts a CLI of this code, which gets the path of the file `go` waits for."""
    made = []

    def start(code: str, refused=lambda: None):
        def popen(command, **kwargs):
            process = subprocess.Popen(command, **kwargs)
            process.stdin = Stdin(process.stdin, refused)
            return process
        session = request.param(
            session_id="s1", workspace=tmp_path, backend=BackendConfig(enabled=True, model="m"), sandbox=SandboxConfig(),
            system_prompt="", popen=popen, command=[sys.executable, "-c", PRELUDE + code, str(tmp_path / "go")])
        made.append(session)
        return session
    yield start
    (tmp_path / "go").touch()
    for session in made:
        if session.process is not None:
            session.process.kill()
            session.process.wait(scaled(30))


def run(session, body) -> None:
    async def whole() -> None:
        try:
            await session.start()
            await body()
        finally:
            await session.stop()
    asyncio.run(whole())


def said_why(session, error) -> None:
    assert str(error.value) == f"{session.label} exited with code 3: {SAID}"


async def ready(session) -> None:
    assert await session._read(scaled(30)) == {"ready": True}


def test_a_cli_that_is_gone_before_the_write(cli):
    session = cli("end()")

    async def body():
        await asyncio.to_thread(session.process.wait, scaled(30))
        with pytest.raises(CliBackendError) as error:
            await session.send({"type": "user"})
        said_why(session, error)
    run(session, body)


def test_a_cli_that_goes_during_the_write(cli, tmp_path):
    """Its end of the pipe is closed, and it ends only after the write has failed."""
    session = cli("os.close(0); print('{\"ready\": true}', flush=True); go(); end()", (tmp_path / "go").touch)

    async def body():
        await ready(session)
        with pytest.raises(CliBackendError) as error:
            await session.send({"type": "user"})
        said_why(session, error)
    run(session, body)


def test_a_cli_that_closes_its_output_before_it_ends(cli, tmp_path):
    session = cli("os.close(1); go(); end()")

    async def body():
        asyncio.get_running_loop().call_later(0.3, (tmp_path / "go").touch)
        with pytest.raises(CliBackendError) as error:
            await session.receive()
        said_why(session, error)
    run(session, body)


def test_a_cli_that_is_alive_and_refuses_the_write(cli, monkeypatch):
    monkeypatch.setattr(cli_backends, "EXIT_SECONDS", 0.2, raising=False)
    session = cli("os.close(0); print('{\"ready\": true}', flush=True); go()")

    async def body():
        await ready(session)
        with pytest.raises(CliBackendError, match=f"^could not write to {session.label}: "):
            await session.send({"type": "user"})
        assert session.process.poll() is None
    run(session, body)


@pytest.mark.parametrize("writes", [True, False])
def test_a_child_that_keeps_stderr_open_does_not_hold_the_error_up(cli, monkeypatch, writes):
    monkeypatch.setattr(cli_backends, "STDERR_SECONDS", 0.5, raising=False)
    child = "subprocess.Popen([sys.executable, '-c', sys.orig_argv[2].split('#')[0] + 'go()', sys.argv[1]]," \
            " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)"
    session = cli(f"#\n{child}\nend()")

    async def body():
        await asyncio.to_thread(session.process.wait, scaled(30))
        started = time.monotonic()
        with pytest.raises(CliBackendError) as error:
            await (session.send({"type": "user"}) if writes else session.receive())
        assert time.monotonic() - started < scaled(10)
        said_why(session, error)
        assert session._threads[1].is_alive()       # the child still has the pipe
    run(session, body)


def test_a_cli_that_was_never_started(cli):
    session = cli("end()")
    with pytest.raises(CliBackendError, match=f"^{session.label} is not running$"):
        asyncio.run(session.send({"type": "user"}))
