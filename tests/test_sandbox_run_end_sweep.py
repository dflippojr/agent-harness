"""#1122: the end-of-run sweep for containers an earlier process left runs only when this session could have left one.

A run that never touched the sandbox in this process makes no Docker call when it ends, so a host without a Docker
engine logs no warning for it. A run this process recovered (resumed after a restart, or ended after one) still
removes this install's containers of the session by their full IDs (#1118), and a run whose sandbox made a container
stops it by its ID as before."""

from __future__ import annotations

import asyncio
import logging

import pytest

from sandbox_engine import install, make

from harness import sandbox
from harness.db import Database
from harness.llm import Completion
from harness.cli_backends import CliBackendError
from harness.config import BackendConfig
from harness.manager import Manager
from harness.runner import END_PENDING
from harness.sandbox import INSTALL_LABEL, SANDBOX_LABEL, SESSION_LABEL, install_identity

from test_daemon import Script, make_cfg, wait_status

UNREACHABLE = "failed to connect to the docker API at unix:///nonexistent.sock"


def unreachable(engine):
    """Every docker command fails the way it does on a host without a Docker engine."""
    engine.hook = lambda args: (1, "", UNREACHABLE)


def sandbox_warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "harness.sandbox" and r.levelno >= logging.WARNING]


# -- the Sandbox object ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("engine_up", [True, False], ids=["engine up", "no engine"])
def test_the_stop_of_a_sandbox_that_never_made_a_container_calls_no_docker(monkeypatch, caplog, engine_up):
    """The run-end stop of a sandbox this process never used makes no Docker call and logs nothing, engine or not."""
    docker = install(monkeypatch)
    if not engine_up:
        unreachable(docker)
    caplog.set_level(logging.INFO, logger="harness.sandbox")
    asyncio.run(make().stop())
    assert docker.calls == []
    assert sandbox_warnings(caplog) == []


def test_a_recovered_sandbox_stop_without_an_engine_still_warns(monkeypatch, caplog):
    """A recovered run's sweep that can't reach Docker may leave a container running, so it says so."""
    docker = install(monkeypatch)
    unreachable(docker)
    sb = make()
    sb.mark_recovered()
    asyncio.run(sb.stop())
    warning, = sandbox_warnings(caplog)
    assert "could not remove what an earlier process left" in warning.getMessage()
    assert UNREACHABLE in warning.getMessage()


def test_a_sandbox_that_started_a_container_stops_it_by_its_id(monkeypatch):
    """A run that started a container stops that container by its ID at the end, and looks for nothing else."""
    docker = install(monkeypatch)
    sb = make()
    asyncio.run(sb.exec("true"))
    cid, calls = sb.container_id, len(docker.calls)
    asyncio.run(sb.stop())
    assert docker.calls[calls:] == [["docker", "stop", "-t", "2", cid]]
    assert docker.containers[cid]["state"] == "exited"


def test_a_sandbox_whose_creation_failed_sweeps_at_the_stop(monkeypatch):
    """A creation whose answer the sandbox could not read may have left a container, so the stop looks for one and
    removes it by its full ID."""
    docker = install(monkeypatch)
    real = docker.answer

    async def lost_answer(args):
        out = await real(args)
        return (1, "", "the answer was lost") if args[1] == "create" else out
    docker.answer = lost_answer
    sb = make()
    with pytest.raises(sandbox.SandboxUnavailable):
        asyncio.run(sb.exec("true"))
    assert sb.container_id == ""
    calls = len(docker.calls)
    asyncio.run(sb.stop())
    assert [c for c in docker.calls[calls:] if c[1] == "ps"]
    assert not [c for c in docker.containers.values() if c["labels"].get(SANDBOX_LABEL) == "s1"]


def test_after_a_confirmed_sweep_the_next_stop_calls_no_docker(monkeypatch):
    """Once a sweep found and removed what there was, the next run end of a sandbox that made nothing new calls no
    Docker."""
    docker = install(monkeypatch)
    sb = make()
    sb.mark_recovered()
    asyncio.run(sb.stop())
    calls = len(docker.calls)
    asyncio.run(sb.stop())
    assert docker.calls[calls:] == []


# -- the run end, through the daemon ---------------------------------------------------------------------------------

