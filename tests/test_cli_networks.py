"""The CLI backends' internal networks and the sandbox proxy's network give their bridge no address on the Docker host
(gateway mode `isolated`), as the session sandbox networks do.

- ops/egress/compose.yaml and ops/cli-llm/compose.yaml make them with both gateway options; the opencode forwarder's
  `harness-cli-opencode-host` network keeps its gateway, and is how the forwarder reaches the host's llama-server.
- A backend container (a session, the MCP relay, a login probe, an end user's sign-in) is never started on a network
  that lacks them, nor on an engine older than 28.0.
- `harness sandbox migrate-network --cli-networks` gives them to networks an older release made, and `--check` and
  `harness doctor` report one without them (fake Docker engine)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from sandbox_engine import full_id, install

from harness import backend_state, cli, cli_backends, cli_domains, doctor, sandbox, sandbox_migrate
from harness.backends.cursor import CursorSession
from harness.backends.print_mode import PrintModeSession
from harness.cli_backends import ClaudeSession, CliBackendError
from harness.config import BackendConfig, SandboxConfig
from harness.end_users import EndUserLogins, LoginError
from harness.sandbox_migrate import COMPOSE_HASH, COMPOSE_NETWORK, COMPOSE_PROJECT, MigrationError

ROOT = Path(__file__).resolve().parents[1]
REAL_PROBLEM = sandbox.cli_network_problem   # conftest replaces these two for every other test
REAL_PROBE = backend_state._probe_subscription
ICC = "com.docker.network.bridge.enable_icc=false"
IPV4, IPV6 = sandbox.NO_HOST_ADDRESS
FIVE = ["harness-cli-claude", "harness-cli-codex", "harness-cli-cursor", "harness-sandbox-egress",
        "harness-cli-opencode"]


def opts(*options: str) -> dict[str, str]:
    return dict(o.split("=", 1) for o in options)


def compose(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


# --- the compose files ------------------------------------------------------------------------------------------------

def test_the_compose_files_make_each_cli_network_with_both_gateway_options():
    files = {"harness-egress": compose("ops/egress/compose.yaml"), "harness-cli-llm": compose("ops/cli-llm/compose.yaml")}
    assert sorted(sandbox.CLI_NETWORKS) == sorted(FIVE)
    for net, (project, service, container) in sandbox.CLI_NETWORKS.items():
        doc = files[project]
        assert doc["name"] == project
        spec = doc["networks"][net]
        assert spec["name"] == net and spec["internal"] is True
        driver_opts = {k: str(v) for k, v in spec["driver_opts"].items()}
        assert driver_opts.items() >= opts(IPV4, IPV6).items(), net
        assert (driver_opts.get("com.docker.network.bridge.enable_icc") == "false") is (net in sandbox.ICC_OFF_NETWORKS)
        # The network's one compose container, which the migration puts back on it under its service name.
        assert doc["services"][service]["container_name"] == container
        assert sandbox.CLI_COMPOSE_FILES[project] in ("ops/egress/compose.yaml", "ops/cli-llm/compose.yaml")
        assert compose(sandbox.CLI_COMPOSE_FILES[project])["name"] == project
        assert net in doc["services"][service]["networks"]
    # Every internal network the compose files make is one of them.
    internal = {net for doc in files.values() for net, spec in doc["networks"].items() if (spec or {}).get("internal")}
    assert internal == set(FIVE)


def test_the_opencode_forwarder_keeps_its_route_to_the_host_port():
    """The forwarder joins the isolated `harness-cli-opencode` and its own `harness-cli-opencode-host`, which keeps
    the default gateway and host-gateway, and passes the llama-server port to host.docker.internal. Nothing here
    treats `harness-cli-opencode-host` as a CLI network: no check refuses it and no migration touches it."""
    doc = compose("ops/cli-llm/compose.yaml")
    host = doc["networks"]["harness-cli-opencode-host"]
    assert not host.get("internal") and "driver_opts" not in host and not host.get("external")
    forwarder = doc["services"]["opencode"]
    assert forwarder["networks"] == ["harness-cli-opencode", "harness-cli-opencode-host"]
    assert forwarder["extra_hosts"] == ["host.docker.internal:host-gateway"]
    listen, target = forwarder["command"]
    assert listen.startswith("TCP-LISTEN:${LLAMA_PORT:-8090},")
    assert target == "TCP:host.docker.internal:${LLAMA_PORT:-8090}"
    assert "harness-cli-opencode-host" not in sandbox.CLI_NETWORKS
    assert cli_backends.forwarder(BackendConfig(network="harness-cli-opencode")) == forwarder["container_name"]


# --- the check every backend start makes ------------------------------------------------------------------------------

def network(*options: str, internal: bool = True, gateway: str = "", driver: str = "bridge", net: str = "") -> dict:
    return {"Name": net or "harness-cli-claude", "Id": full_id(net or "cli net"), "Driver": driver,
            "Internal": internal, "Options": opts(*options), "Labels": {},
            "IPAM": {"Config": [{"Subnet": "172.31.0.0/16", **({"Gateway": gateway} if gateway else {})}]}}


@pytest.fixture
def engine(monkeypatch):
    """`docker version` and `docker network inspect` as `cli_network_problem` runs them."""
    state = SimpleNamespace(version=(0, "29.7.1", ""), inspect=(0, json.dumps([network(IPV4, IPV6)]), ""), calls=[])

    def docker(args, timeout=30):
        state.calls.append(args)
        if args[0] == "version":
            return state.version
        assert args[:2] == ["network", "inspect"], args
        return state.inspect
    monkeypatch.setattr(sandbox, "docker_sync", docker)
    monkeypatch.setattr(sandbox, "_engine_checked", False)
    monkeypatch.setattr(sandbox, "cli_network_problem", REAL_PROBLEM)
    return state


def test_an_isolated_network_passes(engine):
    assert sandbox.cli_network_problem("harness-cli-claude") is None
    assert engine.calls == [["version", "--format", "{{.Server.Version}}"], ["network", "inspect", "harness-cli-claude"]]


REFUSALS = {
    "an engine older than 28.0": (dict(version=(0, "27.5.1", "")), "Docker Engine 27.5.1 is too old"),
    "an unreadable engine version": (dict(version=(0, "28.0.0-rc.1", "")), "could not read the Docker Engine version"),
    "an engine that does not answer": (dict(version=(1, "", "Cannot connect")), "could not read the Docker Engine version"),
    "a network that is not internal": (dict(net=network(IPV4, IPV6, internal=False)), "not internal"),
    "a network without the IPv4 option": (dict(net=network(IPV6, gateway="172.31.0.1")), f"lacks {IPV4}"),
    "a network without the IPv6 option": (dict(net=network(IPV4)), f"lacks {IPV6}"),
    "a network with a gateway address": (dict(net=network(IPV4, IPV6, gateway="172.31.0.1")), "has a gateway address"),
    "a network that is not a bridge": (dict(net=network(IPV4, IPV6, driver="macvlan")), "not bridge"),
    "a missing network": (dict(inspect=(1, "[]", "Error response from daemon: network harness-cli-claude not found")),
                          "does not exist"),
    "an inspection that fails": (dict(inspect=(1, "", "permission denied")), "could not inspect network"),
    "an inspection that can't be read": (dict(inspect=(0, "[]", "")), "could not read the inspection"),
}


@pytest.mark.parametrize("case", list(REFUSALS))
def test_the_check_refuses(engine, case):
    change, expected = REFUSALS[case]
    if "version" in change:
        engine.version = change["version"]
    if "net" in change:
        engine.inspect = (0, json.dumps([change["net"]]), "")
    if "inspect" in change:
        engine.inspect = change["inspect"]
    problem = sandbox.cli_network_problem("harness-cli-claude") or ""
    assert expected in problem, problem
    if "net" in change:
        assert sandbox.CLI_MIGRATE_COMMAND in problem


def test_the_sandbox_proxy_network_also_needs_icc_off(engine):
    engine.inspect = (0, json.dumps([network(IPV4, IPV6, net="harness-sandbox-egress")]), "")
    assert f"lacks {ICC}" in (sandbox.cli_network_problem("harness-sandbox-egress") or "")
    engine.inspect = (0, json.dumps([network(IPV4, IPV6, ICC, net="harness-sandbox-egress")]), "")
    assert sandbox.cli_network_problem("harness-sandbox-egress") is None


def test_an_engine_that_passed_is_not_asked_again_but_the_network_is_every_time(engine):
    for _ in range(3):
        assert sandbox.cli_network_problem("harness-cli-claude") is None
    assert [c[0] for c in engine.calls] == ["version", "network", "network", "network"]


# --- every backend start refuses a network without them ---------------------------------------------------------------

UNISOLATED = "network harness-cli-claude is not isolated (lacks the options)"


@pytest.fixture
def unisolated(monkeypatch):
    checked = []

    def problem(net, _setting=""):
        checked.append(net)
        return UNISOLATED
    monkeypatch.setattr(sandbox, "cli_network_problem", problem)
    return checked


def _no_popen(*_args, **_kwargs):
    raise AssertionError("a container was started on a network that is not isolated")


async def _none(*_args, **_kwargs):
    return None


async def _docker_ok(*_args, **_kwargs):
    return 0, "", ""


def test_a_jsonl_session_refuses_before_its_relay_or_container_starts(tmp_path, monkeypatch, unisolated):
    monkeypatch.setattr(cli_backends, "run_cmd", _docker_ok)
    monkeypatch.setattr(cli_backends, "ready_domain", _none)
    relay = SimpleNamespace(container="harness-s1-mcp", start=lambda: pytest.fail("the relay started"))
    cli = ClaudeSession(session_id="s1", workspace=tmp_path, backend=BackendConfig(enabled=True),
                        sandbox=SandboxConfig(), system_prompt="system", popen=_no_popen, mcp=relay)
    with pytest.raises(CliBackendError) as refused:
        asyncio.run(cli.start())
    assert refused.value.code == "backend_unavailable" and UNISOLATED in str(refused.value)
    assert unisolated == ["harness-cli-claude"] and cli.process is None


def test_a_cursor_session_refuses(tmp_path, monkeypatch, unisolated):
    monkeypatch.setattr(cli_backends, "run_cmd", _docker_ok)
    monkeypatch.setattr(cli_backends, "ready_domain", _none)
    cli = CursorSession(session_id="s1", workspace=tmp_path, backend=BackendConfig(enabled=True, network="harness-cli-cursor"),
                        sandbox=SandboxConfig(), system_prompt="system", popen=_no_popen)
    with pytest.raises(CliBackendError, match="not isolated"):
        asyncio.run(cli.start())
    assert unisolated == ["harness-cli-cursor"]


def test_a_print_mode_session_refuses_and_its_route_is_down(tmp_path, monkeypatch, unisolated):
    from test_cli_print_mode import opencode_backend
    monkeypatch.setattr(cli_backends, "run_cmd", _docker_ok)
    backend = opencode_backend()
    cli = PrintModeSession(session_id="s1", workspace=tmp_path, backend=backend, sandbox=SandboxConfig(),
                           system_prompt="system", popen=_no_popen, name="opencode")
    with pytest.raises(CliBackendError, match="not isolated"):
        asyncio.run(cli.start())
    assert cli_backends.cli_route_ready(backend) is False
    assert unisolated == ["harness-cli-opencode", "harness-cli-opencode"]


class _FinishedTurn:
    """A turn's `docker run` that has already ended, with no output."""

    def __init__(self):
        self.stdout, self.stderr = io.StringIO(""), io.StringIO("")

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


