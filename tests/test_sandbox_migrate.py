"""`harness sandbox migrate-network`: replacing the sandbox network with one carrying the gateway options (fake
Docker engine).

Only a network that carries the harness label, or one the owner adopts by its exact ID with exactly the harness's
options, is replaced. Session containers are disposable (their state is on their mounts): the ones on the network
are removed by their full IDs, never reconnected. Every step is checked, the new network is verified, and a rerun is
idempotent."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from sandbox_engine import PROXY, full_id, install

from harness import cli, sandbox, sandbox_migrate
from harness.config import SandboxConfig
from harness.sandbox_migrate import MigrationError, migrate

ICC = "com.docker.network.bridge.enable_icc=false"
ICC_ON = "com.docker.network.bridge.enable_icc=true"
GATEWAY = set(sandbox.NO_HOST_ADDRESS)
OLD = full_id("the old network")
LABEL = {sandbox.OWNER_LABEL: sandbox.SANDBOX_ROLE}


def opts(options: set[str]) -> dict[str, str]:
    return dict(o.split("=", 1) for o in options)


@pytest.fixture
def docker(monkeypatch):
    engine = install(monkeypatch)
    engine.networks.pop(engine.net("harness-sandbox"))
    engine.add_network("harness-sandbox", options=opts({ICC}), labels=dict(LABEL), net_id=OLD)
    proxy, proxy_net = engine.ctr(PROXY), engine.net("harness-sandbox-egress")   # compose puts the proxy on its own
    engine.containers[proxy]["nets"]["harness-sandbox-egress"] = proxy_net      # network too (`--check` looks)
    engine.containers[proxy]["endpoints"].add(proxy_net)
    return engine


def net(docker) -> dict:
    return docker.networks[docker.net("harness-sandbox")]


def change(docker, **kw) -> None:
    n = net(docker)
    if "options" in kw:
        kw["options"] = opts(kw["options"])
        n["gateway"] = "" if kw["options"].get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated" else "172.30.0.1"
    n.update(kw)


def members(docker, **states: str) -> None:
    for name, state in states.items():
        docker.add_container(name, "harness-sandbox", state=state,
                             labels={"agent-harness.session": name.removeprefix("harness-")})


# Members made by these tests mount the workspace `make()` uses, as a session this install knows.
OWNS = sandbox.install_owner("test-install", lambda sid: str(Path(".").resolve()))


def cli_members(docker, tmp_path, **states: str) -> SimpleNamespace:
    """Session containers carrying the install label of an install whose data directory is `tmp_path`, and that
    install's config as the command loads it."""
    for name, state in states.items():
        docker.add_container(name, "harness-sandbox", state=state, labels={
            "agent-harness.session": name.removeprefix("harness-"),
            "agent-harness.install": sandbox.install_identity(tmp_path)})
    return SimpleNamespace(sandbox=SandboxConfig(), data_dir=tmp_path, db_path=tmp_path / "harness.sqlite3")


def run(docker, adopt: str | None = None, cfg: SandboxConfig | None = None) -> list[str]:
    return asyncio.run(migrate(cfg or SandboxConfig(), adopt, owns=OWNS))


def verified(docker) -> dict:
    nid = docker.net("harness-sandbox")
    assert sandbox.network_problems(docker.network_json(nid), sandbox.SANDBOX_ROLE) == []
    return {"id": nid, "members": docker.members(nid)}


def fail_once(docker, match, answer=(1, "", "Error response from daemon: boom"), then=None):
    failed = []

    def hook(args):
        if match(args) and not failed:
            failed.append(args)
            if then:
                then(args)
            return answer
        return None
    docker.hook = hook


def destructive(calls) -> list[list[str]]:
    return [c for c in calls if c[1:3] in (["network", "disconnect"], ["network", "rm"], ["network", "create"],
                                           ["network", "connect"]) or c[1] == "rm"]


def test_a_labelled_network_without_the_options_is_replaced_and_its_containers_removed(docker):
    members(docker, **{"harness-a": "running", "harness-b": "exited"})
    ids = sorted([docker.ctr("harness-a"), docker.ctr("harness-b")])
    done = run(docker)
    net_ = verified(docker)
    assert net_["id"] != OLD and net_["members"] == set()
    assert docker.ctr("harness-a") is None and docker.ctr("harness-b") is None
    assert "2 session container(s) removed" in done[-1]
    calls = destructive(docker.calls)
    # Containers by their full IDs, the old network by the ID inspected; nothing is ever reconnected.
    assert sorted(c[-1] for c in calls if c[1] == "rm") == ids
    assert [c[-1] for c in calls if c[1:3] == ["network", "rm"]] == [OLD]
    assert not [c for c in calls if c[1:3] == ["network", "connect"]]