def test_a_run_that_never_used_the_sandbox_ends_without_docker_and_without_a_warning(tmp_path, monkeypatch, caplog):
    """On a host without a Docker engine, a local run that ran no shell command ends with no Docker call and no
    sandbox warning (#1122)."""
    cfg = make_cfg(tmp_path)
    docker = install(monkeypatch, cfg=cfg.sandbox)
    unreachable(docker)
    caplog.set_level(logging.INFO, logger="harness.sandbox")

    async def body():
        m = Manager(cfg, chat=Script([Completion(content="done")]))
        await m.start(maintenance=False)
        s = m.create("say done")
        s = await wait_status(m, s["id"], "done")
        await m.stop()
        return s
    s = asyncio.run(body())
    assert s["answer"] == "done"
    assert not [c for c in docker.calls if s["id"] in " ".join(c)]
    assert sandbox_warnings(caplog) == []


def _left_container(docker, cfg, sid: str) -> str:
    """A running sandbox container of session `sid` that an earlier process of this install made."""
    labels = {SESSION_LABEL: sid, SANDBOX_LABEL: sid, INSTALL_LABEL: install_identity(cfg.data_dir)}
    return docker.add_container(f"harness-{sid}-0123456789ab", cfg.sandbox.network, labels=labels)


async def _end_after_restart(cfg, sid: str, **kw) -> None:
    """Start a new daemon on `cfg`, whose start ends the run of `sid` that the last one left with END_PENDING, wait for
    that end, raising anything it raised, and check it finished."""
    m = Manager(cfg, **kw)
    assert END_PENDING in m.db.sessions.get_session(sid)["run"]    # the earlier process left the run's end unfinished
    await m.start(maintenance=False)
    task = m.tasks.get(sid)
    assert task is not None
    await task
    assert END_PENDING not in m.db.sessions.get_session(sid)["run"]
    await m.stop()
    m.db.close()


def test_a_run_recovered_after_a_restart_removes_what_the_earlier_process_left(tmp_path, monkeypatch):
    """A run the daemon resumes after a restart removes this install's containers of the session at its end, by full
    ID, even though it never ran a shell command in this process (#1118). The session's next run in the same process
    is not a recovered one: it ends without a Docker call (#1122)."""
    cfg = make_cfg(tmp_path)
    docker = install(monkeypatch, cfg=cfg.sandbox)
    script = Script([Completion(content="done"), Completion(content="again")])

    async def body():
        m = Manager(cfg, db=Database(cfg.db_path), chat=script)
        s = m.create("say done")    # the task is created, but the process "dies" before the loop runs
        m.tasks[s["id"]].cancel()
        await asyncio.sleep(0.05)
        m.db.sessions.update_session(s["id"], status="running")
        left = _left_container(docker, cfg, s["id"])
        m2 = Manager(cfg, db=m.db, chat=script)
        await m2.start(maintenance=False)
        await wait_status(m2, s["id"], "done")
        await asyncio.gather(*m2.tasks.values())   # the recovered run's end is over, and raised nothing
        assert END_PENDING not in m2.db.sessions.get_session(s["id"])["run"]
        assert ["docker", "rm", "-f", left] in docker.calls and left not in docker.containers
        calls = len(docker.calls)
        await m2.send(s["id"], "say it again")
        await wait_status(m2, s["id"], "done")
        await asyncio.gather(*m2.tasks.values())
        assert m2.db.sessions.get_session(s["id"])["answer"] == "again"
        await m2.stop()
        return s["id"], docker.calls[calls:]
    sid, later = asyncio.run(body())
    assert not [c for c in later if sid in " ".join(c)]
    assert docker.by_name == []


def test_a_run_ended_after_a_restart_removes_what_the_earlier_process_left(tmp_path, monkeypatch):
    """A run whose final status committed but whose end the daemon never finished is ended at the next start; that end
    also removes this install's containers of the session (#1118)."""
    cfg = make_cfg(tmp_path)
    docker = install(monkeypatch, cfg=cfg.sandbox)
    script = Script([Completion(content="done")])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start(maintenance=False)

        async def killed(sid):  # the process went away while the run was ending
            m.runner._unended.discard(sid)
            raise asyncio.CancelledError
        m.runner._end_run = killed
        sid = m.create("say done")["id"]
        await asyncio.gather(m.tasks[sid], return_exceptions=True)
        await m.stop()
        m.db.close()
        left = _left_container(docker, cfg, sid)
        await _end_after_restart(cfg, sid, chat=script)
        return left
    left = asyncio.run(body())
    assert ["docker", "rm", "-f", left] in docker.calls and left not in docker.containers