def _turn_session(kind: str, tmp_path, popen):
    if kind == "cursor":
        return CursorSession(session_id="s1", workspace=tmp_path, sandbox=SandboxConfig(), system_prompt="system",
                             backend=BackendConfig(enabled=True, network="harness-cli-cursor"), popen=popen)
    from test_cli_print_mode import opencode_backend
    return PrintModeSession(session_id="s1", workspace=tmp_path, backend=opencode_backend(), sandbox=SandboxConfig(),
                            system_prompt="system", popen=popen, name="opencode")


@pytest.mark.parametrize("kind", ["cursor", "print-mode"])
def test_each_turn_checks_the_network_before_its_container_starts(tmp_path, monkeypatch, kind):
    """A Cursor or print-mode session runs a new container every turn. The network was isolated when the session
    and its first turn started; by the second turn it is not, so that turn refuses and starts no container."""
    answers, checked, spawned = [None, None, UNISOLATED], [], []

    def problem(net, *_args, **_kwargs):
        checked.append(net)
        return answers[min(len(checked), len(answers)) - 1]
    monkeypatch.setattr(sandbox, "cli_network_problem", problem)
    monkeypatch.setattr(cli_backends, "run_cmd", _docker_ok)
    monkeypatch.setattr(cli_backends, "ready_domain", _none)
    cli = _turn_session(kind, tmp_path, lambda argv, **_kwargs: spawned.append(argv) or _FinishedTurn())

    async def two_turns():
        await cli.start()
        await cli.initialize("first")
        await cli.send(cli.user_message("again"))
        with pytest.raises(CliBackendError) as refused:
            await cli.continue_followups()
        return refused.value
    refused = asyncio.run(two_turns())
    assert refused.code == "backend_unavailable" and UNISOLATED in str(refused)
    assert len(spawned) == 1 and len(checked) == 3 and len(set(checked)) == 1