def test_a_rerun_is_idempotent(docker):
    members(docker, **{"harness-a": "running"})
    run(docker)
    before = len(docker.calls)
    assert run(docker)[0].startswith("harness-sandbox already has")
    assert destructive(docker.calls[before:]) == []


@pytest.mark.parametrize("verb", ["rm", "network rm", "network create"])
def test_a_failed_step_stops_and_a_rerun_finishes_from_what_docker_shows(docker, monkeypatch, verb):
    members(docker, **{"harness-a": "running", "harness-b": "exited"})
    fail_once(docker, lambda args: (args[1] if verb == "rm" else " ".join(args[1:3])) == verb)
    with pytest.raises(MigrationError, match="incomplete migration"):
        run(docker)
    for nid, n in docker.networks.items():   # nothing without the options was created
        if n["name"] == "harness-sandbox" and nid != OLD:
            assert opts(GATEWAY).items() <= n["options"].items()
    docker.hook = None
    run(docker)
    assert verified(docker)["members"] == set()
    assert docker.ctr("harness-a") is None and docker.ctr("harness-b") is None


def test_a_removal_reported_as_a_missing_network_is_not_a_missing_container(docker, monkeypatch):
    """`rm -f` fails with a not-found about something else: the container is inspected on its own, and while it still
    exists the migration stops, with the network untouched."""
    members(docker, **{"harness-a": "running"})
    docker.hook = lambda args: (1, "", "Error response from daemon: network 1234 not found") if args[1] == "rm" else None
    with pytest.raises(MigrationError, match="incomplete migration: removing session container"):
        run(docker)
    assert docker.net("harness-sandbox") == OLD


def test_a_container_gone_before_its_removal_counts_as_removed(docker, monkeypatch):
    members(docker, **{"harness-a": "running"})
    def vanished(args):
        if args[1] == "rm":
            docker.containers.pop(docker.ctr("harness-a"), None)
            return 1, "", "Error response from daemon: removal in progress"
        return None
    docker.hook = vanished
    run(docker)
    verified(docker)


def test_the_new_network_is_verified(docker, monkeypatch):
    def network(args):
        if args[1:3] == ["network", "create"]:
            result = docker._network("create", args[3:], args)
            n = docker.networks[result[1].strip()]
            n["options"] = opts({ICC})
            n["gateway"] = "172.30.0.1"
            return result
        return None
    docker.hook = network
    with pytest.raises(MigrationError, match="incomplete migration: verifying harness-sandbox.*gateway_mode_ipv4"):
        run(docker)


def test_a_running_command_refuses_before_anything_changes(docker):
    members(docker, **{"harness-a": "running", "harness-b": "running"})
    docker.busy.add(docker.ctr("harness-b"))
    with pytest.raises(MigrationError, match="a command is running in harness-b"):
        run(docker)
    assert destructive(docker.calls) == []


def test_a_foreign_member_leaves_the_network_alone(docker):
    members(docker, **{"harness-a": "running"})
    docker.add_container("someone-else", "harness-sandbox")
    with pytest.raises(MigrationError, match="someone-else on harness-sandbox is not a session container"):
        run(docker)
    assert destructive(docker.calls) == []


def known_sessions(tmp_path, **workspaces: str):
    """This install's session database at `tmp_path`, knowing the sessions `workspaces` names ({id: workspace})."""
    with closing(sqlite3.connect(tmp_path / "harness.sqlite3")) as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, workspace TEXT)")
        db.executemany("INSERT INTO sessions VALUES (?, ?)", workspaces.items())
        db.commit()
    return SimpleNamespace(sandbox=SandboxConfig(), data_dir=tmp_path, db_path=tmp_path / "harness.sqlite3")


def test_members_not_provably_this_installs_make_it_refuse_naming_them(docker, tmp_path, monkeypatch, capsys):
    """Only containers this install owns are removed: its label, or a workspace mount of a session it knows. One of
    another install, or one nothing proves is this install's, makes the migration refuse, naming them, before it
    changes anything."""
    ws = tmp_path / "workspaces" / "mine"
    ws.mkdir(parents=True)
    cfg = known_sessions(tmp_path, mine=str(ws))
    monkeypatch.setattr("harness.config.load", lambda c, d: cfg)
    docker.add_container("harness-mine", "harness-sandbox", labels={"agent-harness.session": "mine"},
                         workspace=str(ws.resolve()))
    docker.add_container("harness-theirs", "harness-sandbox", labels={"agent-harness.session": "theirs",
                                                                       "agent-harness.install": "another-install"})
    docker.add_container("harness-unknown", "harness-sandbox", labels={"agent-harness.session": "unknown"},
                         workspace="/srv/somewhere/unknown")
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "harness-theirs" in err and "harness-unknown" in err and "harness-mine" not in err
    assert destructive(docker.calls) == []
    for name in ("harness-theirs", "harness-unknown"):
        asyncio.run(docker.answer(["docker", "rm", "-f", docker.ctr(name)]))   # the test's own cleanup of them
    docker.add_container("harness-labelled", "harness-sandbox", labels={
        "agent-harness.session": "gone", "agent-harness.install": sandbox.install_identity(tmp_path)})
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 0
    assert docker.ctr("harness-mine") is None and docker.ctr("harness-labelled") is None
    assert "2 session container(s) removed" in capsys.readouterr().out


