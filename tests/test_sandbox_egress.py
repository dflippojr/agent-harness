"""Issue #671: network commands leave the sandbox only through the sandbox egress proxy, never `harness-egress`.

The fake engine (`sandbox_engine`) keeps containers and networks by ID, so the tests can check who can reach whom,
which container each call reached, and that every call after a container's creation names its full ID."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from sandbox_engine import PROXY, SANDBOX_NET_OPTIONS, FakeEngine, full_id, install, make

from harness import doctor, maintenance, sandbox
from harness.config import SandboxConfig, sandbox_for_project
from waits import scaled

ROOT = Path(__file__).resolve().parents[1]
PROXY_ENV = ["-e", "HTTP_PROXY=http://harness-egress-sandbox:8888", "-e", "HTTPS_PROXY=http://harness-egress-sandbox:8888",
             "-e", "http_proxy=http://harness-egress-sandbox:8888", "-e", "https_proxy=http://harness-egress-sandbox:8888"]
EGRESS = "harness-sandbox-egress-s1"
LABELS = {"agent-harness.session": "s1", "agent-harness.sandbox": "s1"}
GATEWAY = {"com.docker.network.bridge.gateway_mode_ipv4=isolated", "com.docker.network.bridge.gateway_mode_ipv6=isolated"}
REJECTED = "Error response from daemon: invalid gateway mode \"isolated\""
LIFECYCLE = ("create", "start", "exec", "stop", "kill", "rm", "restart", "run")


@pytest.fixture
def docker(monkeypatch):
    return install(monkeypatch)


def existing(docker: FakeEngine, state: str = "running", network: str = "harness-sandbox", session: str = "s1",
             **kw) -> str:
    """A session container this release made earlier (on the network's ID), running or stopped."""
    kw.setdefault("labels", {"agent-harness.session": session, "agent-harness.sandbox": session})
    kw.setdefault("mode", docker.net(network))
    return docker.add_container(f"harness-{session}-{full_id(str(len(docker.containers)))[:12]}", network,
                                state=state, **kw)


def leave_attached(docker: FakeEngine, cid: str, session: str = "s1") -> str:
    """What a daemon that died mid-command leaves: the session's proxy network with the container and the proxy on
    it, and the old direct route attached too."""
    net = docker.add_network(f"harness-sandbox-egress-{session}", options={o.split("=")[0]: "isolated" for o in GATEWAY},
                             labels={"agent-harness.egress": session, sandbox.OWNER_LABEL: sandbox.EGRESS_ROLE})
    for member in (cid, docker.ctr(PROXY)):
        asyncio.run(docker.answer(["docker", "network", "connect", net, member]))
    asyncio.run(docker.answer(["docker", "network", "connect", "harness-egress", cid]))
    return net


def fail(docker: FakeEngine, match, answer=(1, "", "Error response from daemon: an unexpected failure")) -> None:
    """Answer the first matching command (match(args) is true) with `answer`, every time."""
    docker.hook = lambda args: answer if match(args) else None


def egress_calls(calls) -> list[list[str]]:
    return [c for c in calls if c[1:3] == ["network", "connect"] and "harness-egress" in c]


def creates(docker, name: str) -> list[list[str]]:
    return [c for c in docker.calls if c[1:3] == ["network", "create"] and c[-1] == name]


def runs_only_on(docker: FakeEngine, network: str) -> None:
    """Every exec ran with exactly `network` attached."""
    assert docker.execs and all(e["networks"] == {network} for e in docker.execs)


def test_a_network_command_runs_through_its_own_proxy_network(docker):
    code, _ = asyncio.run(make().exec("pip download six", network=True))
    assert code == 0
    run = docker.execs[-1]
    assert run["env"] == PROXY_ENV
    assert run["networks"] == {"harness-sandbox", EGRESS}
    create, = creates(docker, EGRESS)
    assert "--internal" in create
    assert not egress_calls(docker.calls)
    # Afterwards the session is back on its internal network only, and its proxy network is gone.
    assert docker.attachments(docker.current()) == {"harness-sandbox"}
    assert docker.net(EGRESS) is None
    assert docker.attachments(docker.ctr(PROXY)) == {"harness-egress"}


def test_an_offline_command_gets_no_proxy_and_no_network(docker):
    asyncio.run(make().exec("pytest"))
    assert docker.execs[-1]["env"] == []
    assert docker.execs[-1]["networks"] == {"harness-sandbox"}
    assert not [c for c in docker.calls if c[1:3] == ["network", "connect"]]


def test_the_setup_command_runs_through_the_proxy(docker):
    events = []
    sb = make(project="web", setup="pip install -e .", on_event=lambda t, d: events.append(d))
    asyncio.run(sb.exec("pytest"))
    setup, command = docker.execs
    assert setup["command"] == "pip install -e ." and setup["env"] == PROXY_ENV
    assert setup["networks"] == {"harness-sandbox", EGRESS}
    assert command["env"] == [] and command["networks"] == {"harness-sandbox"}
    assert events[0]["ok"] is True
    assert not egress_calls(docker.calls)


@pytest.mark.parametrize("path", ["start", "restart", "first use", "after command"])
def test_every_path_leaves_no_proxy_network_and_no_old_route(docker, path):
    """A container a dead daemon left on its proxy network and the old direct route: a stopped one is never started,
    a running one never admitted, and recovery removes it. The session's proxy network is removed in every case."""
    old = existing(docker, "running")
    leave_attached(docker, old)
    if path == "start":
        asyncio.run(docker.answer(["docker", "stop", old]))
    sb = make()
    if path == "restart":
        asyncio.run(sb.restart())
        assert old not in docker.containers
        assert not any(c[1] in ("restart", "start", "exec") for c in docker.calls)
    elif path == "after command":
        asyncio.run(sb.exec("curl -sI https://pkg.example", network=True))
    else:
        assert asyncio.run(sb.ensure_running()) == "created"
    if path != "restart":
        assert old not in docker.containers and ["docker", "start", old] not in docker.calls
        assert docker.attachments(docker.current()) == {"harness-sandbox"}
    assert docker.net(EGRESS) is None
    assert docker.attachments(docker.ctr(PROXY)) == {"harness-egress"}
    assert docker.by_name == []


def test_first_use_cleanup_runs_once(docker):
    existing(docker)
    sb = make()

    async def go():
        await sb.exec("true")
        await sb.exec("true")
    asyncio.run(go())
    assert sum(c[1] == "ps" for c in docker.calls) == 1
    assert sum(c[1:3] == ["network", "inspect"] and c[-1] == EGRESS for c in docker.calls) == 1


def test_removing_a_session_removes_its_containers_and_proxy_network(docker):
    sb = make()
    asyncio.run(sb.exec("true"))
    leave_attached(docker, docker.current())
    stray = existing(docker, "exited")
    asyncio.run(sb.remove())
    assert docker.session_containers() == [] and stray not in docker.containers
    assert docker.net(EGRESS) is None
    assert docker.attachments(docker.ctr(PROXY)) == {"harness-egress"}


def test_a_stale_proxy_network_is_replaced(docker):
    sb = make()
    asyncio.run(sb.ensure_running())
    stale = docker.add_network(EGRESS, labels={"agent-harness.egress": "s1"})
    asyncio.run(docker.answer(["docker", "network", "connect", stale, docker.ctr(PROXY)]))
    asyncio.run(sb.exec("curl https://pkg.example", network=True))
    assert docker.execs[-1]["networks"] == {"harness-sandbox", EGRESS}
    assert len(creates(docker, EGRESS)) == 2 and ["docker", "network", "rm", stale] in docker.calls


def test_a_proxy_network_name_held_by_another_owner_is_left_alone(docker):
    sb = make()
    asyncio.run(sb.ensure_running())
    foreign = docker.add_network(EGRESS, labels={"someone.else": "x"})
    with pytest.raises(sandbox.SandboxUnavailable, match="not this session's proxy network"):
        asyncio.run(sb.exec("curl https://pkg.example", network=True))
    assert foreign in docker.networks and docker.execs == []


def test_two_sessions_with_network_at_once_cannot_reach_each_other(docker):
    """Both commands run at the same moment. No network they sit on holds the other session's container, except
    harness-sandbox, where ICC is off."""
    barrier, waiting = asyncio.Event(), []

    async def overlap(args):
        waiting.append(args)
        if len(waiting) == 2:
            barrier.set()
        await asyncio.wait_for(barrier.wait(), scaled(30))
        return await docker.answer(args)
    docker.hook = lambda args: overlap(args) if args[1] == "exec" else None

    async def go():
        await asyncio.gather(make("s1").exec("curl https://a.example", network=True),
                             make("s2").exec("curl https://b.example", network=True))
    asyncio.run(go())
    snap = {run["name"].rsplit("-", 1)[0]: run["networks"] for run in docker.execs}
    assert snap["harness-s1"] == {"harness-sandbox", EGRESS}
    assert snap["harness-s2"] == {"harness-sandbox", "harness-sandbox-egress-s2"}
    assert snap["harness-s1"] & snap["harness-s2"] == {"harness-sandbox"}
    sandbox_net = docker.networks[docker.net("harness-sandbox")]
    assert sandbox_net["internal"] and sandbox_net["options"]["com.docker.network.bridge.enable_icc"] == "false"


def test_two_sessions_never_share_a_proxy_network_name():
    cfg = SandboxConfig()
    assert sandbox.egress_network(cfg, "s1") != sandbox.egress_network(cfg, "s2")
    assert sandbox.egress_network(cfg, "s1") != cfg.proxy_network


@pytest.mark.parametrize("proxy", ["exited", None])
def test_a_missing_proxy_fails_closed(docker, proxy):
    cid = docker.ctr(PROXY)
    if proxy is None:
        docker.containers.pop(cid)
    else:
        asyncio.run(docker.answer(["docker", "stop", cid]))
    sb = make()
    with pytest.raises(sandbox.SandboxUnavailable) as e:
        asyncio.run(sb.exec("pip install six", network=True))
    assert "harness-egress-sandbox" in str(e.value)
    assert "docker compose -f ops/egress/compose.yaml up -d --build sandbox" in str(e.value)
    assert docker.execs == []
    assert not [c for c in docker.calls if c[1:3] == ["network", "connect"]]
    assert docker.attachments(docker.current()) == {"harness-sandbox"}


def test_a_missing_proxy_network_step_fails_closed(docker):
    fail(docker, lambda a: a[1:3] == ["network", "connect"], (1, "", "Error response from daemon: network not found"))
    with pytest.raises(sandbox.SandboxUnavailable, match="could not enable network: .*not found"):
        asyncio.run(make().exec("pip install six", network=True))
    assert docker.execs == []
    assert not egress_calls(docker.calls)


def test_a_failed_network_create_fails_closed(docker):
    fail(docker, lambda a: a[1:3] == ["network", "create"] and a[-1] == EGRESS,
         (1, "", "could not find an available, non-overlapping IPv4 address pool"))
    with pytest.raises(sandbox.SandboxUnavailable, match="non-overlapping"):
        asyncio.run(make().exec("pip install six", network=True))
    assert docker.execs == []


def test_a_missing_proxy_fails_the_setup_command_without_running_it(docker):
    docker.containers.pop(docker.ctr(PROXY))
    events = []
    asyncio.run(make(setup="pip install -e .", on_event=lambda t, d: events.append(d)).exec("pytest"))
    assert [run["command"] for run in docker.execs] == ["pytest"]
    assert events[0]["ok"] is False and "ops/egress/compose.yaml" in events[0]["detail"]


def test_the_internal_sandbox_network_is_unchanged(docker):
    docker.networks.pop(docker.net("harness-sandbox"))
    asyncio.run(sandbox.ensure_networks(SandboxConfig()))
    create = next(c for c in docker.calls if c[-1] == "harness-sandbox")
    assert create[:4] == ["docker", "network", "create", "--internal"]
    assert "com.docker.network.bridge.enable_icc=false" in create
    net = docker.networks[docker.net("harness-sandbox")]
    assert net["internal"] and net["options"]["com.docker.network.bridge.enable_icc"] == "false"


def test_both_sandbox_networks_get_no_host_address(docker):
    """The session network and each network command's own proxy network are created internal with both gateway
    options."""
    docker.networks.pop(docker.net("harness-sandbox"))
    asyncio.run(make().exec("curl https://pkg.example", network=True))
    for name in ("harness-sandbox", EGRESS):
        create, = creates(docker, name)
        assert "--internal" in create
        assert GATEWAY <= {create[i + 1] for i, a in enumerate(create) if a == "-o"}, create


@pytest.mark.parametrize("step", ["sandbox network", "egress network"])
def test_a_rejected_gateway_option_fails_closed(docker, step):
    """An engine that refuses the gateway option (older than 28.0) fails the command with SandboxUnavailable naming
    the option. Nothing creates the network again without it, and nothing runs."""
    target = "harness-sandbox" if step == "sandbox network" else EGRESS
    fail(docker, lambda a: a[1:3] == ["network", "create"] and a[-1] == target, (1, "", REJECTED))
    if step == "sandbox network":
        docker.networks.pop(docker.net("harness-sandbox"))
    with pytest.raises(sandbox.SandboxUnavailable, match="gateway_mode_ipv4=isolated") as raised:
        asyncio.run(make().exec("curl https://pkg.example", network=True))
    assert "invalid gateway mode" in str(raised.value) and "28.0" in str(raised.value)
    assert docker.execs == []
    made = [c for c in docker.calls if c[1:3] == ["network", "create"] and c[-1].startswith("harness-sandbox")]
    assert made and all(GATEWAY <= set(c) for c in made), made
    if step == "sandbox network":
        assert not [c for c in docker.calls if c[1] == "create"]
    else:
        assert docker.attachments(docker.current()) == {"harness-sandbox"}


@pytest.mark.parametrize("step", ["sandbox network", "egress network"])
@pytest.mark.parametrize("built", ["no options", "gateway kept"])
def test_a_create_that_succeeds_without_the_options_fails_closed(docker, step, built):
    """A create the engine accepts but builds without the gateway options, or with a gateway address despite them, is
    caught by the inspection that follows every create: SandboxUnavailable names the option, the session container
    joins nothing and nothing runs."""
    target = "harness-sandbox" if step == "sandbox network" else EGRESS

    def hook(args):
        if args[1:3] == ["network", "create"] and args[-1] == target:
            code, out, err = docker._network("create", args[3:], args)
            net = docker.networks[out.strip()]
            if built == "no options":
                for opt in GATEWAY:
                    net["options"].pop(opt.split("=")[0], None)
            net["gateway"] = "172.30.0.1"
            return code, out, err
        return None
    docker.hook = hook
    if step == "sandbox network":
        docker.networks.pop(docker.net("harness-sandbox"))
    with pytest.raises(sandbox.SandboxUnavailable, match="gateway_mode_ipv4=isolated"):
        asyncio.run(make().exec("curl https://pkg.example", network=True))
    assert docker.execs == []
    if step == "sandbox network":
        assert not [c for c in docker.calls if c[1] == "create"]
    else:
        assert not [c for c in docker.calls if c[1:3] == ["network", "connect"]]


@pytest.mark.parametrize("version, why", [("27.5.1", "too old"), ("", "could not read"), ("dev", "could not read")])
def test_the_engine_version_is_enforced_before_any_network_is_made(docker, version, why):
    """Below 28.0, or with no readable version, the command fails before any network is created, even on an engine
    that would echo the options back on inspection."""
    docker.version = version
    docker.networks.pop(docker.net("harness-sandbox"))
    with pytest.raises(sandbox.SandboxUnavailable, match=why):
        asyncio.run(make().exec("curl https://pkg.example", network=True))
    assert not [c for c in docker.calls if c[1:3] == ["network", "create"]]
    assert docker.execs == []


def test_the_engine_version_is_also_checked_before_a_per_command_network(docker):
    sb = make()
    sandbox._engine_checked = True
    asyncio.run(sb.ensure_running())
    sandbox._engine_checked = False
    docker.version = "27.5.1"
    with pytest.raises(sandbox.SandboxUnavailable, match="too old"):
        asyncio.run(sb.exec("curl https://pkg.example", network=True))
    assert not creates(docker, EGRESS)


def test_the_engine_is_checked_once_per_process(docker):
    async def go():
        await make("s1").exec("true", network=True)
        await make("s2").exec("true", network=True)
    asyncio.run(go())
    assert sum(c[1] == "version" for c in docker.calls) == 1


def test_a_sandbox_network_made_at_the_same_moment_is_checked_not_trusted(docker):
    """`already exists` from the create is not success: the network found is inspected, and one without the gateway
    options is refused."""
    def hook(args):
        if args[1:3] == ["network", "create"] and args[-1] == "harness-sandbox" and docker.net("harness-sandbox") is None:
            docker.add_network("harness-sandbox", options={"com.docker.network.bridge.enable_icc": "false"})
        return None
    docker.hook = hook
    docker.networks.pop(docker.net("harness-sandbox"))
    with pytest.raises(sandbox.SandboxUnavailable, match="harness sandbox migrate-network"):
        asyncio.run(sandbox.ensure_networks(SandboxConfig()))


def old_install(docker: FakeEngine) -> str:
    """A sandbox network created before the gateway options, in place of the verified one."""
    docker.networks.pop(docker.net("harness-sandbox"))
    return docker.add_network("harness-sandbox", options={"com.docker.network.bridge.enable_icc": "false"})


DESTRUCTIVE = (["network", "disconnect"], ["network", "rm"], ["network", "create"], ["network", "connect"])


@pytest.mark.parametrize("path", ["new container", "running container", "stopped container"])
def test_an_existing_sandbox_network_without_the_options_is_refused(docker, path):
    """The daemon never recreates it: a session that would run on it fails with SandboxUnavailable naming the
    migration command, and nothing runs. The network and other sessions' containers are left as they are; only this
    session's own container from an earlier process is removed, by its ID."""
    old_install(docker)
    other = existing(docker, session="other")
    mine = existing(docker, "running" if path == "running container" else "exited") if path != "new container" else None
    with pytest.raises(sandbox.SandboxUnavailable, match="harness sandbox migrate-network") as raised:
        asyncio.run(make().exec("pytest"))
    assert "gateway_mode_ipv4=isolated" in str(raised.value)
    assert docker.execs == []
    assert other in docker.containers and mine not in docker.containers   # only this session's own, by its ID
    assert not [c for c in docker.calls if c[1:3] in DESTRUCTIVE and "harness-sandbox" in c]
    assert not [c for c in docker.calls if c[1] in ("create", "start")]
    assert [c for c in docker.calls if c[1] == "rm"] == ([["docker", "rm", "-f", mine]] if mine else [])


@pytest.mark.parametrize("problem", ["no label", "gateway", "not internal", "icc on"])
def test_only_a_verified_network_is_trusted(docker, problem):
    net = docker.networks[docker.net("harness-sandbox")]
    if problem == "no label":
        net["labels"] = {}
    elif problem == "gateway":
        net["gateway"] = "172.30.0.1"
    elif problem == "not internal":
        net["internal"] = False
    else:
        net["options"].pop("com.docker.network.bridge.enable_icc")
    with pytest.raises(sandbox.SandboxUnavailable, match="harness sandbox migrate-network"):
        asyncio.run(make().exec("pytest"))
    assert docker.execs == []


def test_an_old_per_command_network_is_removed_and_never_joined(docker):
    """A per-command proxy network left from before the gateway options is not reused or joined: it is removed by
    its ID and the command gets a new one."""
    cid = existing(docker)
    old = docker.add_network(EGRESS, labels={"agent-harness.egress": "s1"})
    asyncio.run(docker.answer(["docker", "network", "connect", old, docker.ctr(PROXY)]))
    sb = make()
    asyncio.run(sb.exec("curl https://pkg.example", network=True))
    assert ["docker", "network", "rm", old] in docker.calls and old not in docker.networks
    assert not [c for c in docker.calls if c[1:3] == ["network", "connect"] and c[3] == old and c[-1] == cid]
    assert docker.execs[-1]["networks"] == {"harness-sandbox", EGRESS}


def test_the_network_check_runs_once_per_process(docker):
    sb = make()

    async def go():
        await sb.exec("true")
        await sb.exec("true")
        await make("s2").exec("true")
    asyncio.run(go())
    inspects = [c for c in docker.calls if c[1:3] == ["network", "inspect"] and c[-1] == "harness-sandbox"]
    # The first use, then two per new container (its create path and its pre-start check); none per command.
    assert docker.verbs().count("create") == 2 and len(inspects) == 1 + 2 * 2


def inspection(**override) -> str:
    info = {"Name": "harness-sandbox", "Id": "abc", "Driver": "bridge", "Internal": True,
            "Options": {"com.docker.network.bridge.enable_icc": "false",
                        "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                        "com.docker.network.bridge.gateway_mode_ipv6": "isolated"},
            "Labels": {sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE}, "IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}]}}
    info.update(override)
    return json.dumps([info])


@pytest.mark.parametrize("answer, ok, word", [
    ((0, inspection()), True, "no host address"),
    ((0, inspection(Options={"com.docker.network.bridge.enable_icc": "false"}, Labels={})), False,
     "harness sandbox migrate-network"),
    ((0, inspection(IPAM={"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]})), False,
     "gateway address"),
    ((0, inspection(Internal=False)), False, "not internal"),
    ((0, "not json"), False, "could not read"),
    ((1, "Error response from daemon: network harness-sandbox not found"), True, "not created yet"),
    ((1, "Error: No such network: harness-sandbox"), True, "not created yet"),
    ((127, "Command '['docker', 'network', 'inspect', 'harness-sandbox']' timed out after 20 seconds"), False,
     "could not inspect"),
    ((1, "Error response from daemon: authorization denied by plugin authz: network inspect is not allowed"), False,
     "authorization denied"),
    ((1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"), False,
     "could not inspect"),
], ids=["isolated", "old-network", "gateway", "not-internal", "unreadable", "not-found", "no-such-network", "timeout",
        "authorization", "daemon-down"])
def test_doctor_reports_a_sandbox_network_without_the_option(monkeypatch, capsys, answer, ok, word):
    seen = []

    def run(args, timeout=20):
        seen.append(args)
        return answer
    monkeypatch.setattr(doctor, "run", run)
    report = doctor.Report()
    doctor.check_sandbox_network(report, SimpleNamespace(sandbox=SandboxConfig()))
    out = capsys.readouterr().out
    assert seen == [["docker", "network", "inspect", "harness-sandbox"]]
    assert "Sandbox network" in out and word in out and (report.failed == 0) is ok


@pytest.mark.parametrize("version, ok", [("29.7.1", True), ("28.0.0", True), ("27.5.1", False), ("", False)])
def test_doctor_needs_docker_28(monkeypatch, capsys, version, ok):
    monkeypatch.setattr(doctor, "run", lambda args, timeout=20: (0, version) if args[1] == "version" else (0, "x"))
    monkeypatch.setattr(doctor, "check_sandbox_network", lambda r, cfg: None)
    monkeypatch.setattr(doctor, "check_cli_networks", lambda r, cfg: None)
    monkeypatch.setattr(doctor, "check_sandbox_proxy", lambda r, cfg: None)
    monkeypatch.setattr("harness.snippets.LANGUAGES", {})
    report = doctor.Report()
    doctor.check_docker(report, SimpleNamespace(sandbox=SandboxConfig(), profile="full"))
    out = capsys.readouterr().out
    assert ("28.0 or newer" not in out) is ok


def test_doctor_checks_the_sandbox_network(monkeypatch):
    checked = []
    monkeypatch.setattr(doctor, "run", lambda args, timeout=20: (0, "29.7.1"))
    monkeypatch.setattr(doctor, "check_sandbox_network", lambda r, cfg: checked.append("network"))
    monkeypatch.setattr(doctor, "check_cli_networks", lambda r, cfg: checked.append("cli networks"))
    monkeypatch.setattr(doctor, "check_sandbox_proxy", lambda r, cfg: checked.append("proxy"))
    doctor.check_docker(doctor.Report(), SimpleNamespace(sandbox=SandboxConfig(), profile="full"))
    assert checked == ["network", "cli networks", "proxy"]


# A container's own attachments decide whether it may run a command, on every use.

@pytest.mark.parametrize("state", ["running", "exited"])
def test_a_container_left_on_an_old_network_is_recreated_after_a_configured_name_change(docker, state):
    """The old network keeps its container; the session's configured network is now another, fresh one. The
    container is removed and a new one created on the configured network before anything runs: no command runs on
    the old network."""
    old_net = old_install(docker)
    old = existing(docker, state)
    cfg = sandbox_for_project(SandboxConfig(), {"network": "harness-sandbox-2"})
    sb = sandbox.Sandbox("s1", Path("."), cfg)
    assert asyncio.run(sb.exec("pytest"))[0] == 0
    verbs = docker.verbs()
    assert verbs.index("rm") < verbs.index("create") < verbs.index("exec")
    assert old not in docker.containers and ["docker", "start", old] not in docker.calls
    runs_only_on(docker, "harness-sandbox-2")
    assert not docker.members(old_net)


@pytest.mark.parametrize("layout", ["no network", "same name, other ID", "extra network", "made by name",
                                    "unlabelled", "unreadable"])
def test_a_container_not_on_exactly_the_verified_network_is_recreated(docker, layout):
    """This process's own running container, changed between two commands: off the verified network's full ID
    (left off by a failed maintenance step, on a network of the same name that was replaced, on a second network,
    made for the network's name rather than its ID, without its sandbox label, or whose inspection can't be read).
    It is never admitted: it is removed by its ID, and a new one is created before the command runs."""
    sb = make()
    asyncio.run(sb.exec("true"))
    old = docker.current()
    c = docker.containers[old]
    if layout == "no network":
        asyncio.run(docker.answer(["docker", "network", "disconnect", "-f", "harness-sandbox", old]))
    elif layout == "same name, other ID":
        c["nets"]["harness-sandbox"] = full_id("the replaced network")
    elif layout == "extra network":
        other = docker.add_network("other")
        asyncio.run(docker.answer(["docker", "network", "connect", other, old]))
    elif layout == "made by name":
        c["mode"] = "harness-sandbox"
    elif layout == "unlabelled":
        c["labels"]["agent-harness.sandbox"] = "another-session"
    calls, execs = len(docker.calls), len(docker.execs)
    if layout == "unreadable":
        seen = []

        def garble(args):
            if args[1:3] == ["container", "inspect"] and args[-1] == old and not seen:
                seen.append(args)
                return 0, "not json", ""
            return None
        docker.hook = garble
        with pytest.raises(sandbox.SandboxUnavailable, match="could not read the inspection"):
            asyncio.run(sb.exec("pytest"))
        docker.hook = None
        assert len(docker.execs) == execs and old not in docker.containers
        assert ["docker", "rm", "-f", old] in docker.calls[calls:]
        return
    assert asyncio.run(sb.exec("pytest"))[0] == 0
    verbs = docker.verbs()[calls:]
    assert ["docker", "rm", "-f", old] in docker.calls[calls:]
    assert verbs.index("rm") < verbs.index("create") < verbs.index("exec")
    assert old not in docker.containers and docker.execs[-1]["container"] != old
    runs_only_on(docker, "harness-sandbox")


def test_the_attachment_check_runs_before_every_command(docker):
    """Not only on first use: a container moved onto another network between two commands is removed and a new one
    created."""
    sb = make()
    asyncio.run(sb.exec("true"))
    first = docker.current()
    other = docker.add_network("other")
    asyncio.run(docker.answer(["docker", "network", "connect", other, first]))
    asyncio.run(sb.exec("true"))
    assert docker.verbs().count("create") == 2 and first not in docker.containers
    runs_only_on(docker, "harness-sandbox")


def test_a_container_that_cannot_be_removed_runs_nothing(docker):
    old = existing(docker)
    docker.containers[old]["mode"] = "harness-sandbox"   # not admitted
    fail(docker, lambda a: a[1] == "rm", (1, "", "Error response from daemon: removal of container is already in progress"))
    with pytest.raises(sandbox.SandboxUnavailable, match="could not remove sandbox container"):
        asyncio.run(make().exec("pytest"))
    assert docker.execs == [] and "create" not in docker.verbs()


@pytest.mark.parametrize("failure", ["proxy missing", "container on a third network", "connect not found"])
def test_a_network_command_runs_only_when_docker_shows_the_expected_attachments(docker, failure):
    """After the connects, what Docker reports decides: the proxy on the command's network, and the session
    container on exactly its sandbox network and that one. A connect error is a failure, whatever it says."""
    sb = make()
    asyncio.run(sb.ensure_running())
    cid, proxy = docker.current(), docker.ctr(PROXY)

    def hook(args):
        if args[1:3] != ["network", "connect"] or docker.networks.get(args[3], {}).get("name") != EGRESS:
            return None
        if failure == "connect not found" and args[-1] == cid:
            return 1, "", f"Error response from daemon: network {args[3]} not found"
        result = docker._network("connect", args[3:], args)
        if failure == "proxy missing" and args[-1] == proxy:
            docker.containers[proxy]["endpoints"].discard(args[3])
            docker.containers[proxy]["nets"].pop(EGRESS)
        if failure == "container on a third network" and args[-1] == cid:
            docker.containers[cid]["endpoints"].add(docker.add_network("other"))
            docker.containers[cid]["nets"]["other"] = docker.net("other")
        return result
    docker.hook = hook
    with pytest.raises(sandbox.SandboxUnavailable, match="could not enable network|was not running on exactly"):
        asyncio.run(sb.exec("curl https://pkg.example", network=True))
    assert docker.execs == []


def test_a_misleading_already_exists_on_connect_is_a_failure(docker):
    sb = make()
    asyncio.run(sb.ensure_running())
    cid = docker.current()
    fail(docker, lambda a: a[1:3] == ["network", "connect"] and a[-1] == cid,
         (1, "", f"endpoint with name {cid} already exists in network {EGRESS}"))
    with pytest.raises(sandbox.SandboxUnavailable, match="could not enable network"):
        asyncio.run(sb.exec("curl https://pkg.example", network=True))
    assert docker.execs == []


# Not-found is Docker's exact answer for the resource asked about, nothing else.

@pytest.mark.parametrize("text, found", [
    ("Error response from daemon: network harness-sandbox not found", True),
    ("[]\nError response from daemon: network harness-sandbox not found", True),
    ("Error: No such network: harness-sandbox", True),
    ("Error response from daemon: network other not found", False),
    ("Error response from daemon: authorization denied by plugin authz: network policy not found", False),
    ("Error response from daemon: No such container: harness-sandbox", False),
    ("Error response from daemon: network harness-sandbox not found\nerror: permission denied", False),
    ("error: no such object: harness-sandbox", False),
    ("", False),
], ids=["daemon", "with-empty-list", "cli", "other-network", "policy-not-found", "container", "mixed", "object",
        "empty"])
def test_only_dockers_exact_network_not_found_counts(text, found):
    assert sandbox.network_not_found(text, "harness-sandbox") is found


@pytest.mark.parametrize("text, found", [
    ("Error response from daemon: No such container: harness-s1", True),
    ("Error: No such container: harness-s1", True),
    ("Error response from daemon: network harness-s1 not found", False),
    ("Error response from daemon: No such container: harness-s2", False),
    ("Error response from daemon: No such container: harness-s1\nError: boom", False),
])
def test_only_dockers_exact_container_not_found_counts(text, found):
    assert sandbox.container_not_found(text, "harness-s1") is found


def test_an_unrelated_not_found_from_inspect_is_an_error_not_a_missing_network(docker):
    fail(docker, lambda a: a[1:3] == ["network", "inspect"],
         (1, "", "Error response from daemon: authorization denied by plugin authz: network policy not found"))
    with pytest.raises(sandbox.SandboxUnavailable, match="could not inspect network harness-sandbox"):
        asyncio.run(sandbox.inspect_network("harness-sandbox"))


def test_an_unrelated_not_found_from_a_container_inspect_is_an_error(docker):
    cid = full_id("x")
    fail(docker, lambda a: a[1:3] == ["container", "inspect"],
         (1, "", f"Error response from daemon: authorization denied by plugin authz: No such container: {cid}"))
    with pytest.raises(sandbox.SandboxUnavailable, match="could not inspect container"):
        asyncio.run(sandbox.inspect_container(cid))


@pytest.mark.parametrize("stays", [False, True])
def test_cleanup_removes_a_left_over_container_and_proxy_network_by_id(monkeypatch, caplog, stays):
    """The sweep removes a dead session's container (labelled as this install's) by its full ID and the proxy network a crashed command left, by
    the network's ID with its members taken off first, checked by inspecting it afterwards; one that stays is logged
    for the next sweep. A container labelled as another install's is left alone."""
    docker = install(monkeypatch)
    ours = {"agent-harness.session": "gone1", "agent-harness.sandbox": "gone1",
            "agent-harness.install": sandbox.install_identity(Path("."))}
    gone = existing(docker, "exited", session="gone1", labels=ours)
    theirs = existing(docker, "exited", session="gone1", labels={"agent-harness.session": "gone1",
                                                                 "agent-harness.install": "another-install"})
    net = leave_attached(docker, existing(docker, "running", session="gone1", labels=ours), session="gone1")
    member = next(iter(docker.members(net) - {docker.ctr(PROXY)}))
    if stays:
        fail(docker, lambda a: a[1:3] == ["network", "rm"])
    monkeypatch.setattr(maintenance, "run_cmd", docker)
    service = SimpleNamespace(
        cfg=SimpleNamespace(fake_model=None, cleanup=SimpleNamespace(container_idle_hours=24), sandbox=SandboxConfig(),
                            data_dir=Path(".")),
        db=SimpleNamespace(sessions=SimpleNamespace(get_session=lambda sid: None), unread_apps=dict, app_of=lambda sid: ""),
        runner=SimpleNamespace(_sandboxes={}))
    report = {"containers_removed": []}
    asyncio.run(maintenance.Maintenance._containers(service, time.time(), report))
    assert ["docker", "rm", "-f", gone] in docker.calls and ["docker", "rm", "-f", member] in docker.calls
    assert theirs in docker.containers   # another install's, on the same engine
    assert ["docker", "network", "disconnect", "-f", net, docker.ctr(PROXY)] in docker.calls
    assert ["docker", "network", "rm", net] in docker.calls
    assert (net in docker.networks) is stays
    assert ("could not remove the proxy network of harness-gone1" in caplog.text) is stays
    assert docker.by_name == []


def sweep(monkeypatch, docker: FakeEngine, sessions: dict) -> dict:
    """Run the maintenance container pass against `docker`, with `sessions` ({id: session row}) as this install's
    database."""
    monkeypatch.setattr(maintenance, "run_cmd", docker)
    service = SimpleNamespace(
        cfg=SimpleNamespace(fake_model=None, cleanup=SimpleNamespace(container_idle_hours=24), sandbox=SandboxConfig(),
                            data_dir=Path(".")),
        db=SimpleNamespace(sessions=SimpleNamespace(get_session=sessions.get), unread_apps=dict, app_of=lambda sid: ""),
        runner=SimpleNamespace(_sandboxes={}))
    report = {"containers_removed": []}
    asyncio.run(maintenance.Maintenance._containers(service, time.time(), report))
    return report


def test_the_sweep_leaves_an_unlabelled_container_of_an_unknown_session_alone(monkeypatch, caplog):
    """A container without the install label whose session this install does not know may belong to another install
    on the same engine (one whose containers carry no install label), so the sweep leaves it running and logs it."""
    docker = install(monkeypatch)
    theirs = docker.add_container("harness-elsewhere-0123456789ab", "harness-sandbox",
                                  labels={"agent-harness.session": "elsewhere", "agent-harness.sandbox": "elsewhere"})
    caplog.set_level("INFO", logger="harness.maintenance")
    report = sweep(monkeypatch, docker, {})
    assert theirs in docker.containers and docker.containers[theirs]["state"] == "running"
    assert not [c for c in docker.calls if c[1] == "rm"] and report["containers_removed"] == []
    assert "harness-elsewhere-0123456789ab" in caplog.text


def test_the_sweep_still_removes_an_unlabelled_idle_container_of_a_known_session(monkeypatch):
    """A container from before the install label, of a session this install knows that has been idle past the limit,
    is still removed by its full ID."""
    docker = install(monkeypatch)
    old = docker.add_container("harness-old1-0123456789ab", "harness-sandbox", state="exited",
                               labels={"agent-harness.session": "old1", "agent-harness.sandbox": "old1"})
    report = sweep(monkeypatch, docker, {"old1": {"status": "done", "updated_at": time.time() - 48 * 3600}})
    assert ["docker", "rm", "-f", old] in docker.calls and old not in docker.containers
    assert report["containers_removed"] == ["harness-old1-0123456789ab"]


# One admission check before anything starts or runs in a session container, and every call after a container's
# creation names its full ID.

def test_a_new_container_is_created_stopped_on_the_network_id_and_checked_before_it_starts(docker):
    """Nothing runs before the check: the container is made with `docker create` (never `run`) on the verified
    network's full ID, Docker's view of it is checked, and only then is it started by its ID."""
    net = docker.net("harness-sandbox")
    asyncio.run(make().exec("true"))
    cid = docker.current()
    verbs = docker.verbs()
    assert "run" not in verbs
    create = next(c for c in docker.calls if c[1] == "create")
    assert create[create.index("--network") + 1] == net and sandbox.FULL_ID.fullmatch(net)
    i_create, i_start = verbs.index("create"), verbs.index("start")
    checks = [c for c in docker.calls[i_create + 1:i_start]]
    assert ["docker", "container", "inspect", cid] in checks
    assert ["docker", "network", "inspect", "harness-sandbox"] in checks
    assert docker.calls[i_start] == ["docker", "start", cid]
    assert ["docker", "container", "inspect", cid] in docker.calls[i_start + 1:verbs.index("exec")]
    assert docker.containers[cid]["mode"] == net


def test_a_network_replaced_before_the_start_starts_nothing(docker):
    """Docker joins a container that never ran to its network by name. If the network of that name is no longer
    the verified ID when the container would start, nothing starts: the container is removed."""
    def replace_after_create(args):
        if args[1] == "create":
            answer = docker._create(args[2:])
            old = docker.net("harness-sandbox")
            docker.networks.pop(old)
            docker.add_network("harness-sandbox", options={"com.docker.network.bridge.enable_icc": "false"},
                               labels={sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE})
            return answer
        return None
    docker.hook = replace_after_create
    with pytest.raises(sandbox.PlacementError, match="changed before the container started"):
        asyncio.run(make().exec("true"))
    assert "start" not in docker.verbs() and docker.execs == []
    assert docker.session_containers() == []


def test_a_created_container_not_placed_as_asked_is_removed_unstarted(docker):
    def elsewhere(args):
        if args[1] == "create":
            answer = docker._create(args[2:])
            cid = answer[1].strip()
            docker.containers[cid]["nets"] = {"other": ""}
            return answer
        return None
    docker.hook = elsewhere
    with pytest.raises(sandbox.SandboxUnavailable):
        asyncio.run(make().exec("true"))
    assert "start" not in docker.verbs() and docker.session_containers() == []


# What runs before the post-start check is only the image's own idle command; nothing is exec'd until it passes.

def test_a_network_replaced_at_the_start_is_caught_by_the_post_start_check(docker):
    """The network of that name is replaced while the container starts, so Docker joins it to the new one. Only the
    container's own idle command has run: the check after the start sees the unexpected network ID, the container is
    removed by its ID, and no command, setup included, runs in it."""
    def replace_at_start(args):
        if args[1] == "start":
            old = docker.net("harness-sandbox")
            docker.networks.pop(old)
            docker.add_network("harness-sandbox", options={"com.docker.network.bridge.enable_icc": "false"},
                               labels={sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE})
        return None
    docker.hook = replace_at_start
    sb = make(setup="pip install -e .")
    with pytest.raises(sandbox.PlacementError, match="after its start"):
        asyncio.run(sb.exec("true"))
    create = next(c for c in docker.calls if c[1] == "create")
    cid = docker.calls[docker.verbs().index("start")][-1]
    assert create[-3:] == [SandboxConfig().image, "sleep", "infinity"] and "--init" in create
    assert ["docker", "rm", "-f", cid] in docker.calls and docker.session_containers() == []
    assert docker.execs == [] and "harness-sandbox" not in sandbox._networks_checked
    docker.hook = None
    with pytest.raises(sandbox.SandboxUnavailable):   # the replaced network is checked again, and refused
        asyncio.run(sb.exec("true"))
    assert docker.execs == [] and docker.session_containers() == []


def test_an_empty_network_id_after_the_start_removes_the_container(docker):
    def unattached(args):
        if args[1] == "start":
            answer = docker._start(args[-1])
            docker.containers[args[-1]]["nets"]["harness-sandbox"] = ""
            return answer
        return None
    docker.hook = unattached
    with pytest.raises(sandbox.PlacementError, match="after its start"):
        asyncio.run(make().exec("true"))
    assert docker.execs == [] and docker.session_containers() == []
    assert docker.verbs().count("rm") == 1


@pytest.mark.parametrize("removable", [True, False])
@pytest.mark.parametrize("when", ["before the start", "after the start", "running"])
def test_an_unreadable_inspection_removes_the_container_and_fails_closed(docker, when, removable):
    """Any inspection of the session container that Docker does not answer readably removes that container by its
    ID and fails the call. If the removal fails too, the container stays marked: the next call removes it before
    anything else, then creates a new one and runs the project setup in it."""
    sb = make(setup="pip install -e .")
    if when == "running":
        asyncio.run(sb.exec("true"))
    starts = docker.verbs().count("start")
    seen = []

    def unreadable(args):
        if args[1:3] == ["container", "inspect"] and args[-1] in docker.session_containers() and not seen and \
                docker.verbs().count("start") == starts + (when == "after the start"):
            seen.append(args[-1])
            return 1, "", "Error response from daemon: inspection unavailable"
        if not removable and args[1] == "rm" and args[-1] in seen:
            return 1, "", "Error response from daemon: removal of container is already in progress"
        return None
    docker.hook = unreadable
    execs = len(docker.execs)
    with pytest.raises(sandbox.SandboxUnavailable, match="inspection unavailable"):
        asyncio.run(sb.exec("main marker"))
    cid, = seen
    assert len(docker.execs) == execs and ["docker", "rm", "-f", cid] in docker.calls
    assert (cid in docker.containers) is not removable
    if not removable:
        assert docker.containers[cid]["state"] != "running"   # killed by its ID when it could not be removed
    docker.hook = None
    calls = len(docker.calls)
    assert asyncio.run(sb.exec("main marker"))[0] == 0
    assert cid not in docker.containers and ["docker", "start", cid] not in docker.calls[calls:]
    new = docker.current()
    assert new != cid
    assert [e["command"] for e in docker.execs if e["container"] == new] == ["pip install -e .", "main marker"]


def test_a_raised_error_inspecting_the_held_container_removes_it(docker):
    """An inspection that fails with an error of its own (here the Docker client could not be started) is treated
    like an unreadable answer: the container is removed by its ID, nothing runs in the failed call, and the next call
    creates a new container and runs the project setup in it."""
    sb = make(setup="pip install -e .")
    asyncio.run(sb.exec("true"))
    cid = docker.current()
    seen = []

    def broken(args):
        if args[1:3] == ["container", "inspect"] and args[-1] == cid and not seen:
            seen.append(args)
            raise OSError("resource temporarily unavailable")
        return None
    docker.hook = broken
    execs = len(docker.execs)
    with pytest.raises(OSError):
        asyncio.run(sb.exec("main marker"))
    assert seen and len(docker.execs) == execs
    assert ["docker", "rm", "-f", cid] in docker.calls and cid not in docker.containers
    docker.hook = None
    assert asyncio.run(sb.exec("main marker"))[0] == 0
    new = docker.current()
    assert new != cid
    assert [e["command"] for e in docker.execs if e["container"] == new] == ["pip install -e .", "main marker"]


@pytest.mark.parametrize("which", ["the proxy by name", "the proxy by ID", "the new proxy network"])
def test_a_failed_proxy_inspection_removes_the_session_container(docker, which):
    """A network command whose inspection of the egress proxy (or of its new proxy network) fails runs nothing, and the
    session container is removed by its ID; the next command gets a new one. The proxy itself is left alone."""
    sb = make()
    asyncio.run(sb.exec("true"))
    cid, proxy = docker.current(), docker.ctr(PROXY)
    ref = PROXY if which == "the proxy by name" else proxy

    def broken(args):
        if which == "the new proxy network":
            hit = args[1:3] == ["network", "inspect"] and docker.networks.get(args[-1], {}).get("name") == EGRESS
        else:
            hit = args[1:3] == ["container", "inspect"] and args[-1] == ref
        return (1, "", "Error response from daemon: inspection unavailable") if hit else None
    docker.hook = broken
    execs = len(docker.execs)
    with pytest.raises(sandbox.SandboxUnavailable, match="inspection unavailable"):
        asyncio.run(sb.exec("pip download six", network=True))
    assert len(docker.execs) == execs
    assert ["docker", "rm", "-f", cid] in docker.calls and cid not in docker.containers
    assert proxy in docker.containers and not [c for c in docker.calls if c[1] == "rm" and c[-1] == proxy]
    docker.hook = None
    assert asyncio.run(sb.exec("true"))[0] == 0
    assert docker.current() != cid


@pytest.mark.parametrize("client_ends", [True, False])
def test_a_creation_cancelled_after_docker_made_the_container_is_settled_first(docker, client_ends):
    """A cancel that lands after Docker made the container, but before the daemon read its ID, leaves nothing behind:
    the next call finds that container by the name it was given, removes it by its full ID, and only then creates a
    new one. While the cancelled `docker create` client is not seen to end, no new container is made, and recovery
    still removes everything of this session it finds (by its label) before it reports the creation not settled."""
    sb = make()
    made = []

    async def create_then_hang(args):
        if args[1] == "create" and not made:
            made.append(docker._create(args[2:])[1].strip())
            await asyncio.Event().wait()
        return None
    docker.hook = create_then_hang
    if not client_ends:
        docker.outlives = lambda args: args[1] == "create"

    async def go():
        task = asyncio.ensure_future(sb.exec("true"))
        while not made:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        docker.hook = None
        calls = len(docker.calls)
        if not client_ends:
            with pytest.raises(sandbox.SandboxUnavailable, match="has not ended"):
                await sb.exec("true")
            assert "create" not in [c[1] for c in docker.calls[calls:]]
            with pytest.raises(sandbox.SandboxUnavailable, match="has not ended"):
                await sb.restart()
            return calls
        assert (await sb.exec("true"))[0] == 0
        return calls
    calls = asyncio.run(go())
    first, = made
    assert ["docker", "start", first] not in docker.calls and first not in [e["container"] for e in docker.execs]
    rest = docker.calls[calls:]
    assert first not in docker.containers and ["docker", "rm", "-f", first] in rest
    if not client_ends:
        return
    assert rest.index(["docker", "rm", "-f", first]) < [c[1] for c in rest].index("create")
    assert docker.current() != first


@pytest.mark.parametrize("kind", ["labelled by another install", "labelled by another install, this workspace",
                                  "unlabelled, another workspace", "named the old way, another workspace"])
def test_a_container_of_another_install_with_the_same_session_id_is_left_alone(docker, kind):
    """Two installs can share a Docker engine and a session ID (a restored copy of the session database, say).
    Only a container this install owns is ever removed: one carrying this install's label, or, for one made before
    containers carried it, one mounting this session's workspace. Another install's container survives."""
    other_net = docker.add_network("harness-sandbox-b", options=dict(SANDBOX_NET_OPTIONS),
                                   labels={sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE})
    labels = {"agent-harness.session": "s1", "agent-harness.sandbox": "s1"}
    name, workspace = "harness-s1-0123456789ab", "/srv/other-harness/workspaces/s1"
    if kind.startswith("labelled by another install"):
        labels["agent-harness.install"] = "another-install"
        workspace = None if kind.endswith("this workspace") else workspace   # the label decides, not the mount
    elif kind == "named the old way, another workspace":
        labels, name = {"agent-harness.session": "s1"}, "harness-s1"
    theirs = docker.add_container(name, "harness-sandbox-b", labels=labels, mode=other_net, workspace=workspace)
    sb = make()
    assert asyncio.run(sb.exec("true"))[0] == 0
    assert theirs in docker.containers and docker.containers[theirs]["state"] == "running"
    assert not [c for c in docker.calls if c[1] in ("rm", "kill", "stop", "start", "exec") and theirs in c]
    assert sb.container_id != theirs and docker.execs[-1]["container"] == sb.container_id


def test_the_run_end_stop_after_a_crash_removes_what_the_earlier_process_left(docker):
    """A daemon that restarted holds no container ID for the session, so the stop at the end of a recovered run (the
    runner marks its sandbox recovered, #1122) finds this install's containers of the session and removes each by its
    full ID."""
    asyncio.run(make().exec("true"))
    old = docker.current()
    assert docker.containers[old]["state"] == "running"
    sb = make()    # a new object, as after a crash
    sb.mark_recovered()
    asyncio.run(sb.stop())
    assert ["docker", "rm", "-f", old] in docker.calls and old not in docker.containers
    assert docker.by_name == []


def test_another_installs_proxy_network_with_the_same_session_id_is_left_alone(docker, caplog):
    """The session's proxy network is found by name, so another install with the same session ID can hold one. Its
    members are not this install's containers, so it is left alone (and logged), and the offline command still runs."""
    docker.add_network("harness-sandbox-b", options=dict(SANDBOX_NET_OPTIONS),
                       labels={sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE})
    theirs = docker.add_container("harness-s1-0123456789ab", "harness-sandbox-b", workspace="/srv/other-harness/s1",
                                  labels={**LABELS, "agent-harness.install": "another-install"})
    net = docker.add_network(EGRESS, options={o.split("=")[0]: "isolated" for o in GATEWAY},
                             labels={"agent-harness.egress": "s1", sandbox.OWNER_LABEL: sandbox.EGRESS_ROLE})
    for member in (theirs, docker.ctr(PROXY)):
        asyncio.run(docker.answer(["docker", "network", "connect", net, member]))
    caplog.set_level("INFO", logger="harness.sandbox")
    assert asyncio.run(make().exec("true"))[0] == 0
    assert net in docker.networks and docker.members(net) == {theirs, docker.ctr(PROXY)}
    assert not [c for c in docker.calls if c[1:3] in (["network", "disconnect"], ["network", "rm"]) and net in c]
    assert EGRESS in caplog.text


def test_a_container_left_by_an_earlier_process_is_never_adopted(docker):
    """A daemon restart forgets what it knew about its containers (one marked for removal, an exec client not seen
    to end), so a container an earlier process made is removed by its ID, even one placed exactly right, and the
    first command creates a new one."""
    old = existing(docker)
    sb = make(known=True, setup="pip install -e .")
    _, out = asyncio.run(sb.exec("true"))
    assert old not in docker.containers and ["docker", "rm", "-f", old] in docker.calls
    assert not [c for c in docker.calls if c[1] in ("start", "exec") and old in c]
    new = docker.current()
    assert new != old and "environment recreated" in out
    assert [e["command"] for e in docker.execs] == ["pip install -e .", "true"]


@pytest.mark.parametrize("how", ["idle stop", "run-end stop"])
def test_a_stopped_container_is_never_started_again(docker, how):
    """A container is always fresh from the image: one that was stopped is removed by its ID and the next command
    creates a new one (with the project setup and the recreation notice), so no container is started twice."""
    cfg = SandboxConfig(idle_stop_seconds=60) if how == "idle stop" else SandboxConfig()
    sb = make(cfg=cfg, setup="pip install -e .")
    asyncio.run(sb.exec("true"))
    first = docker.current()
    if how == "idle stop":
        assert asyncio.run(sb.stop_if_idle())
    else:
        asyncio.run(sb.stop())
    assert docker.containers[first]["state"] == "exited"
    _, out = asyncio.run(sb.exec("true"))
    assert first not in docker.containers and docker.calls.count(["docker", "start", first]) == 1
    new = docker.current()
    assert new != first and "environment recreated" in out
    assert [e["command"] for e in docker.execs if e["container"] == new] == ["pip install -e .", "true"]


def test_every_call_after_creation_names_the_full_container_id(docker):
    """Create, setup with its proxy network, offline and network commands, an idle stop and the replacement after it,
    recovery and removal: every start, exec, stop, rm and network connect or disconnect of a session container names its full ID,
    and every network connect, disconnect and rm names the network's full ID."""
    async def go():
        sb = make(project="web", setup="pip install -e .", cfg=SandboxConfig(idle_stop_seconds=600))
        await sb.exec("true")
        await sb.exec("pip download six", network=True)
        await sb.stop_if_idle()
        await sb.exec("true")
        sb._cancel_idle_timer()
        await sb.restart()
        await sb.exec("true", network=True)
        await sb.remove()
    asyncio.run(go())
    assert docker.by_name == []
    for call in docker.calls:
        if call[1] in ("start", "stop", "kill", "rm"):
            assert sandbox.FULL_ID.fullmatch(call[-1]), call
        elif call[1] == "exec":
            assert sandbox.FULL_ID.fullmatch(call[call.index("-w") + 2]), call
        elif call[1:3] in (["network", "connect"], ["network", "disconnect"]):
            assert sandbox.FULL_ID.fullmatch(call[-1]) and sandbox.FULL_ID.fullmatch(call[-2]), call
        elif call[1:3] == ["network", "rm"]:
            assert sandbox.FULL_ID.fullmatch(call[-1]), call
    assert "restart" not in docker.verbs() and "run" not in docker.verbs()


def test_a_name_is_never_given_to_a_second_container(docker):
    """Each container gets a name of its own: recreation after recovery, after a failed admission and after the
    disk watchdog never reuses one, and none is the session's old fixed name."""
    async def go():
        sb = make()
        await sb.exec("true")
        await sb.restart()
        await sb.exec("true")
        other = docker.add_network("other")
        await docker.answer(["docker", "network", "connect", other, docker.current()])
        await sb.exec("true")
        stopped, _ = await sb._halt(sb.container_id)
        assert stopped
        await sb.exec("true")
    asyncio.run(go())
    names = [c[c.index("--name") + 1] for c in docker.calls if c[1] == "create"]
    assert len(names) == 4 and len(set(names)) == 4 and "harness-s1" not in names
    assert all(n.startswith("harness-s1-") for n in names)


def test_a_container_named_the_old_way_is_removed_by_its_id(docker):
    """A container from a release that named it `harness-<session>` is removed by its ID and replaced."""
    old = docker.add_container("harness-s1", "harness-sandbox", labels={"agent-harness.session": "s1"})
    asyncio.run(make().exec("true"))
    assert ["docker", "rm", "-f", old] in docker.calls and old not in docker.containers
    assert docker.containers[docker.current()]["name"] != "harness-s1"


def test_no_container_an_earlier_process_made_is_kept(docker):
    first, second = existing(docker), existing(docker, "exited")
    asyncio.run(make().exec("true"))
    assert first not in docker.containers and second not in docker.containers
    assert docker.current() not in (first, second)


def test_a_late_detach_never_touches_a_newer_container_or_network(docker):
    """A detach that runs after its command's container was replaced acts on the IDs it was given: the old network
    goes, and the new container and its proxy network are left as they are."""
    async def go():
        sb = make()
        await sb.ensure_running()
        old_cid = sb.container_id
        made = []
        await sb._attach_egress(made)
        await sb.restart()
        await sb.ensure_running()
        new_made = []
        await sb._attach_egress(new_made)
        await sb._detach_egress(made, old_cid)
        return sb, new_made
    sb, new_made = asyncio.run(go())
    new_net = new_made[0][0]
    assert new_net in docker.networks
    assert docker.attachments(sb.container_id) == {"harness-sandbox", EGRESS}


def test_recovery_never_starts_a_container_left_on_an_old_network(docker):
    """A recovered run's container still holds an earlier sandbox network's ID. Recovery removes it by ID without a
    start, restart or exec, and the next command runs in a new container that the admission check let through."""
    old = existing(docker)
    docker.containers[old]["nets"]["harness-sandbox"] = full_id("an earlier harness-sandbox")
    sb = make(known=True)
    asyncio.run(sb.restart())
    assert old not in docker.containers
    assert not any(c[1] in ("restart", "start", "exec") for c in docker.calls)
    _, out = asyncio.run(sb.exec("ls"))
    assert "environment recreated" in out
    new = docker.current()
    assert new != old and "restart" not in docker.verbs()
    assert [(e["container"], e["command"], e["networks"]) for e in docker.execs] == [(new, "ls", {"harness-sandbox"})]


@pytest.mark.parametrize("left", ["session container", "proxy network"])
def test_a_failed_detach_after_setup_refuses_the_main_offline_command(docker, left):
    """Setup runs with the proxy network; then the detach does not take, either for the session container or for the
    proxy network itself. The offline command never runs: the call fails and the container is removed."""
    events = []

    def hook(args):
        if docker.execs and args[1:3] in (["network", "disconnect"], ["network", "rm"]):
            if left == "proxy network" or args[-1] == docker.session_containers()[0]:
                return 0, "", ""   # answers as done, changes nothing
        return None
    docker.hook = hook
    sb = make(project="web", setup="pip install -e .", on_event=lambda t, d: events.append(d))
    with pytest.raises(sandbox.PlacementError):
        asyncio.run(sb.exec("pytest"))
    assert [e["command"] for e in docker.execs] == ["pip install -e ."]
    assert docker.session_containers() == []
    assert events == []     # not downgraded to a setup result


def test_the_main_command_is_admitted_again_after_setup(docker):
    """A setup command whose detach Docker reports done, but which left the container on another network, still
    keeps the offline command from running."""
    def hook(args):
        if args[1:3] == ["network", "rm"] and docker.execs:
            result = docker._network("rm", args[3:], args)
            cid = docker.session_containers()[0]
            other = docker.add_network("other")
            docker.containers[cid]["nets"]["other"] = other
            docker.containers[cid]["endpoints"].add(other)
            return result
        return None
    docker.hook = hook
    sb = make(project="web", setup="pip install -e .")
    with pytest.raises(sandbox.PlacementError):
        asyncio.run(sb.exec("pytest"))
    assert [e["command"] for e in docker.execs] == ["pip install -e ."]
    assert docker.session_containers() == []


def test_a_detach_that_does_not_take_after_a_network_command_is_an_error(docker):
    def hook(args):
        if args[1:3] == ["network", "disconnect"] and docker.execs and args[-1] in docker.session_containers():
            return 1, "", "Error response from daemon: busy"
        return None
    docker.hook = hook
    with pytest.raises(sandbox.PlacementError, match="could not"):
        asyncio.run(make().exec("curl -sI https://pkg.example", network=True))
    assert docker.session_containers() == []


def test_a_proxy_network_that_stays_is_an_error(docker):
    net = docker.add_network(EGRESS, labels={"agent-harness.egress": "s1"})
    asyncio.run(docker.answer(["docker", "network", "connect", net, docker.ctr(PROXY)]))
    fail(docker, lambda a: a[1:3] in (["network", "rm"], ["network", "disconnect"]), (0, "", ""))
    with pytest.raises(sandbox.PlacementError, match=f"could not remove network {net}"):
        asyncio.run(sandbox.remove_egress_network(SandboxConfig(), "s1", lambda info: True))


def test_a_stopped_container_on_an_earlier_network_is_removed_never_started(docker):
    old = existing(docker, "exited")
    docker.containers[old]["nets"]["harness-sandbox"] = full_id("an earlier harness-sandbox")
    assert asyncio.run(make().ensure_running()) == "created"
    assert ["docker", "start", old] not in docker.calls and old not in docker.containers
    assert ["docker", "rm", "-f", old] in docker.calls


def test_only_the_admitted_helpers_create_start_or_exec_in_a_session_container():
    """Every `docker create`, `start` and `exec` of a session container is in `_create`, `_start` or `_run_in`; the
    start and exec follow their checks, and nothing in the sandbox module runs or restarts one."""
    import inspect
    source = inspect.getsource(sandbox)
    assert source.count('"docker", "start"') == 1 and source.count('"docker", "exec"') == 1
    assert source.count('"docker", "create"') == 1
    assert '"docker", "restart"' not in source and '"docker", "run"' not in source
    assert '"docker", "create"' in inspect.getsource(sandbox.Sandbox._create)
    start, run_in = inspect.getsource(sandbox.Sandbox._start), inspect.getsource(sandbox.Sandbox._run_in)
    assert start.index("self._placed(") < start.index('"docker", "start"')
    assert run_in.index("await self._admit(") < run_in.index('"docker", "exec"')


@pytest.mark.parametrize("failure", ["proxy not on the proxy network", "proxy network not verified",
                                     "connect refused"])
def test_a_topology_failure_during_setup_is_raised_not_a_setup_result(docker, failure):
    """Only the setup command's own failure, the disk watchdog and a stopped proxy are setup results. A proxy network
    that is not as expected fails the call: the main command never runs, and the container is removed so the next
    call creates it and runs setup again."""
    proxy = docker.ctr(PROXY)

    def hook(args):
        if args[1:3] == ["network", "connect"] and failure == "connect refused" and args[-1] != proxy:
            return 1, "", "Error response from daemon: an unexpected failure"
        if args[1:3] == ["network", "connect"] and failure == "proxy not on the proxy network" and args[-1] == proxy:
            return 0, "", ""
        if args[1:3] == ["network", "create"] and failure == "proxy network not verified" and args[-1] == EGRESS:
            answer = docker._network("create", args[3:], args)
            docker.networks[answer[1].strip()]["labels"] = {}
            return answer
        return None
    docker.hook = hook
    events = []
    sb = make(project="web", setup="pip install -e .", on_event=lambda t, d: events.append(d))
    with pytest.raises(sandbox.SandboxUnavailable) as err:
        asyncio.run(sb.exec("pytest"))
    assert not isinstance(err.value, sandbox.ProxyNotRunning)
    assert docker.execs == [] and events == []
    assert docker.session_containers() == []


def test_the_session_container_gets_no_added_capability(docker):
    asyncio.run(make().exec("true"))
    create = next(c for c in docker.calls if c[1] == "create")
    assert not [a for a in create if a.startswith("--cap-add") or a in ("--privileged", "--user", "-u")]
    assert create.count("--cap-drop") == 3 and "no-new-privileges" in create


# One Docker server-version grammar, for the daemon and doctor.

@pytest.mark.parametrize("text, problem", [
    ("29.7.1", None), ("28.0.0", None), ("29.9.3\n", None), ("28.2.2+dfsg1", None), ("100.0.0", None),
    ("27.5.1", "too old"), ("27.99.99+vendor", "too old"),
    ("", "could not read"), ("dev", "could not read"), ("28.0.not-a-version", "could not read"),
    ("29.-1.0", "could not read"), ("28.garbage", "could not read"), ("28.0", "could not read"),
    ("28.0.0-rc.1", "could not read"), ("028.0.0", "could not read"), ("28.0.0 trailing", "could not read"),
    ("+28.0.0", "could not read"), ("28.0.0+", "could not read"), ("28.0.0.1", "could not read"),
])
def test_one_strict_engine_version_grammar(text, problem):
    found = sandbox.engine_problem(text)
    assert (found is None) if problem is None else (problem in found), found


@pytest.mark.parametrize("version", ["28.0.not-a-version", "29.-1.0", "28.garbage"])
def test_the_daemon_and_doctor_refuse_the_same_malformed_versions(docker, monkeypatch, capsys, version):
    docker.version = version
    with pytest.raises(sandbox.SandboxUnavailable, match="could not read the Docker Engine version"):
        asyncio.run(sandbox.ensure_engine())
    assert sandbox._engine_checked is False
    monkeypatch.setattr(doctor, "run", lambda args, timeout=20: (0, version) if args[1] == "version" else (0, "x"))
    monkeypatch.setattr(doctor, "check_sandbox_network", lambda r, cfg: None)
    monkeypatch.setattr(doctor, "check_cli_networks", lambda r, cfg: None)
    monkeypatch.setattr(doctor, "check_sandbox_proxy", lambda r, cfg: None)
    monkeypatch.setattr("harness.snippets.LANGUAGES", {})
    report = doctor.Report()
    doctor.check_docker(report, SimpleNamespace(sandbox=SandboxConfig(), profile="full"))
    assert report.failed == 1 and "could not read the Docker Engine version" in capsys.readouterr().out


def test_compose_keeps_internal_networks_and_adds_the_sandbox_proxy():
    compose = yaml.safe_load((ROOT / "ops/egress/compose.yaml").read_text(encoding="utf-8"))
    networks = compose["networks"]
    for backend in ("claude", "codex", "cursor"):
        assert networks[f"harness-cli-{backend}"]["internal"] is True
    assert networks["harness-sandbox-egress"]["internal"] is True
    assert networks["harness-sandbox-egress"]["driver_opts"]["com.docker.network.bridge.enable_icc"] == "false"
    proxy = compose["services"]["sandbox"]
    assert proxy["container_name"] == PROXY == sandbox.proxy_container(SandboxConfig())
    assert set(proxy["networks"]) == {"harness-sandbox-egress", "harness-egress"}
    assert "ports" not in proxy
    assert proxy["read_only"] is True
    assert proxy["volumes"] == ["./sandbox-proxy.conf:/etc/egress/sandbox-proxy.conf:ro"]
    dockerfile = (ROOT / "ops/egress" / proxy["build"]["context"] / proxy["build"]["dockerfile"]).resolve()
    assert dockerfile == ROOT / "ops/egress/sandbox.Dockerfile"
    assert (ROOT / "ops/egress" / proxy["build"]["context"] / "egress_proxy.py").resolve() == \
        ROOT / "harness/egress_proxy.py"
    for name in ("claude", "codex", "cursor", "reviewer"):   # the hosted-CLI proxies are untouched
        assert compose["services"][name]["image"] == "agent-harness-egress:1"


def test_a_project_cannot_override_the_egress_settings():
    base = SandboxConfig()
    merged = sandbox_for_project(base, {"memory": "4g", "egress_network": "bridge", "proxy": "http://elsewhere:1",
                                        "proxy_network": "bridge"})
    assert merged.memory == "4g"
    assert (merged.egress_network, merged.proxy, merged.proxy_network) == \
        (base.egress_network, base.proxy, base.proxy_network)
    assert sandbox_for_project(base, {}) is base


@pytest.mark.parametrize("answer, ok", [((0, "running"), True), ((0, "exited"), False), ((1, "No such object"), False)])
def test_doctor_reports_the_sandbox_proxy(monkeypatch, capsys, answer, ok):
    seen = []

    def run(args, timeout=20):
        seen.append(args)
        return answer
    monkeypatch.setattr(doctor, "run", run)
    report = doctor.Report()
    doctor.check_sandbox_proxy(report, SimpleNamespace(sandbox=SandboxConfig()))
    out = capsys.readouterr().out
    assert seen == [["docker", "inspect", "--format", "{{.State.Status}}", PROXY]]
    assert "Sandbox egress" in out and (report.failed == 0) is ok
    if not ok:
        assert "docker compose -f ops/egress/compose.yaml up -d --build sandbox" in out


def test_doctor_checks_the_sandbox_proxy_beside_the_provider_proxies(monkeypatch):
    checked = []
    monkeypatch.setattr(doctor, "run", lambda args, timeout=20: (0, "running"))
    monkeypatch.setattr(doctor, "check_sandbox_proxy", lambda r, cfg: checked.append("sandbox"))
    monkeypatch.setattr(doctor, "check_provider_containers", lambda r, cfg: checked.append("providers"))
    cfg = SimpleNamespace(sandbox=SandboxConfig(), profile="service")
    doctor.check_docker(doctor.Report(), cfg)
    assert checked == ["sandbox", "providers"]
