"""Issue #429: cache volumes, per-project setup on container creation, and the environment-recreated notice."""

from __future__ import annotations

import asyncio

import pytest

from sandbox_engine import PROXY, install, make

from harness.config import SandboxConfig, _project_from_spec


@pytest.fixture
def docker(monkeypatch):
    engine = install(monkeypatch)
    engine.setup_code = 0

    def answer(args):
        assert SandboxConfig().egress_network not in args[3:4] or args[2] != "connect"   # never a direct route out
        if "pip install" in args[-1]:
            return engine.setup_code, "", "boom" if engine.setup_code else ""
        return 0, "ok", ""
    engine.exec_result = answer
    return engine


def creates(docker) -> list[list[str]]:
    return [c for c in docker.calls if c[1] == "create"]


def old_container(docker, *, cache: str | None = None) -> str:
    """A running session container made by this release, with or without a cache label."""
    labels = {"agent-harness.session": "s1", "agent-harness.sandbox": "s1"}
    if cache is not None:
        labels["agent-harness.cache"] = cache
    net = docker.net("harness-sandbox")
    return docker.add_container("harness-s1-0a0a0a0a0a0a", "harness-sandbox", labels=labels, mode=net)


def test_cache_volumes_mounted_per_project(docker):
    asyncio.run(make(project="web").exec("true"))
    create = creates(docker)[0]
    assert "type=volume,source=harness-cache-pip-web,target=/root/.cache/pip" in create
    assert "type=volume,source=harness-cache-npm-web,target=/root/.npm" in create


def test_cache_volumes_distinct_per_principal():
    """#529: a member's slug can equal the owner's; the volumes differ and the owner's names are unchanged."""
    def volumes(**kw):
        return [a for a in make(project="web", **kw)._cache_mounts() if a != "--mount"]

    owner = volumes()
    assert "type=volume,source=harness-cache-pip-web,target=/root/.cache/pip" in owner
    assert volumes(user_id="owner") == owner
    alice, bob = volumes(user_id="u-alice"), volumes(user_id="u-bob")
    assert len({tuple(owner), tuple(alice), tuple(bob)}) == 3
    assert all(v.startswith("type=volume,source=harness-cache-u") and "-web," in v for v in alice + bob)
    assert "u-alice" not in " ".join(alice)


def test_member_container_from_before_529_is_recreated(docker):
    """A member container without the cache label may mount the owner's caches, so it is replaced, not reused."""
    old = old_container(docker)
    asyncio.run(make(project="web", user_id="u-alice").exec("true"))
    assert ["docker", "rm", "-f", old] in docker.calls and old not in docker.containers
    create = creates(docker)[0]
    assert any("source=harness-cache-u" in a for a in create)
    assert any(a.startswith("agent-harness.cache=u") for a in create)


def test_a_container_an_earlier_process_made_is_replaced_whatever_its_cache_label(docker):
    """What an earlier daemon knew about its container is gone with it, so even an owner container placed exactly
    right is removed by its ID; this process creates its own and keeps using it."""
    old = old_container(docker, cache="owner")
    sb = make(project="web")
    asyncio.run(sb.exec("true"))
    assert ["docker", "rm", "-f", old] in docker.calls and old not in docker.containers
    new = docker.current()
    docker.calls.clear()
    asyncio.run(sb.exec("true"))
    assert "rm" not in docker.verbs() and "create" not in docker.verbs()
    assert docker.execs[-1]["container"] == new


def test_no_cache_volumes_without_project(docker):
    asyncio.run(make().exec("true"))
    assert not any("harness-cache" in a for a in creates(docker)[0])


def test_first_creation_has_no_notice_but_runs_setup(docker):
    events = []
    sb = make(project="web", setup="pip install -e .", on_event=lambda t, d: events.append((t, d)))
    _, out = asyncio.run(sb.exec("true"))
    assert out == "ok"
    assert events == [("sandbox_setup", {"command": "pip install -e .", "ok": True, "detail": ""})]


def test_recreation_notice_once_and_setup_reruns(docker):
    events = []

    async def go():
        sb = make(project="web", setup="pip install -e .", known=True, on_event=lambda t, d: events.append(d))
        _, first = await sb.exec("true")
        assert "environment recreated" in first and "setup command was re-run: ok" in first
        _, second = await sb.exec("true")
        assert second == "ok"
        docker.containers.pop(docker.current())  # docker rm -f from outside
        _, third = await sb.exec("true")
        assert "environment recreated" in third
    asyncio.run(go())
    assert len(events) == 2


def test_setup_runs_once_per_container(docker):
    """Not while the container keeps running; a stopped one is replaced, so the new container gets the setup."""
    async def go():
        sb = make(project="web", setup="pip install -e .")
        await sb.exec("true")
        await sb.exec("true")
        await docker.answer(["docker", "stop", docker.current()])
        _, out = await sb.exec("true")
        assert "environment recreated" in out
        await sb.exec("true")
    asyncio.run(go())
    assert sum("pip install" in e["command"] for e in docker.execs) == 2


def test_setup_failure_is_an_event_and_in_the_notice(docker):
    docker.setup_code = 3
    events = []
    sb = make(setup="pip install -e .", known=True, on_event=lambda t, d: events.append(d))
    code, out = asyncio.run(sb.exec("true"))
    assert code == 0 and "failed (exit 3: boom)" in out
    assert events[0]["ok"] is False and "boom" in events[0]["detail"]
    setup = next(e for e in docker.execs if "pip install" in e["command"])
    assert setup["networks"] == {"harness-sandbox", "harness-sandbox-egress-s1"}   # egress attached around setup
    assert docker.execs[-1]["networks"] == {"harness-sandbox"}
    assert docker.net("harness-sandbox-egress-s1") is None


def test_recreation_without_setup_says_so(docker):
    _, out = asyncio.run(make(known=True).exec("true"))
    assert "No project setup command" in out


def test_project_setup_field():
    assert _project_from_spec("p", {"setup": "make deps"}).setup == "make deps"
    assert _project_from_spec("p", {}).setup == ""


def test_a_stopped_container_is_replaced_not_started(docker):
    old = old_container(docker)
    asyncio.run(docker.answer(["docker", "stop", old]))
    assert asyncio.run(make().ensure_running()) == "created"
    assert ["docker", "start", old] not in docker.calls and old not in docker.containers
    assert docker.attachments(docker.current()) == {"harness-sandbox"}


def test_an_interrupted_command_is_ended_by_removing_the_container(docker):
    """Recovery never restarts the container in place: it is removed by ID (with its proxy network) and the next
    command creates a new one under a new name, with the recreation notice."""
    old = old_container(docker)
    egress = docker.add_network("harness-sandbox-egress-s1", labels={"agent-harness.egress": "s1"})
    asyncio.run(docker.answer(["docker", "network", "connect", egress, old]))
    asyncio.run(docker.answer(["docker", "network", "connect", egress, docker.ctr(PROXY)]))
    sb = make(known=True)
    asyncio.run(sb.restart())
    verbs = docker.verbs()
    assert "restart" not in verbs and "start" not in verbs and "exec" not in verbs
    assert ["docker", "rm", "-f", old] in docker.calls and old not in docker.containers
    assert ["docker", "network", "rm", egress] in docker.calls and docker.net(egress) is None
    _, out = asyncio.run(sb.exec("true"))
    assert "environment recreated" in out
    new = docker.current()
    assert new != old and docker.containers[new]["name"] != "harness-s1-0a0a0a0a0a0a"
    assert docker.by_name == []