# Adoption: no heuristics. Without the label, only an explicit --adopt of the exact ID with exact options.

@pytest.mark.parametrize("options", [set(), {ICC}, {ICC_ON}], ids=["icc-missing", "legacy-icc-off", "icc-on"])
def test_an_unlabelled_network_is_never_replaced_without_adopt(docker, options):
    """Even an empty internal bridge with exactly the options an older release used."""
    change(docker, labels={}, options=options)
    with pytest.raises(MigrationError, match=f"--adopt {OLD}"):
        run(docker)
    assert destructive(docker.calls) == []


@pytest.mark.parametrize("options", [{ICC}, {ICC, *GATEWAY}], ids=["legacy", "isolated-unlabelled"])
def test_adopt_with_the_exact_id_and_exact_options_replaces_it(docker, options):
    change(docker, labels={}, options=options)
    members(docker, **{"harness-a": "exited"})
    run(docker, adopt=OLD)
    assert verified(docker)["id"] != OLD


@pytest.mark.parametrize("adopt, why", [
    (OLD[:12], "full 64-character ID"),
    (full_id("another network"), "is not harness-sandbox"),
    (OLD.upper(), "full 64-character ID"),
    (OLD + "0", "full 64-character ID"),
], ids=["short", "wrong", "uppercase", "too-long"])
def test_adopt_refuses_anything_but_the_exact_id(docker, adopt, why):
    change(docker, labels={})
    with pytest.raises(MigrationError, match=why):
        run(docker, adopt=adopt)
    assert destructive(docker.calls) == []


@pytest.mark.parametrize("change, why", [
    ({"options": set()}, "options"),
    ({"options": {ICC_ON}}, "options"),
    ({"options": {ICC, "com.docker.network.bridge.name=harness-api0"}}, "options"),
    ({"options": {ICC, "com.docker.network.bridge.gateway_mode_ipv4=isolated"}}, "options"),
    ({"internal": False}, "not internal"),
    ({"driver": "macvlan"}, "driver"),
    ({"labels": {"com.docker.compose.network": "harness-sandbox"}}, "labels"),
], ids=["no-icc", "icc-on", "bridge-name", "one-gateway-option", "not-internal", "driver", "compose-label"])
def test_adopt_refuses_a_network_whose_options_are_not_exactly_the_harnesss(docker, change, why):
    globals()["change"](docker, **{"labels": {}, **change})
    with pytest.raises(MigrationError, match=why):
        run(docker, adopt=OLD)
    assert destructive(docker.calls) == []


def test_adopt_of_a_missing_network_refuses(docker):
    docker.networks.pop(OLD)
    with pytest.raises(MigrationError, match="does not exist"):
        run(docker, adopt=OLD)
    assert destructive(docker.calls) == []


@pytest.mark.parametrize("name", ["harness-app-api", "harness-cli-claude", "bridge", "harness-egress",
                                  "harness-sandbox-egress"])
def test_protected_networks_are_never_replaced(docker, name):
    if docker.net(name) is None:
        docker.add_network(name, options=opts({ICC}), labels=dict(LABEL))
    with pytest.raises(MigrationError, match="not a sandbox network this command may replace"):
        run(docker, cfg=SandboxConfig(network=name))
    assert destructive(docker.calls) == []


def test_an_isolated_labelled_network_is_left_as_it_is(docker):
    change(docker, options={ICC, *GATEWAY})
    assert run(docker)[0].startswith("harness-sandbox already has")
    assert destructive(docker.calls) == []


def test_a_missing_network_is_created_and_verified(docker):
    docker.networks.pop(OLD)
    run(docker)
    verified(docker)


def test_an_unrelated_not_found_from_inspect_stops_it(docker):
    docker.hook = lambda args: (1, "", "Error response from daemon: authorization denied by plugin authz: network policy "
                                "not found") if args[1:3] == ["network", "inspect"] else None
    with pytest.raises(sandbox.SandboxUnavailable, match="could not inspect network"):
        run(docker)
    assert destructive(docker.calls) == []