def test_the_login_probe_runs_no_container_on_it(monkeypatch, unisolated):
    monkeypatch.setattr(backend_state.subprocess, "run", _no_popen)
    assert REAL_PROBE("claude", BackendConfig(enabled=True)) is False
    assert unisolated == ["harness-cli-claude"]


def test_an_end_users_sign_in_refuses(tmp_path, monkeypatch, unisolated):
    from test_end_users import _cfg
    monkeypatch.setattr("harness.cli_domains.prepare", _none)
    logins = EndUserLogins(_cfg(tmp_path), popen=_no_popen)
    with pytest.raises(LoginError) as refused:
        asyncio.run(logins.start("app-1", "dana", "claude"))
    assert refused.value.status == 503 and UNISOLATED in str(refused.value)


def test_an_end_users_unlink_skips_the_logout_container_but_deletes_their_volume(tmp_path, monkeypatch, unisolated,
                                                                                  caplog):
    from test_end_users import _cfg
    calls = []

    async def run_cmd(command, **_kwargs):
        calls.append(command)
        return 0, "", ""
    monkeypatch.setattr("harness.end_users.run_cmd", run_cmd)
    monkeypatch.setattr("harness.cli_domains.run_cmd", run_cmd)
    monkeypatch.setattr(backend_state, "_volume_exists", lambda _volume: True)
    caplog.set_level("WARNING", logger="harness.end_users")
    asyncio.run(EndUserLogins(_cfg(tmp_path)).unlink("app-1", "dana", "claude"))
    assert not [c for c in calls if c[1:2] == ["run"]]
    assert calls == [["docker", "volume", "rm", "-f", "--", cli_domains.end_user_volume("claude", "app-1", "dana")]]
    assert "logout was skipped" in caplog.text and unisolated == ["harness-cli-claude"]


# --- the migration ----------------------------------------------------------------------------------------------------

OLD_HASH = "the hash of the definition without the options"


def compose_labels(net: str) -> dict[str, str]:
    return {COMPOSE_PROJECT: sandbox.CLI_NETWORKS[net][0], COMPOSE_NETWORK: net,
            "com.docker.compose.version": "2.40.3", COMPOSE_HASH: OLD_HASH}


def legacy_options(net: str) -> dict[str, str]:
    return opts(ICC) if net in sandbox.ICC_OFF_NETWORKS else {}


@pytest.fixture
def docker(monkeypatch):
    """An install an older release made: each of the five networks without the gateway options, with its compose
    container on it; `harness-cli-opencode-host` beside them."""
    engine = install(monkeypatch)
    engine.networks.pop(engine.net("harness-sandbox-egress"))
    for net, (_project, _service, container) in sandbox.CLI_NETWORKS.items():
        nid = engine.add_network(net, options=legacy_options(net), labels=compose_labels(net))
        cid = engine.ctr(container)
        if cid is None:
            engine.add_container(container, net)
        else:   # the sandbox proxy, already on harness-egress
            engine.containers[cid]["nets"][net] = nid
            engine.containers[cid]["endpoints"].add(nid)
    engine.add_network("harness-cli-opencode-host", internal=False,
                       labels={COMPOSE_PROJECT: "harness-cli-llm", COMPOSE_NETWORK: "harness-cli-opencode-host"})
    return engine


def migrate() -> list[str]:
    return asyncio.run(sandbox_migrate.migrate_cli_networks())


def changes(calls) -> list[list[str]]:
    return [c for c in calls if c[1:3] in (["network", "disconnect"], ["network", "rm"], ["network", "create"],
                                           ["network", "connect"]) or c[1] in ("rm", "stop", "kill")]


def assert_verified(docker, net: str) -> dict:
    info = docker.network_json(docker.net(net))
    assert sandbox.cli_network_problems(net, info) == [], net
    return info


def test_each_network_without_the_options_is_replaced_and_its_container_put_back(docker):
    old = {net: docker.net(net) for net in FIVE}
    host = docker.net("harness-cli-opencode-host")
    done = migrate()
    for net, (_project, service, container) in sandbox.CLI_NETWORKS.items():
        info = assert_verified(docker, net)
        assert info["Id"] != old[net]
        # Compose still finds it as its own; the hash of the old definition is not kept.
        assert info["Labels"] == {k: v for k, v in compose_labels(net).items() if k != COMPOSE_HASH}
        # Its container is back on it, under its service name, and was never removed or stopped.
        cid = docker.ctr(container)
        assert docker.net(net) in docker.containers[cid]["endpoints"]
        assert ["docker", "network", "connect", "--alias", service, net, cid] in docker.calls
        assert f"{net} replaced with" in "\n".join(done)
    assert not [c for c in docker.calls if c[1] in ("rm", "stop", "kill")]
    # The old networks are removed by the IDs inspected; the forwarder's host network is never touched.
    assert sorted(c[-1] for c in docker.calls if c[1:3] == ["network", "rm"]) == sorted(old.values())
    assert docker.net("harness-cli-opencode-host") == host
    assert not [c for c in changes(docker.calls) if "harness-cli-opencode-host" in c or host in c]


def test_a_rerun_changes_nothing(docker):
    migrate()
    docker.calls.clear()
    done = migrate()
    assert changes(docker.calls) == []
    assert all("already has" in line for line in done)


def test_a_backend_container_on_any_network_refuses_before_anything_changes(docker):
    docker.add_container("harness-s1-codex", "harness-cli-codex", labels={"agent-harness.session": "s1"})
    before = {net: docker.net(net) for net in FIVE}
    with pytest.raises(MigrationError, match="harness-s1-codex still use harness-cli-codex.*Nothing was changed"):
        migrate()
    assert changes(docker.calls) == []
    assert {net: docker.net(net) for net in FIVE} == before


def test_a_stopped_backend_container_refuses_too(docker):
    docker.add_container("harness-s1-mcp", "harness-cli-claude", state="exited")
    with pytest.raises(MigrationError, match="harness-s1-mcp still use harness-cli-claude"):
        migrate()
    assert changes(docker.calls) == []


def test_a_network_its_compose_file_did_not_make_is_left_alone(docker):
    docker.networks[docker.net("harness-cli-cursor")]["labels"] = {}
    with pytest.raises(MigrationError, match="harness-cli-cursor was not made by its compose file"):
        migrate()
    assert changes(docker.calls) == []


