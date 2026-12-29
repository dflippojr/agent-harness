"""When a hosted CLI's login is free for the next run: once that CLI has ended, whichever way its run ends.

One end user's sessions share one login (`credential_sources.KeyedLocks`). These tests run the real Claude transport
on an engine of their own (`Engine`): `docker run` starts a fake CLI as its client, and the container runs until
`docker rm -f` removes it, whatever happened to the client. No test here calls Docker."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import backend_state, cli_backends, credential_sources, hosted_runs, mcp_server
from harness.backends.claude import ClaudeSession
from harness.backends.cursor import CursorSession
from harness.backends.print_mode import PrintModeSession
from harness.config import BackendConfig, SandboxConfig
from harness.manager import Manager
from test_daemon import make_cfg, wait_status
from test_phase8 import FAKE_CLAUDE
from waits import LOOKS_NO_MORE, scaled

FAILED = "Error response from daemon: could not kill container: tried to kill container, but did not receive an exit event"
IN_PROGRESS = "Error response from daemon: removal of container {name} is already in progress"
QUIET = 0.4     # long enough for a run that may start to start


class Engine:
    """A container engine for the hosted CLIs. `overlaps` lists each start beside a running CLI on the same login."""

    def __init__(self, script: Path, state: Path):
        self.script, self.state = script, state
        self.modes: list[str] = []             # what each `docker run` starts, in order
        self.states: dict[str, str] = {}       # container -> its status
        self.started: list[str] = []
        self.overlaps: list[tuple[str, list[str]]] = []
        self.logins: dict[str, str] = {}       # container -> the login it uses
        self.calls: list[list[str]] = []
        self.rm_answer = ""                    # what `docker rm -f` fails with, once set
        self.kill_works = False
        self.free = asyncio.Event()            # `docker rm -f` of an existing container waits for this
        self.free.set()

    def running(self) -> list[str]:
        return [name for name, state in self.states.items() if state == "running"]

    def popen(self, command, **kwargs):
        assert command[:2] == ["docker", "run"]
        name = command[command.index("--name") + 1]
        login = next((arg for arg in command if "harness-eu-" in arg), name)    # the owner's has no lock
        beside = [other for other in self.running() if self.logins[other] == login]
        if beside:
            self.overlaps.append((name, beside))
        self.started.append(name)
        self.states[name], self.logins[name] = "running", login
        mode = self.modes.pop(0)
        client = ([sys.executable, "-c", {"dies": "raise SystemExit(3)", "silent": "import time; time.sleep(60)"}[mode]]
                  if mode in ("dies", "silent") else [sys.executable, "-u", str(self.script), mode, str(self.state)])
        return subprocess.Popen(client, **kwargs)

    async def run_cmd(self, command, timeout=60, **_kwargs):
        self.calls.append(command)
        name = command[-1]
        missing = (1, "", f"Error response from daemon: No such container: {name}\n")
        if name not in self.states:
            return missing
        if command[:3] == ["docker", "rm", "-f"]:
            await self.free.wait()
            if self.rm_answer:
                return 1, "", self.rm_answer.format(name=name) + "\n"
            self.states.pop(name, None)
            return 0, name + "\n", ""
        if command[:2] == ["docker", "kill"]:
            if not self.kill_works:
                return 1, "", FAILED + "\n"
            self.states[name] = "exited"
            return 0, name + "\n", ""
        assert command[:3] == ["docker", "container", "inspect"], command
        return 0, self.states[name] + "\n", ""

    def removing(self, name: str) -> bool:
        return self.calls.count(["docker", "rm", "-f", name]) > 1   # the first is the one before the start


class Runs:
    """A Manager on an `Engine`, for the sessions of one App."""

    def __init__(self, tmp_path, monkeypatch, *modes: str, slots: int = 3):
        script = tmp_path / "fake_claude.py"
        script.write_text(FAKE_CLAUDE, encoding="utf-8")
        cfg = make_cfg(tmp_path)
        cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", max_sessions=slots, mcp=False)
        self.slots = slots
        self.engine = Engine(script, tmp_path / "state.jsonl")
        self.engine.modes = list(modes)
        monkeypatch.setattr(cli_backends, "run_cmd", self.engine.run_cmd)
        monkeypatch.setattr(backend_state, "_probe_subscription", lambda *_a, **_k: True)
        self.m = Manager(cfg)
        self.m.runner.cli_factory = lambda **kwargs: ClaudeSession(**kwargs, popen=self.engine.popen)
        app = self.m.db.credentials.create_api_key("planner", "sessions", kind="app")[0]["id"]
        self.app = self.m.db.credentials.get_api_key(app)

    async def __aenter__(self) -> Runs:
        return self

    async def __aexit__(self, *_exc) -> None:
        """Whatever a test found, its CLIs can end now."""
        self.engine.rm_answer = ""
        self.engine.free.set()
        await self.m.stop()

    def create(self, prompt: str, end_user: str = "dana") -> str:
        return self.m.create(prompt, backend="claude", app=self.app, end_user=end_user)["id"]

    def session(self, sid: str) -> dict:
        return self.m.db.sessions.get_session(sid)

    @staticmethod
    def container(sid: str) -> str:
        return f"harness-{sid}-claude"

    async def working(self, sid: str) -> None:
        """Until the CLI of `sid` has taken its prompt."""
        await until(lambda: self.session(sid)["run"].get("backend_session_id"))

    async def second_waits(self, first: str) -> str:
        """A second session for the same login, while the CLI of `first` runs."""
        second = self.create("two")
        await asyncio.sleep(QUIET / 2)
        assert self.engine.started == [self.container(first)]
        return second

    async def second_starts_once_removed(self, first: str, second: str) -> None:
        """The container of `first` is about to be removed: `second` starts only after it is gone, and finishes."""
        await until(lambda: self.engine.removing(self.container(first)))
        await asyncio.sleep(QUIET)
        assert self.engine.started == [self.container(first)] and self.engine.overlaps == []
        assert self.session(second)["status"] == "queued"
        self.engine.free.set()
        assert (await wait_status(self.m, second, "done", "failed"))["status"] == "done"
        assert self.engine.started == [self.container(first), self.container(second)] and self.engine.overlaps == []

    async def all_given_back(self) -> None:
        await asyncio.gather(*self.m.tasks.values(), return_exceptions=True)
        runner = self.m.runner
        assert runner._backend_slots["claude"]._value == self.slots and not runner._held_slots
        assert not runner._cli_sessions and not runner._cli_turns and not runner.admitted
        assert runner._locks._locks == {}


async def until(true, seconds: float = 10) -> None:
    """At scale 4 still less than what would end a wait here without its event: the stop of a relay (45 s) and the end
    of a CLI that was not stopped (60 s). The next try to stop a CLI is put off (`no_later_try`)."""
    async with asyncio.timeout(scaled(seconds)):
        while not true():
            await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def no_later_try(monkeypatch):
    """A stop that failed is tried again after 15 s: that must not end a wait for the first one."""
    monkeypatch.setattr(hosted_runs, "CLI_STOP_RETRY_SECONDS", LOOKS_NO_MORE)


@pytest.fixture
def short_limits(monkeypatch, no_later_try):
    monkeypatch.setattr(hosted_runs, "CLI_STOP_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(hosted_runs, "CLI_STOP_RETRY_SECONDS", 0.05, raising=False)


# --- each way a run ends, with a second run waiting for the login ----------------------------------------------------

@pytest.mark.parametrize("mode", ["cancel", "silent", "ask"])
def test_after_a_cancel_the_next_run_starts_once_the_cli_has_ended(tmp_path, monkeypatch, mode):
    """Cancelled while the CLI works, while it starts, and while the run waits on a person."""
    async def body():
        async with Runs(tmp_path, monkeypatch, mode, "echo") as runs:
            first = runs.create("one")
            if mode == "silent":
                await until(lambda: runs.engine.started)
            elif mode == "ask":
                await wait_status(runs.m, first, "waiting_approval")
            else:
                await runs.working(first)
            second = await runs.second_waits(first)
            runs.engine.free.clear()
            cancelling = asyncio.create_task(runs.m.cancel(first))
            await runs.second_starts_once_removed(first, second)
            assert (await cancelling)["status"] == "cancelled"
            await runs.all_given_back()
    asyncio.run(body())


def test_a_second_cancel_does_not_cut_the_stop_short(tmp_path, monkeypatch):
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo") as runs:
            first = runs.create("one")
            await runs.working(first)
            second = await runs.second_waits(first)
            runs.engine.free.clear()
            cancelling = asyncio.create_task(runs.m.cancel(first))
            await until(lambda: runs.engine.removing(runs.container(first)))
            runs.m.tasks[first].cancel()
            await runs.second_starts_once_removed(first, second)
            assert (await cancelling)["status"] == "cancelled"
            await runs.all_given_back()
    asyncio.run(body())


@pytest.mark.parametrize("mode", ["cancel", "dies"])
def test_after_a_cli_that_died_or_failed_to_start_the_next_run_starts_once_its_container_is_gone(
        tmp_path, monkeypatch, mode):
    """The `docker run` client ended by itself; its container still runs."""
    async def body():
        async with Runs(tmp_path, monkeypatch, mode, "echo") as runs:
            if mode == "dies":
                runs.engine.free.clear()    # it fails at once: the second is created while the first is being stopped
            first = runs.create("one")
            if mode == "dies":
                await until(lambda: runs.engine.started)
                second = runs.create("two")
            else:
                await runs.working(first)
                second = await runs.second_waits(first)
                runs.engine.free.clear()
                runs.m.runner._cli_sessions[first].process.kill()
            await runs.second_starts_once_removed(first, second)
            failure = (await wait_status(runs.m, first, "failed"))["run"]["failure"]
            assert failure["code"] == "provider_unavailable" and "exited with code" in failure["message"]
            await runs.all_given_back()
    asyncio.run(body())


def test_at_a_usage_limit_the_next_run_starts_once_the_cli_has_ended(tmp_path, monkeypatch):
    async def body():
        async with Runs(tmp_path, monkeypatch, "limit", "echo") as runs:
            runs.engine.free.clear()
            first = runs.create("one")
            await until(lambda: runs.engine.started)
            second = runs.create("two")
            await runs.second_starts_once_removed(first, second)
            await wait_status(runs.m, first, "waiting_limit")
            await runs.m.cancel(first)
            await runs.all_given_back()
    asyncio.run(body())


def test_at_a_normal_end_the_next_run_starts_once_the_cli_has_ended(tmp_path, monkeypatch):
    async def body():
        async with Runs(tmp_path, monkeypatch, "echo", "echo") as runs:
            runs.engine.free.clear()
            first = runs.create("one")
            await until(lambda: runs.engine.started)
            second = runs.create("two")
            await runs.second_starts_once_removed(first, second)
            assert (await wait_status(runs.m, first, "done"))["answer"] == "one"
            await runs.all_given_back()
    asyncio.run(body())


def test_a_shutdown_waits_for_the_cli_and_starts_no_other(tmp_path, monkeypatch):
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo") as runs:
            first = runs.create("one")
            await runs.working(first)
            second = await runs.second_waits(first)
            runs.engine.free.clear()
            stopping = asyncio.create_task(runs.m.stop())
            await until(lambda: runs.engine.removing(runs.container(first)))
            await asyncio.sleep(QUIET)
            assert not stopping.done()
            runs.engine.free.set()
            await stopping
            assert runs.engine.started == [runs.container(first)] and runs.engine.states == {}
            assert runs.session(first)["status"] == "running" and runs.session(second)["status"] == "queued"
            await runs.all_given_back()
    asyncio.run(body())


# --- a CLI that can't be stopped -------------------------------------------------------------------------------------

async def _refused(runs: Runs, sid: str, first: str) -> None:
    session = await wait_status(runs.m, sid, "failed", timeout=10)
    failure = session["run"]["failure"]
    assert failure["code"] == "provider_unavailable" and failure["retryable"] is True
    assert first in failure["message"] and "sign-in is still in use" in failure["message"]
    assert "try again" in failure["message"]
    assert runs.container(sid) not in runs.engine.started


def test_a_stop_that_hangs_keeps_the_login_until_the_cli_has_ended(tmp_path, monkeypatch, short_limits):
    """The waiting run and a new one are refused with the reason, others run, and the login comes free by itself."""
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo", "echo", slots=1) as runs:
            first = runs.create("one")
            await runs.working(first)
            second = await runs.second_waits(first)
            runs.engine.free.clear()
            ended, _ = await asyncio.wait({asyncio.create_task(runs.m.cancel(first))}, timeout=10)
            assert [t.result()["status"] for t in ended] == ["cancelled"]
            await _refused(runs, second, first)
            await _refused(runs, runs.create("three"), first)
            await runs.all_given_back()
            other = runs.create("four", end_user="erin")
            assert (await wait_status(runs.m, other, "done", "failed"))["status"] == "done"
            runs.engine.free.set()
            await until(lambda: runs.container(first) not in runs.engine.states)
            await until(lambda: not runs.m.runner._locks._kept)
            last = runs.create("five")
            assert (await wait_status(runs.m, last, "done", "failed"))["status"] == "done"
            assert runs.engine.overlaps == []
            await runs.all_given_back()
            await until(lambda: not runs.m.runner._locks._kept)
    asyncio.run(body())


@pytest.mark.parametrize("mode", ["cancel", "echo"])
def test_a_container_that_cannot_be_removed_keeps_the_login_until_it_is_gone(
        tmp_path, monkeypatch, short_limits, caplog, mode):
    """Also at a normal end. What Docker said is logged; a container removed by hand frees the login."""
    async def body():
        async with Runs(tmp_path, monkeypatch, mode, "echo") as runs:
            runs.engine.rm_answer = FAILED
            first = runs.create("one")
            if mode == "cancel":
                await runs.working(first)
                await runs.m.cancel(first)
            assert (await wait_status(runs.m, first, "done", "cancelled"))["stop_reason"] != "internal_error"
            await _refused(runs, runs.create("two"), first)
            assert any(runs.container(first) in r.getMessage() and "did not receive an exit event" in r.getMessage()
                       for r in caplog.records if r.levelno == logging.WARNING)
            await runs.all_given_back()
            del runs.engine.states[runs.container(first)]
            await until(lambda: not runs.m.runner._locks._kept)     # Docker's answers are the same as before
            runs.engine.rm_answer = ""
            last = runs.create("three")
            assert (await wait_status(runs.m, last, "done", "failed"))["status"] == "done"
            assert runs.engine.overlaps == []
            await runs.all_given_back()
    caplog.set_level(logging.INFO)
    asyncio.run(body())


def test_a_failed_read_after_a_failed_stop_leaves_the_login_kept(tmp_path, monkeypatch, short_limits):
    """The database fails once, right after the stop did."""
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo") as runs:
            first = runs.create("one")
            await runs.working(first)
            runs.engine.rm_answer = FAILED
            read, failed = runs.m.db.sessions.get_session, []

            def get_session(sid):
                if runs.engine.calls[-1][1] == "container" and not runs.m.runner._locks._kept and not failed:
                    failed.append(sid)
                    raise sqlite3.OperationalError("disk I/O error")
                return read(sid)
            monkeypatch.setattr(runs.m.db.sessions, "get_session", get_session)
            await runs.m.cancel(first)
            await _refused(runs, runs.create("two"), first)
            assert runs.engine.overlaps == []
            await runs.all_given_back()
    asyncio.run(body())


def test_an_error_in_one_try_to_stop_a_cli_is_logged_and_the_next_try_follows(
        tmp_path, monkeypatch, short_limits, caplog):
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo") as runs:
            first = runs.create("one")
            await runs.working(first)
            runs.engine.rm_answer = FAILED
            ended, tries = runs.m.runner._cli_ended, []

            async def cli_ended(sid, stopping):
                tries.append(sid)
                if len(tries) == 2:
                    raise RuntimeError("one try broke")
                return await ended(sid, stopping)
            monkeypatch.setattr(runs.m.runner, "_cli_ended", cli_ended)
            await runs.m.cancel(first)
            await until(lambda: len(tries) >= 2)
            await asyncio.sleep(0.02)
            await _refused(runs, runs.create("two"), first)
            assert "one try broke" in caplog.text
            runs.engine.rm_answer = ""
            await until(lambda: not runs.m.runner._locks._kept)
            last = runs.create("three")
            assert (await wait_status(runs.m, last, "done", "failed"))["status"] == "done"
            assert runs.engine.overlaps == []
            await runs.all_given_back()
    asyncio.run(body())


@pytest.mark.parametrize("how", ["returns", "raises", "is cancelled"])
def test_a_kept_login_is_free_only_once_its_own_task_has_returned(caplog, how):
    async def body():
        locks = credential_sources.KeyedLocks()
        go, never = asyncio.Event(), asyncio.Event()

        async def freed():
            await go.wait()
            if how == "raises":
                raise RuntimeError("broken")

        async def refused() -> bool:
            try:
                async with locks.hold("login"):
                    return False
            except credential_sources.CredentialRefused as e:
                assert (e.code, str(e)) == ("provider_unavailable", "in use")
                return True
        locks.keep("login", freed(), credential_sources.CredentialRefused("provider_unavailable", "in use"))
        task = locks._kept["login"][0]
        assert await refused()
        if how == "is cancelled":
            task.cancel()
        go.set()
        await asyncio.wait({task})
        await asyncio.sleep(0)
        assert await refused() is (how != "returns")
        assert ("broken" in caplog.text) is (how == "raises")

        go.clear()
        locks.keep("login", freed(), credential_sources.CredentialRefused("provider_unavailable", "first"))
        earlier = locks._kept["login"][0]
        locks.keep("login", never.wait(), credential_sources.CredentialRefused("provider_unavailable", "in use"))
        go.set()
        await asyncio.wait({earlier})
        await asyncio.sleep(0)
        assert await refused()
    asyncio.run(body())


def test_a_login_that_two_clis_may_still_use_is_free_once_both_have_ended():
    async def body():
        locks, first, second = credential_sources.KeyedLocks(), asyncio.Event(), asyncio.Event()

        async def refused() -> str:
            await asyncio.sleep(0.01)
            try:
                async with locks.hold("login"):
                    return ""
            except credential_sources.CredentialRefused as e:
                return str(e)
        for ended, words in ((first, "first"), (second, "second")):
            locks.keep("login", ended.wait(), credential_sources.CredentialRefused("provider_unavailable", words))
        assert await refused() == "second"
        second.set()
        assert await refused() == "first"
        first.set()
        assert await refused() == "" and not locks._kept
    asyncio.run(body())


def test_a_stop_past_its_limit_is_over_before_the_same_session_runs_again(tmp_path, monkeypatch, short_limits):
    """The owner's sessions share their login without a lock. The next run of one uses the same container name."""
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo") as runs:
            sid = runs.m.create("one", backend="claude")["id"]
            await runs.working(sid)
            runs.engine.free.clear()
            ended, _ = await asyncio.wait({asyncio.create_task(runs.m.cancel(sid))}, timeout=10)
            assert [t.result()["status"] for t in ended] == ["cancelled"]
            assert not [t for t in asyncio.all_tasks() if t.get_name() == f"stop-cli-{sid}"]
            runs.engine.free.set()
            await runs.m.send(sid, "go on")
            assert (await wait_status(runs.m, sid, "done", "failed"))["status"] == "done"
            assert runs.engine.started == [runs.container(sid)] * 2
            await runs.all_given_back()
    asyncio.run(body())