@pytest.mark.parametrize("version", ["27.5.1", "", "28.0.not-a-version", "29.-1.0", "28.garbage"])
def test_an_old_or_unreadable_engine_refuses_before_anything(docker, version):
    docker.version = version
    with pytest.raises(sandbox.SandboxUnavailable):
        run(docker)
    assert destructive(docker.calls) == []


def test_old_per_command_proxy_networks_are_removed(docker):
    change(docker, options={ICC, *GATEWAY})
    members(docker, **{"harness-a": "running"})
    old = docker.add_network("harness-sandbox-egress-a", labels={"agent-harness.egress": "a"})
    for member in (docker.ctr("harness-a"), docker.ctr(PROXY)):
        asyncio.run(docker.answer(["docker", "network", "connect", old, member]))
    docker.add_network("harness-sandbox-egress-b", options=opts(GATEWAY),
                       labels={"agent-harness.egress": "b", sandbox.OWNER_LABEL: sandbox.EGRESS_ROLE})
    done = run(docker)
    assert docker.net("harness-sandbox-egress-a") is None
    assert docker.net("harness-sandbox-egress-b") is not None
    assert any("harness-sandbox-egress-a" in line for line in done)


def test_the_cli_runs_it_locally(monkeypatch, tmp_path):
    args = cli._build_parser().parse_args(["sandbox", "migrate-network", "--adopt", OLD, "--config-dir", str(tmp_path)])
    assert args.local_handler is cli._cmd_sandbox_migrate
    seen = []
    monkeypatch.setattr(sandbox_migrate, "run", lambda a: seen.append((a.adopt, a.config_dir)) or 0)
    assert args.local_handler(args) == 0 and seen == [(OLD, str(tmp_path))]


def test_the_command_reports_a_failure_and_exits_1(docker, tmp_path, monkeypatch, capsys):
    cfg = cli_members(docker, tmp_path, **{"harness-a": "running"})
    docker.busy.add(docker.ctr("harness-a"))
    monkeypatch.setattr("harness.config.load", lambda c, d: cfg)
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 1
    assert "a command is running in harness-a" in capsys.readouterr().err
    docker.busy.clear()
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 0
    assert "replaced" in capsys.readouterr().out


@pytest.mark.parametrize("network, code", [("verified", 0), ("without the options", 1), ("missing", 1),
                                           ("unlabelled", 1)])
def test_check_changes_nothing_and_passes_only_a_verified_network(docker, tmp_path, monkeypatch, capsys, network,
                                                                  code):
    if network == "verified":
        change(docker, options={ICC, *sandbox.NO_HOST_ADDRESS})
    elif network == "missing":
        docker.networks.pop(OLD)
    elif network == "unlabelled":
        change(docker, options={ICC, *sandbox.NO_HOST_ADDRESS}, labels={})
    monkeypatch.setattr("harness.config.load", lambda c, d: SimpleNamespace(sandbox=SandboxConfig(), data_dir=tmp_path))
    assert sandbox_migrate.main(["--check", "--config-dir", str(tmp_path)]) == code
    out = capsys.readouterr()
    assert ("is a verified sandbox network" in out.out) if code == 0 else ("error: harness-sandbox" in out.err)
    assert destructive(docker.calls) == []


def test_the_cli_passes_check(monkeypatch, tmp_path):
    args = cli._build_parser().parse_args(["sandbox", "migrate-network", "--check", "--config-dir", str(tmp_path)])
    seen = []
    monkeypatch.setattr(sandbox_migrate, "run", lambda a: seen.append(a.check) or 0)
    assert args.local_handler(args) == 0 and seen == [True]


def test_a_create_that_fails_after_the_removal_leaves_check_failing(docker, tmp_path, monkeypatch, capsys):
    """What the Linux deployment's rollback relies on: a migration whose create fails after it removed the network
    exits 1, and `--check` then exits 1 too, so the previous daemon is not started on a network that is not verified."""
    cfg = cli_members(docker, tmp_path, **{"harness-a": "exited"})
    monkeypatch.setattr("harness.config.load", lambda c, d: cfg)
    docker.hook = lambda args: (1, "", "Error response from daemon: an unexpected failure") \
        if args[1:3] == ["network", "create"] else None
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 1
    assert docker.net("harness-sandbox") is None
    assert sandbox_migrate.main(["--check", "--config-dir", str(tmp_path)]) == 1
    assert "harness-sandbox does not exist" in capsys.readouterr().err
    docker.hook = None
    assert sandbox_migrate.main(["--config-dir", str(tmp_path)]) == 0
    assert sandbox_migrate.main(["--check", "--config-dir", str(tmp_path)]) == 0