def test_an_engine_older_than_28_refuses(docker):
    docker.version = "27.5.1"
    with pytest.raises(sandbox.SandboxUnavailable, match="too old"):
        migrate()
    assert changes(docker.calls) == []


def test_a_missing_network_is_left_for_compose(docker):
    container = docker.ctr("harness-egress-cursor")
    docker.containers.pop(container)
    docker.networks.pop(docker.net("harness-cli-cursor"))
    done = migrate()
    assert docker.net("harness-cli-cursor") is None
    assert "harness-cli-cursor does not exist here" in "\n".join(done)


@pytest.mark.parametrize("failure", ["create", "verify"])
def test_a_failed_create_or_verify_restores_the_old_network_and_its_container(docker, failure):
    """The create fails, or the engine makes the network without applying the options (it still has a gateway
    address). What was made is removed, the old definition comes back with its container, and the command fails."""
    def hook(args):
        if args[1:3] == ["network", "create"] and args[-1] == "harness-cli-claude" and "--internal" in args \
                and sandbox.NO_HOST_ADDRESS_OPTIONS[1] in args:
            if failure == "create":
                return 1, "", "Error response from daemon: an unexpected failure"
            nid = docker.add_network(args[-1], options=opts(IPV4, IPV6), gateway="172.31.0.1")
            return 0, nid + "\n", ""
        return None
    docker.hook = hook
    with pytest.raises(MigrationError, match="the previous harness-cli-claude was restored, without the options"):
        migrate()
    restored = docker.network_json(docker.net("harness-cli-claude"))
    assert restored["Labels"] == compose_labels("harness-cli-claude") and restored["Options"] == {}
    assert len([n for n in docker.networks.values() if n["name"] == "harness-cli-claude"]) == 1
    proxy = docker.ctr("harness-egress-claude")
    assert docker.net("harness-cli-claude") in docker.containers[proxy]["endpoints"]
    # The check then fails, so the deployment's rollback leaves the daemon stopped; a rerun gives it the options.
    with pytest.raises(MigrationError, match=f"harness-cli-claude: lacks {IPV4}"):
        asyncio.run(sandbox_migrate.check_cli_networks())
    docker.hook = None
    migrate()
    assert_verified(docker, "harness-cli-claude")


def test_an_unreadable_new_network_restores_the_old_one_and_its_container(docker):
    """The new network is made, but inspecting it fails. It is removed, the old definition comes back with its
    container, and the command fails; the check then fails too, so the deployment does not report a good rollback."""
    made = []

    def hook(args):
        if args[1:3] == ["network", "create"] and args[-1] == "harness-cli-opencode" and "--internal" in args \
                and sandbox.NO_HOST_ADDRESS_OPTIONS[1] in args:
            nid = docker.add_network(args[-1], options=opts(IPV4, IPV6))
            made.append(nid)
            return 0, nid + "\n", ""
        if args[1:3] == ["network", "inspect"] and made and args[-1] == made[0]:
            return 1, "", "Error response from daemon: permission denied"
        return None
    docker.hook = hook
    with pytest.raises(MigrationError, match="the previous harness-cli-opencode was restored, without the options"):
        migrate()
    assert made and made[0] not in docker.networks
    assert len([n for n in docker.networks.values() if n["name"] == "harness-cli-opencode"]) == 1
    restored = docker.network_json(docker.net("harness-cli-opencode"))
    assert restored["Labels"] == compose_labels("harness-cli-opencode") and restored["Options"] == {}
    forwarder = docker.ctr("harness-cli-opencode-llm")
    assert docker.net("harness-cli-opencode") in docker.containers[forwarder]["endpoints"]
    with pytest.raises(MigrationError, match=f"harness-cli-opencode: lacks {IPV4}"):
        asyncio.run(sandbox_migrate.check_cli_networks())


def test_the_check_fails_while_a_compose_container_is_off_its_network(docker):
    """Putting the forwarder back on the last network fails, so that network has the options but its compose
    container is not on it. The check fails, naming the container, until a rerun puts it back."""
    docker.hook = lambda args: (1, "", "Error response from daemon: boom") \
        if args[1:3] == ["network", "connect"] and args[-2] == "harness-cli-opencode" else None
    with pytest.raises(MigrationError, match="putting harness-cli-opencode-llm back on harness-cli-opencode failed"):
        migrate()
    assert_verified(docker, "harness-cli-opencode")
    with pytest.raises(MigrationError, match="harness-cli-opencode: harness-cli-opencode-llm is not on it"):
        asyncio.run(sandbox_migrate.check_cli_networks())
    docker.hook = None
    migrate()
    assert asyncio.run(sandbox_migrate.check_cli_networks())


def test_a_rerun_puts_back_a_container_a_stopped_migration_left_off(docker):
    docker.hook = lambda args: (1, "", "Error response from daemon: boom") \
        if args[1:3] == ["network", "connect"] and args[-2] == "harness-cli-codex" else None
    with pytest.raises(MigrationError, match="putting harness-egress-codex back on harness-cli-codex failed"):
        migrate()
    assert_verified(docker, "harness-cli-codex")
    docker.hook = None
    done = migrate()
    proxy = docker.ctr("harness-egress-codex")
    assert docker.net("harness-cli-codex") in docker.containers[proxy]["endpoints"]
    assert "harness-egress-codex put back on harness-cli-codex" in done


def test_a_rerun_replaces_a_restored_network_and_puts_back_a_container_the_restore_left_off(docker):
    """The create fails and the restore makes the old network again, but putting the proxy back on it fails: the
    network lacks the options and its compose container is off it. The rerun replaces the network and puts the
    container back on the new one, and the check then passes."""
    def hook(args):
        if args[1:3] == ["network", "create"] and args[-1] == "harness-cli-claude" and "--internal" in args \
                and sandbox.NO_HOST_ADDRESS_OPTIONS[1] in args:
            return 1, "", "Error response from daemon: an unexpected failure"
        if args[1:3] == ["network", "connect"] and args[-2] == "harness-cli-claude":
            return 1, "", "Error response from daemon: boom"
        return None
    docker.hook = hook
    with pytest.raises(MigrationError, match="putting harness-egress-claude back on harness-cli-claude failed"):
        migrate()
    proxy = docker.ctr("harness-egress-claude")
    assert docker.containers[proxy]["endpoints"].isdisjoint(
        {nid for nid, n in docker.networks.items() if n["name"] == "harness-cli-claude"})
    docker.hook = None
    done = migrate()
    assert_verified(docker, "harness-cli-claude")
    assert docker.net("harness-cli-claude") in docker.containers[proxy]["endpoints"]
    assert "harness-egress-claude put back on harness-cli-claude" in "\n".join(done)
    assert asyncio.run(sandbox_migrate.check_cli_networks())