@pytest.mark.parametrize("how", ["exited", "killed"])
def test_a_container_that_stays_but_no_longer_runs_frees_the_login(tmp_path, monkeypatch, caplog, how):
    """Docker is removing it already, or could only kill it."""
    async def body():
        async with Runs(tmp_path, monkeypatch, "cancel", "echo") as runs:
            first = runs.create("one")
            await runs.working(first)
            second = await runs.second_waits(first)
            if how == "exited":
                runs.engine.states[runs.container(first)] = "removing"
                runs.engine.rm_answer = IN_PROGRESS
            else:
                runs.engine.rm_answer, runs.engine.kill_works = FAILED, True
            await runs.m.cancel(first)
            assert (await wait_status(runs.m, second, "done", "failed"))["status"] == "done"
            assert runs.engine.overlaps == []
            await runs.all_given_back()
    asyncio.run(body())


# --- what each transport's stop says ---------------------------------------------------------------------------------

@pytest.mark.parametrize("inspected, ended", [
    ((0, "exited\n", ""), True), ((0, "dead\n", ""), True), ((0, "removing\n", ""), True),
    ((1, "", "Error response from daemon: No such container: c1\n"), True),
    ((0, "running\n", ""), False), ((0, "created\n", ""), False), ((0, "paused\n", ""), False),
    ((0, "restarting\n", ""), False), ((0, "", ""), False),
    ((1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n"),
     False),
    ((1, "exited\n", "context deadline exceeded\n"), False)])
def test_a_container_that_was_not_removed_has_ended_only_if_docker_says_so(monkeypatch, inspected, ended):
    """`docker rm -f` and `docker kill` failed; what `docker container inspect` answers decides."""
    async def run_cmd(command, timeout=60, **_kwargs):
        return inspected if command[1] == "container" else (1, "", FAILED + "\n")
    monkeypatch.setattr(cli_backends, "run_cmd", run_cmd)
    if ended:
        asyncio.run(cli_backends.end_container("c1"))
    else:
        with pytest.raises(cli_backends.CliNotStopped, match="did not receive an exit event"):
            asyncio.run(cli_backends.end_container("c1"))


def _transport(kind: str, tmp_path, **options):
    common = {"session_id": "s1", "workspace": tmp_path, "sandbox": SandboxConfig(), "system_prompt": "system"}
    if kind == "print":
        return PrintModeSession(**common, backend=BackendConfig(enabled=True, parser="opencode_jsonl"), name="opencode",
                                config_dir=tmp_path / "config", **options)
    return {"claude": ClaudeSession, "cursor": CursorSession}[kind](**common, backend=BackendConfig(enabled=True),
                                                                   **options)


@pytest.mark.parametrize("kind", ["claude", "cursor", "print"])
def test_a_stop_fails_while_the_container_runs_and_can_be_tried_again(tmp_path, monkeypatch, kind):
    async def body():
        engine = Engine(tmp_path / "none", tmp_path / "none")
        monkeypatch.setattr(cli_backends, "run_cmd", engine.run_cmd)
        cli = _transport(kind, tmp_path)
        engine.states[cli.container] = "running"
        engine.rm_answer = FAILED
        config = getattr(cli, "config_file", None)
        if config is not None:
            config.parent.mkdir(parents=True)
            config.write_text("{}", encoding="utf-8")
        with pytest.raises(cli_backends.CliNotStopped, match="did not receive an exit event"):
            await cli.stop()
        assert config is None or not config.exists()
        engine.rm_answer = ""
        await cli.stop()
        assert engine.states == {}
    asyncio.run(body())


@pytest.mark.parametrize("kind", ["claude", "cursor", "print"])
def test_a_stop_ends_when_the_process_does_not(tmp_path, monkeypatch, kind):
    """A process that outlives its kill fails the stop, after its container was removed."""
    class Stuck:
        def __init__(self):
            self.code = None

        def poll(self):
            return self.code

        def terminate(self):
            pass
        kill = terminate

        def wait(self, timeout=None):
            if self.code is None:
                assert timeout is not None
                time.sleep(0.01)
                raise subprocess.TimeoutExpired("docker", timeout)
            return self.code

    async def body():
        engine = Engine(tmp_path / "none", tmp_path / "none")
        monkeypatch.setattr(cli_backends, "run_cmd", engine.run_cmd)
        cli = _transport(kind, tmp_path)
        engine.states[cli.container] = "running"
        cli.process = Stuck()
        with pytest.raises(cli_backends.CliNotStopped):
            await asyncio.wait_for(cli.stop(), scaled(30))
        assert engine.states == {}
        cli.process.code = -9
        await cli.stop()
    asyncio.run(body())


def test_a_relay_that_cannot_be_stopped_is_logged_and_does_not_fail_the_stop(tmp_path, monkeypatch, caplog):
    """The relay has no login."""
    async def body():
        engine = Engine(tmp_path / "none", tmp_path / "none")
        monkeypatch.setattr(cli_backends, "run_cmd", engine.run_cmd)
        monkeypatch.setattr(mcp_server, "run_cmd", engine.run_cmd)
        relay = mcp_server.McpRelay(session_id="s1", backend=BackendConfig(enabled=True), server=None)
        engine.states[relay.container] = "running"
        engine.rm_answer = FAILED
        await _transport("claude", tmp_path, mcp=relay).stop()
        assert relay.container in caplog.text and "did not receive an exit event" in caplog.text
        caplog.clear()

        class Broken:
            async def stop(self):
                raise OSError("no docker")
        await _transport("claude", tmp_path, mcp=Broken()).stop()
        assert "no docker" in caplog.text
    asyncio.run(body())


@pytest.mark.parametrize("then", ["ends", "is cancelled"])
def test_a_slow_relay_is_stopped_beside_the_cli(tmp_path, monkeypatch, then):
    """Its time is not added to the CLI's, and a stop that is cancelled leaves nothing of it behind."""
    class Slow:
        began, free, over = False, asyncio.Event(), False

        async def stop(self):
            self.began = True
            try:
                await self.free.wait()
            finally:
                self.over = True

    async def body():
        engine, relay = Engine(tmp_path / "none", tmp_path / "none"), Slow()
        monkeypatch.setattr(cli_backends, "run_cmd", engine.run_cmd)
        cli = _transport("claude", tmp_path, mcp=relay)
        engine.states[cli.container] = "running"
        engine.free.clear()
        stopping = asyncio.create_task(cli.stop())
        await until(lambda: engine.calls)
        if then == "ends":
            await until(lambda: relay.began, 2)     # at scale 4 less than KILL_SECONDS (10)
            assert engine.running() == [cli.container]
            engine.free.set()
            await until(lambda: not engine.states)
            relay.free.set()
            # Here and below: less than RELAY_STOP_SECONDS (45), which would end the stop by itself.
            await asyncio.wait_for(stopping, scaled(5))
        else:
            stopping.cancel()
            done, _ = await asyncio.wait({stopping}, timeout=scaled(5))
            assert done and stopping.cancelled() and relay.over is relay.began
        assert cli_backends.KILL_SECONDS + cli_backends.RELAY_STOP_SECONDS + 4 < hosted_runs.CLI_STOP_SECONDS
    asyncio.run(body())
