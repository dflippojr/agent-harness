"""Issue #428: an idle sandbox container is stopped, and the next exec replaces it with a new one, with a notice."""

from __future__ import annotations

import asyncio

import pytest

from sandbox_engine import install, make as make_sandbox

from harness.config import SandboxConfig


@pytest.fixture
def docker(monkeypatch):
    return install(monkeypatch)


def make(idle=0.05):
    return make_sandbox(cfg=SandboxConfig(idle_stop_seconds=idle))


def state(docker) -> str:
    return docker.containers[docker.current()]["state"]


def test_idle_timer_stops_then_exec_replaces_the_container_with_notice(docker):
    async def go():
        sb = make()
        assert await sb.exec("true") == (0, "ok")
        cid = docker.current()
        await asyncio.sleep(0.3)
        assert state(docker) == "exited"
        code, out = await sb.exec("true")
        assert state(docker) == "running" and "environment recreated" in out
        assert docker.current() != cid and cid not in docker.containers   # removed by its ID, never started again
        assert docker.calls.count(["docker", "start", cid]) == 1 and ["docker", "stop", "-t", "2", cid] in docker.calls
        assert ["docker", "rm", "-f", cid] in docker.calls
        _, again = await sb.exec("true")
        assert again == "ok"  # notice only once
        sb._cancel_idle_timer()
    asyncio.run(go())
    assert docker.by_name == []


def test_off_by_default(docker):
    async def go():
        sb = make(idle=0)
        await sb.exec("true")
        assert await sb.stop_if_idle() is False
        assert sb._idle_timer is None and "stop" not in docker.verbs()
    asyncio.run(go())


def test_no_stop_while_command_runs(docker):
    async def slow(args):
        await asyncio.sleep(0.3)
        return 0, "ok", ""

    def hook(args):
        return slow(args) if args[1] == "exec" else None

    async def go():
        sb = make(idle=0.05)
        docker.hook = hook
        task = asyncio.create_task(sb.exec("sleep"))
        await asyncio.sleep(0.15)
        assert await sb.stop_if_idle() is False
        await task
        assert "stop" not in docker.verbs()
        sb._cancel_idle_timer()
    asyncio.run(go())


def test_stop_if_idle_for_approval_wait(docker):
    async def go():
        sb = make(idle=600)
        await sb.exec("true")
        assert await sb.stop_if_idle() is True
        assert state(docker) == "exited"
        sb._cancel_idle_timer()
    asyncio.run(go())