def _drop_network(docker, net: str) -> None:
    """The network is gone; its compose container, if any, is still there without it."""
    nid = docker.net(net)
    docker.networks.pop(nid)
    for container in docker.containers.values():
        container["endpoints"].discard(nid)
        container["nets"].pop(net, None)


@pytest.mark.parametrize("net, compose_file", [("harness-cli-claude", "ops/egress/compose.yaml"),
                                               ("harness-cli-opencode", "ops/cli-llm/compose.yaml")])
def test_a_missing_network_whose_compose_container_remains_fails_the_check_and_the_migration(docker, net, compose_file):
    """A migration stopped after the old network was removed and before a new one was made. The check and a rerun
    fail, naming the compose command that makes the network again; the rerun changes nothing."""
    migrate()
    _drop_network(docker, net)
    up = f"docker compose -f {compose_file} up -d"
    with pytest.raises(MigrationError, match=f"{net}: it does not exist, but {sandbox.CLI_NETWORKS[net][2]} does") as checked:
        asyncio.run(sandbox_migrate.check_cli_networks())
    assert up in str(checked.value)
    docker.calls.clear()
    with pytest.raises(MigrationError, match=f"{net} does not exist, but {sandbox.CLI_NETWORKS[net][2]} does") as rerun:
        migrate()
    assert up in str(rerun.value) and "Nothing was changed" in str(rerun.value)
    assert changes(docker.calls) == []


def test_a_missing_network_without_its_compose_container_passes_the_check_and_the_migration(docker):
    migrate()
    _drop_network(docker, "harness-cli-cursor")
    docker.containers.pop(docker.ctr("harness-egress-cursor"))
    assert "harness-cli-cursor does not exist" in asyncio.run(sandbox_migrate.check_cli_networks())
    assert "harness-cli-cursor does not exist here" in "\n".join(migrate())


# --- the exit code: whether the deployment's rollback may start the previous daemon again ----------------------------

UNCHANGED = 3   # `--cli-networks` failed and left every CLI network as it was before the command


def networks_as_found(docker) -> dict[str, list]:
    """Each CLI network as Docker shows it, ignoring its ID: every network of that name with its driver, options,
    labels and members (a second network of the same name shows as a second entry)."""
    return {net: sorted([n["driver"], n["internal"], sorted(n["options"].items()), sorted(n["labels"].items()),
                         sorted(docker.containers[c]["name"] for c in docker.members(nid))]
                        for nid, n in docker.networks.items() if n["name"] == net) for net in FIVE}


def migrate_command(tmp_path, monkeypatch, capsys) -> tuple[int, str]:
    monkeypatch.setattr("harness.config.load", lambda c, d: _cfg(tmp_path))
    capsys.readouterr()
    code = sandbox_migrate.main(["--cli-networks", "--config-dir", str(tmp_path)])
    return code, capsys.readouterr().err


def _new_create(net: str):
    """Whether a command is the migration's create of `net` with the gateway options (not the restore)."""
    return lambda args: args[1:3] == ["network", "create"] and args[-1] == net and "--internal" in args \
        and sandbox.NO_HOST_ADDRESS_OPTIONS[1] in args


def _foreign_member(docker):
    docker.add_container("harness-s1-codex", "harness-cli-codex", labels={"agent-harness.session": "s1"})


def _no_compose_labels(docker):
    docker.networks[docker.net("harness-cli-cursor")]["labels"] = {}


def _old_engine(docker):
    docker.version = "27.5.1"


def _unreadable_network(docker):
    docker.hook = lambda args: (1, "", "Error response from daemon: permission denied") \
        if args[1:3] == ["network", "inspect"] and args[-1] == "harness-cli-cursor" else None


def _missing_network_with_its_container(docker):
    _drop_network(docker, "harness-cli-codex")


def _removal_refused(docker):
    old = docker.net("harness-cli-claude")
    docker.hook = lambda args: (1, "", "Error response from daemon: error while removing network") \
        if args[1:3] == ["network", "rm"] and args[-1] == old else None


def _restored_first_network(docker):
    is_new = _new_create("harness-cli-claude")
    docker.hook = lambda args: (1, "", "Error response from daemon: an unexpected failure") if is_new(args) else None


def _unreadable(docker, net: str, answer=(1, "", "Error response from daemon: permission denied")):
    docker.hook = lambda args: answer if args[1:3] == ["network", "inspect"] and args[-1] == net else None


def _missing_network_without_its_container_behind_a_failed_inspection(docker):
    """A network is missing and its compose container was read and is gone too (compose makes both again), and
    another network can't be inspected."""
    _drop_network(docker, "harness-cli-cursor")
    docker.containers.pop(docker.ctr("harness-egress-cursor"))
    _unreadable(docker, "harness-cli-codex")


@pytest.mark.parametrize("setup", [_foreign_member, _no_compose_labels, _old_engine, _unreadable_network,
                                   _removal_refused, _restored_first_network,
                                   _missing_network_without_its_container_behind_a_failed_inspection],
                         ids=["foreign-member", "no-compose-labels", "engine-27", "failed-inspection",
                              "removal-refused", "completed-restore", "missing-network-and-container"])
def test_a_failure_that_changed_nothing_exits_with_its_own_code(docker, tmp_path, monkeypatch, capsys, setup):
    """A refusal before any change, an engine or inspection failure, or a restore that put the old network and its
    container back: every CLI network is as it was, so the previous release can run on them again. The command says
    why it failed and exits with its own code, not 1."""
    setup(docker)
    before = networks_as_found(docker)
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == UNCHANGED, err
    assert err.startswith("error: ")
    assert networks_as_found(docker) == before


def _restored_later_network(docker):
    is_new = _new_create("harness-cli-opencode")
    docker.hook = lambda args: (1, "", "Error response from daemon: an unexpected failure") if is_new(args) else None


def _restore_failed(docker):
    docker.hook = lambda args: (1, "", "Error response from daemon: an unexpected failure") \
        if args[1:3] == ["network", "create"] and args[-1] == "harness-cli-claude" else None


def _restore_left_its_container_off(docker):
    is_new = _new_create("harness-cli-claude")
    docker.hook = lambda args: (1, "", "Error response from daemon: boom") \
        if is_new(args) or args[1:3] == ["network", "connect"] and args[-2] == "harness-cli-claude" else None


def _container_left_off_after_the_replace(docker):
    docker.hook = lambda args: (1, "", "Error response from daemon: boom") \
        if args[1:3] == ["network", "connect"] and args[-2] == "harness-cli-claude" else None