def test_a_recovered_split_mode_run_removes_what_the_earlier_process_left(tmp_path, monkeypatch):
    """A hosted split-mode run resumed after a restart whose tools built the session sandbox (a file tool, no shell
    command) removes this install's containers of the session at its end, by full ID (#1118)."""
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", tool_mode="split")
    docker = install(monkeypatch, cfg=cfg.sandbox)

    async def body():
        m = Manager(cfg, db=Database(cfg.db_path))
        s = m.create("x", backend="claude")    # the task is created, but the process "dies" before the loop runs
        m.tasks[s["id"]].cancel()
        await asyncio.sleep(0.05)
        m.db.sessions.update_session(s["id"], status="running")
        left = _left_container(docker, cfg, s["id"])
        m2 = Manager(cfg, db=m.db)

        def cli_factory(**kw):  # the split tools' workspace is built, as for a file tool, then the CLI fails
            m2.runner.split_workspace(m2.db.sessions.get_session(s["id"]))
            raise CliBackendError("stop here")
        m2.runner.cli_factory = cli_factory
        await m2.start(maintenance=False)
        await wait_status(m2, s["id"], "failed")
        await asyncio.gather(*m2.tasks.values())   # the run failed on the CLI, and its end raised nothing
        assert s["id"] in m2.runner._sandboxes
        assert END_PENDING not in m2.db.sessions.get_session(s["id"])["run"]
        await m2.stop()
        return left
    left = asyncio.run(body())
    assert ["docker", "rm", "-f", left] in docker.calls and left not in docker.containers
    assert docker.by_name == []


def test_a_split_mode_run_ended_after_a_restart_removes_what_the_earlier_process_left(tmp_path, monkeypatch):
    """A hosted split-mode run whose final status committed but whose end the daemon never finished is ended at the
    next start, with no sandbox object built in that process; that end still removes this install's containers of the
    session by full ID (#1118)."""
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", tool_mode="split")
    docker = install(monkeypatch, cfg=cfg.sandbox)

    async def body():
        m = Manager(cfg)
        m.runner.cli_factory = lambda **kw: (_ for _ in ()).throw(CliBackendError("stop here"))

        async def killed(sid):  # the process went away while the run was ending
            m.runner._unended.discard(sid)
            raise asyncio.CancelledError
        m.runner._end_run = killed
        await m.start(maintenance=False)
        sid = m.create("x", backend="claude")["id"]
        await asyncio.gather(*m.tasks.values(), return_exceptions=True)
        await m.stop()
        m.db.close()
        left = _left_container(docker, cfg, sid)
        await _end_after_restart(cfg, sid)
        return left
    left = asyncio.run(body())
    assert ["docker", "rm", "-f", left] in docker.calls and left not in docker.containers
    assert docker.by_name == []


def test_a_builtin_hosted_run_ended_after_a_restart_calls_no_docker(tmp_path, monkeypatch):
    """A hosted run in builtin mode never uses the harness sandbox, so its recovered end makes no Docker call for it."""
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", tool_mode="builtin")
    docker = install(monkeypatch, cfg=cfg.sandbox)

    async def body():
        m = Manager(cfg)
        m.runner.cli_factory = lambda **kw: (_ for _ in ()).throw(CliBackendError("stop here"))

        async def killed(sid):
            m.runner._unended.discard(sid)
            raise asyncio.CancelledError
        m.runner._end_run = killed
        await m.start(maintenance=False)
        sid = m.create("x", backend="claude")["id"]
        await asyncio.gather(*m.tasks.values(), return_exceptions=True)
        await m.stop()
        m.db.close()
        calls = len(docker.calls)
        await _end_after_restart(cfg, sid)
        return sid, docker.calls[calls:]
    sid, later = asyncio.run(body())
    assert not [c for c in later if sid in " ".join(c)]