def _create_printed_no_id(docker):
    """The engine may have made the network, but its ID is unknown, so nothing removes it."""
    is_new = _new_create("harness-cli-claude")
    docker.hook = lambda args: (0, "", "") if is_new(args) else None


def _unremovable_new_network(docker):
    """The create answers with a network of another name, which the verification rejects; removing it fails, so it
    stays beside the restored one."""
    is_new = _new_create("harness-cli-claude")
    made = []

    def hook(args):
        if is_new(args):
            made.append(docker.add_network("harness-cli-claude-made", options=opts(IPV4, IPV6)))
            return 0, made[0] + "\n", ""
        if args[1:3] == ["network", "rm"] and made and args[-1] == made[0]:
            return 1, "", "Error response from daemon: error while removing network"
        return None
    docker.hook = hook


def _restore_dropped_the_labels(docker):
    """The create with the options fails, and the engine makes the restored network without its compose labels while
    reporting success: the restore did not bring back the network as it was."""
    is_new = _new_create("harness-cli-claude")

    def hook(args):
        if is_new(args):
            return 1, "", "Error response from daemon: an unexpected failure"
        if args[1:3] == ["network", "create"] and args[-1] == "harness-cli-claude":
            rest = args[3:]
            unlabelled = [a for i, a in enumerate(rest) if a != "--label" and (i == 0 or rest[i - 1] != "--label")]
            return docker._network("create", unlabelled, args)
        return None
    docker.hook = hook


def _restored_with(change):
    """A setup under which the create with the options fails on the first network, and the engine makes the restored
    network with `change(network)` applied while reporting success."""
    def setup(docker):
        is_new = _new_create("harness-cli-claude")

        def hook(args):
            if is_new(args):
                return 1, "", "Error response from daemon: an unexpected failure"
            if args[1:3] == ["network", "create"] and args[-1] == "harness-cli-claude":
                code, out, err = docker._network("create", args[3:], args)
                change(docker.networks[out.strip()])
                return code, out, err
            return None
        docker.hook = hook
    return setup


def _connect_does_nothing(docker, is_new=lambda _args: False, detach_fails=False):
    """Every `network connect` to harness-cli-claude reports success and connects nothing. `is_new(args)` says which
    create fails; with `detach_fails`, taking the proxy off the old network fails after the engine took it off."""
    old = docker.net("harness-cli-claude")

    def hook(args):
        if is_new(args):
            return 1, "", "Error response from daemon: an unexpected failure"
        if args[1:3] == ["network", "connect"] and args[-2] == "harness-cli-claude":
            return 0, "", ""
        if detach_fails and args[1:3] == ["network", "disconnect"] and old in args:
            docker._network("disconnect", args[3:], args)
            return 1, "", "Error response from daemon: an unexpected failure"
        return None
    docker.hook = hook


def _restore_connect_did_nothing(docker):
    """The create with the options fails, the old definition is made again, and putting the proxy back on it reports
    success without connecting it."""
    _connect_does_nothing(docker, is_new=_new_create("harness-cli-claude"))


def _member_still_off_after_the_reconnect(docker):
    """Taking the proxy off the first network fails after the engine took it off; putting it back reports success,
    but the member listing still shows it off."""
    _connect_does_nothing(docker, detach_fails=True)


def _missing_network_behind_a_refusal(docker):
    """A backend container still uses the first network, and a later network is missing while its compose container
    exists: the trace of a stopped migration is reported whatever refusal comes before it."""
    docker.add_container("harness-s1-claude", "harness-cli-claude", labels={"agent-harness.session": "s1"})
    _drop_network(docker, "harness-cli-codex")


def _engine_gone_from_the_first_disconnect(docker):
    """The engine stops answering once the migration starts changing networks: nothing it answers can show the
    network as it was."""
    gone = []

    def hook(args):
        if args[1:3] == ["network", "disconnect"]:
            gone.append(args)
        return (1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon "
                       "running?") if gone else None
    docker.hook = hook


@pytest.mark.parametrize("setup", [_restored_later_network, _restore_failed, _restore_left_its_container_off,
                                   _container_left_off_after_the_replace, _create_printed_no_id,
                                   _unremovable_new_network, _missing_network_with_its_container,
                                   _restore_dropped_the_labels,
                                   _restored_with(lambda n: n.update(driver="ipvlan")),
                                   _restored_with(lambda n: n.update(internal=False)),
                                   _restored_with(lambda n: n["options"].update({"com.docker.network.driver.mtu": "1400"})),
                                   _restore_connect_did_nothing, _member_still_off_after_the_reconnect,
                                   _engine_gone_from_the_first_disconnect, _missing_network_behind_a_refusal],
                         ids=["restore-after-a-replace", "restore-failed", "restore-left-container-off",
                              "container-left-off", "create-printed-no-id", "new-network-not-removed",
                              "missing-network-with-container", "restore-dropped-labels", "restore-other-driver",
                              "restore-not-internal", "restore-other-options", "restore-connect-did-nothing",
                              "member-still-off-after-the-reconnect", "engine-gone-in-apply",
                              "missing-network-behind-a-refusal"])
def test_a_failure_that_left_a_network_changed_exits_1(docker, tmp_path, monkeypatch, capsys, setup):
    """A network was replaced before the failure, or is missing (the trace of a migration that stopped after removing
    it), or its container is off it, or a network the migration made may remain, or the restored network is not the
    one it replaced, or the engine stopped answering while networks were changing: the command exits 1, so the
    rollback leaves the daemon stopped."""
    setup(docker)
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == 1, err
    assert err.startswith("error: ")


def test_an_engine_error_while_putting_back_a_container_exits_1(docker, tmp_path, monkeypatch, capsys):
    """Every network already has the options, and the engine fails while the migration looks for a compose container
    left off one: an engine error once the changes have begun is never read as nothing changed."""
    assert migrate_command(tmp_path, monkeypatch, capsys)[0] == 0
    docker.hook = lambda args: (1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock") \
        if args[1:3] == ["container", "inspect"] else None
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == 1, err
    assert err.startswith("error: ")


def _timed_out_after(verb: str, net: str):
    """A setup under which the engine completes the migration's first `network <verb>` on `net`'s network, but the
    Docker client is stopped at its time limit and answers as run_cmd does then."""
    def setup(docker):
        old, seen = docker.net(net), []

        def hook(args):
            if args[1:3] == ["network", verb] and old in args and not seen:
                seen.append(args)
                docker._network(verb, args[3:], args)
                return 124, "", "[timed out after 60s]"
            return None
        docker.hook = hook
    return setup


def _create_timed_out_after_creating(docker):
    """The engine makes the first network with the options, but the client is stopped at its time limit."""
    is_new = _new_create("harness-cli-claude")
    seen = []

    def hook(args):
        if is_new(args) and not seen:
            seen.append(args)
            docker._network("create", args[3:], args)
            return 124, "", "[timed out after 60s]"
        return None
    docker.hook = hook


@pytest.mark.parametrize("setup", [_timed_out_after("disconnect", "harness-cli-claude"),
                                   _timed_out_after("disconnect", "harness-cli-opencode"),
                                   _timed_out_after("rm", "harness-cli-claude"), _create_timed_out_after_creating],
                         ids=["disconnect-first-network", "disconnect-last-network", "removal", "create"])
def test_a_command_that_timed_out_after_the_engine_completed_it_never_claims_nothing_changed(
        docker, tmp_path, monkeypatch, capsys, setup):
    """The engine took the compose container off its network, removed the network or made the new one, but the
    client timed out and reported a failure. The command exits 1."""
    setup(docker)
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == 1, err
    assert err.startswith("error: ")


def _timed_out_before(verb: str):
    """A setup under which the Docker client is stopped at its time limit on the migration's first `network <verb>`
    for harness-cli-claude, before the engine did anything."""
    def setup(docker):
        old = docker.net("harness-cli-claude")
        is_new = _new_create("harness-cli-claude")
        docker.hook = lambda args: (124, "", "[timed out after 60s]") if args[1:3] == ["network", verb] and (
            is_new(args) if verb == "create" else old in args) else None
    return setup


@pytest.mark.parametrize("setup", [_timed_out_before("disconnect"), _timed_out_after("disconnect", "harness-cli-claude"),
                                   _timed_out_before("rm"), _timed_out_before("create")],
                         ids=["disconnect-still-on", "disconnect-done", "removal-not-done", "create-not-done"])
def test_a_command_the_client_timed_out_on_exits_1_with_the_network_put_back(docker, tmp_path, monkeypatch, capsys,
                                                                             setup):
    """The client timed out on the first network's disconnect, removal or create. The migration still puts the
    container back on the old network, or restores it, but the engine may yet finish a command it timed out on, so
    it never says nothing changed: it exits 1, with the network as it was found."""
    before = networks_as_found(docker)
    setup(docker)
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == 1, err
    assert err.startswith("error: ") and "timed out" in err
    assert networks_as_found(docker) == before


def _missing_codex(change):
    """A setup under which harness-cli-codex is missing while its compose container exists, with `change` applied."""
    def setup(docker):
        _drop_network(docker, "harness-cli-codex")
        change(docker)
    return setup


def _codex_container_lookup_times_out(docker):
    docker.hook = lambda args: (124, "", "[timed out after 30s]") \
        if args[1:3] == ["container", "inspect"] and args[-1] == "harness-egress-codex" else None


@pytest.mark.parametrize("setup", [
    _missing_codex(lambda docker: _unreadable(docker, "harness-cli-cursor")),
    _missing_codex(lambda docker: _unreadable(docker, "harness-cli-claude", (124, "", "[timed out after 30s]"))),
    _missing_codex(_codex_container_lookup_times_out),
    _missing_codex(_old_engine)],
    ids=["other-network-unreadable", "other-network-timed-out", "container-lookup-timed-out", "engine-27"])
def test_a_missing_network_exits_1_whatever_failure_comes_with_it(docker, tmp_path, monkeypatch, capsys, setup):
    """A CLI network is missing and its compose container was not read and found gone: the trace of a migration that
    stopped part way, or one that can't be ruled out. Another network that can't be read, the container lookup
    timing out or an engine too old does not make it an unchanged exit: the command exits 1 and changes nothing."""
    setup(docker)
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == 1, err
    assert "harness-cli-codex does not exist" in err
    assert changes(docker.calls) == []


def test_a_rerun_after_a_migration_that_left_a_network_missing_exits_1(docker, tmp_path, monkeypatch, capsys):
    """The first run removed a network and could neither make it with the options nor restore it, so the network is
    missing while its compose container remains (exit 1). The rerun refuses on that trace without changing anything,
    and still exits 1: the networks are not the ones the previous daemon ran on."""
    _restore_failed(docker)
    assert migrate_command(tmp_path, monkeypatch, capsys)[0] == 1
    assert networks_as_found(docker)["harness-cli-claude"] == []
    docker.hook = None
    docker.calls.clear()
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == 1, err
    assert "harness-cli-claude does not exist, but harness-egress-claude does" in err
    assert changes(docker.calls) == []


def test_a_rerun_on_mixed_networks_that_changes_nothing_reports_only_its_own_run(docker, tmp_path, monkeypatch,
                                                                                  capsys):
    """The first run replaced the first networks and restored the last one without the options (exit 1). A rerun
    whose create fails again restores that network and changes nothing, so it exits with its own code: it speaks only
    for its own run, and the networks are not the ones the previous daemon ran on before the first run. The
    deployment therefore starts the previous daemon after that code only if the unit was running before its stop."""
    original = networks_as_found(docker)
    _restored_later_network(docker)
    assert migrate_command(tmp_path, monkeypatch, capsys)[0] == 1
    mixed = networks_as_found(docker)
    assert mixed != original
    assert mixed["harness-cli-opencode"] == original["harness-cli-opencode"]
    code, err = migrate_command(tmp_path, monkeypatch, capsys)
    assert code == UNCHANGED, err
    assert networks_as_found(docker) == mixed


def test_a_migration_that_completes_exits_0_and_a_rerun_too(docker, tmp_path, monkeypatch, capsys):
    assert migrate_command(tmp_path, monkeypatch, capsys)[0] == 0
    assert migrate_command(tmp_path, monkeypatch, capsys)[0] == 0


def test_the_sandbox_network_migration_still_exits_1_when_it_refuses(docker, tmp_path, monkeypatch, capsys):
    """Only `--cli-networks` has the code; the sandbox network migration's refusals exit 1 as before."""
    monkeypatch.setattr("harness.config.load", lambda c, d: _cfg(tmp_path))
    _old_engine(docker)
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 1


# --- the checks: --check and harness doctor ---------------------------------------------------------------------------

def _cfg(tmp_path):
    return SimpleNamespace(sandbox=SandboxConfig(), data_dir=tmp_path, db_path=tmp_path / "harness.sqlite3")


@pytest.mark.parametrize("args", [["--cli-networks", "--check"], ["--check"]])
def test_check_reports_a_network_without_an_option(docker, tmp_path, monkeypatch, capsys, args):
    monkeypatch.setattr("harness.config.load", lambda c, d: _cfg(tmp_path))
    migrate()
    nid = docker.net("harness-cli-opencode")
    assert nid is not None
    docker.networks[nid]["options"].pop(IPV6.split("=", 1)[0])
    capsys.readouterr()
    docker.calls.clear()
    assert sandbox_migrate.main([*args, "--config-dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert f"harness-cli-opencode: lacks {IPV6}" in err and sandbox.CLI_MIGRATE_COMMAND in err
    assert docker.calls and changes(docker.calls) == []


def test_check_passes_once_every_network_has_them(docker, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("harness.config.load", lambda c, d: _cfg(tmp_path))
    assert sandbox_migrate.main(["--cli-networks", "--check", "--config-dir", str(tmp_path)]) == 1
    assert sandbox_migrate.main(["--cli-networks", "--config-dir", str(tmp_path)]) == 0
    assert sandbox_migrate.main(["--cli-networks", "--check", "--config-dir", str(tmp_path)]) == 0
    assert sandbox_migrate.main(["--check", "--config-dir", str(tmp_path)]) == 0


def test_the_cli_passes_cli_networks(monkeypatch, tmp_path):
    args = cli._build_parser().parse_args(["sandbox", "migrate-network", "--cli-networks", "--config-dir", str(tmp_path)])
    seen = []
    monkeypatch.setattr(sandbox_migrate, "run", lambda a: seen.append((a.cli_networks, a.check)) or 0)
    assert args.local_handler(args) == 0 and seen == [(True, False)]


def _doctor(docker, cfg):
    def run(args, timeout=20):
        code, out, err = asyncio.run(docker(args))
        return code, (out if code == 0 else err)
    report = doctor.Report()
    original = doctor.run
    doctor.run = run
    try:
        doctor.check_cli_networks(report, cfg)
    finally:
        doctor.run = original
    return report


def test_doctor_fails_a_network_without_an_option_and_passes_it_after_the_migration(docker, capsys):
    cfg = SimpleNamespace(backends={"claude": BackendConfig(enabled=True)})
    report = _doctor(docker, cfg)
    out = capsys.readouterr().out
    assert report.failed == len(FIVE)
    assert f"harness-cli-claude: lacks {IPV4}; lacks {IPV6}" in out and sandbox.CLI_MIGRATE_COMMAND in out
    migrate()
    report = _doctor(docker, cfg)
    out = capsys.readouterr().out
    assert report.failed == 0 and out.count("internal, no host address") == len(FIVE)
    assert "harness-cli-opencode-host" not in out


def test_doctor_passes_a_network_that_does_not_exist(docker, capsys):
    _drop_network(docker, "harness-cli-cursor")
    docker.containers.pop(docker.ctr("harness-egress-cursor"))   # nor does its compose container
    report = _doctor(docker, SimpleNamespace(backends={"cursor": BackendConfig(enabled=True, network="harness-cli-cursor")}))
    assert "harness-cli-cursor not created here" in capsys.readouterr().out
    assert report.failed == len(FIVE) - 1   # the others still lack the options


def test_doctor_fails_a_missing_network_whose_compose_container_remains(docker, capsys):
    migrate()
    _drop_network(docker, "harness-cli-opencode")
    report = _doctor(docker, SimpleNamespace(backends={}))
    out = capsys.readouterr().out
    assert report.failed == 1
    assert "harness-cli-opencode does not exist, but harness-cli-opencode-llm does" in out
    assert "docker compose -f ops/cli-llm/compose.yaml up -d" in out


def test_doctor_fails_a_missing_network_whose_compose_container_it_cannot_inspect(docker, capsys):
    migrate()
    _drop_network(docker, "harness-cli-codex")
    docker.hook = lambda args: (1, "", "Error response from daemon: permission denied") \
        if args[1:3] == ["container", "inspect"] and args[-1] == "harness-egress-codex" else None
    report = _doctor(docker, SimpleNamespace(backends={}))
    assert report.failed == 1
    assert "could not inspect harness-egress-codex: Error response from daemon: permission denied" in \
        capsys.readouterr().out


def test_doctor_fails_a_configured_network_the_checks_do_not_know(docker, capsys):
    """An enabled backend's own `network`, or a renamed `sandbox.proxy_network`, names a network nothing checks or
    migrates: doctor fails it, naming the setting. A disabled backend's is not reported."""
    migrate()
    docker.add_network("my-claude-net", options=opts(IPV4, IPV6))
    cfg = SimpleNamespace(backends={"claude": BackendConfig(enabled=True, network="my-claude-net"),
                                    "codex": BackendConfig(enabled=False, network="other-net")},
                          sandbox=SandboxConfig(proxy_network="my-proxy-net"))
    report = _doctor(docker, cfg)
    out = capsys.readouterr().out
    assert report.failed == 2
    assert "backends.claude.network is 'my-claude-net', which is not a network" in out
    assert "sandbox.proxy_network is 'my-proxy-net', which is not a network" in out
    assert "other-net" not in out and out.count("internal, no host address") == len(FIVE)


def test_a_backend_start_refuses_a_network_the_checks_do_not_know(engine, tmp_path, monkeypatch):
    """The setting is named, no Docker command runs, and the session starts no relay or container."""
    assert "backends.claude.network is 'my-claude-net'" in (
        sandbox.cli_network_problem("my-claude-net", "backends.claude.network") or "")
    assert engine.calls == []
    monkeypatch.setattr(cli_backends, "run_cmd", _docker_ok)
    monkeypatch.setattr(cli_backends, "ready_domain", _none)
    relay = SimpleNamespace(container="harness-s1-mcp", start=lambda: pytest.fail("the relay started"))
    cli = ClaudeSession(session_id="s1", workspace=tmp_path, backend=BackendConfig(enabled=True, network="my-claude-net"),
                        sandbox=SandboxConfig(), system_prompt="system", popen=_no_popen, mcp=relay)
    with pytest.raises(CliBackendError) as refused:
        asyncio.run(cli.start())
    assert refused.value.code == "backend_unavailable"
    assert "backends.claude.network is 'my-claude-net'" in str(refused.value)
    assert sandbox.CLI_MIGRATE_COMMAND + "`" in str(refused.value) and "set backends.claude.network back" in str(refused.value)


def test_a_network_command_refuses_a_renamed_proxy_network(monkeypatch):
    engine = install(monkeypatch)
    box = sandbox.Sandbox("s1", Path("."), SandboxConfig(proxy_network="my-proxy-net"))
    box.container_id = engine.add_container("harness-s1-0c0c0c0c0c0c", "harness-sandbox")
    with pytest.raises(sandbox.SandboxUnavailable, match="sandbox.proxy_network is 'my-proxy-net'"):
        asyncio.run(box._attach_egress([]))
    assert not [c for c in engine.calls if c[1:3] == ["network", "create"]]
