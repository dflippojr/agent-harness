"""Give the sandbox network the gateway options: harness sandbox migrate-network [--check] [--cli-networks] [--adopt NETWORK_ID] [--config-dir DIR]

Docker can't change a network's options in place, so the network is replaced. Session containers are disposable:
everything a session keeps lives on its mounts (the workspace bind mount and the pip/npm cache volumes), and the
daemon already creates a container again with a notice whenever one is gone. So this command keeps no recovery state
and reconnects nothing. It removes the session containers on the network, removes the network by the ID it inspected,
creates it again with the options and verifies it. A rerun after any failure starts from what Docker shows and is
idempotent. Run it with the daemon stopped (the Linux deployment does it in its stop/start window); a member with a
running command makes it refuse before it changes anything.

It replaces only a network that is positively the harness's:

- one carrying the label `agent-harness.network=sandbox`, which the harness puts on every sandbox network it creates;
- or one the owner names with `--adopt <full network ID>`, which must be the configured network's exact ID and have
  exactly the options the harness creates it with: a bridge, internal, no labels, ICC off, and either both gateway
  options (`isolated`) or neither (as releases before them created it).

`--check` changes nothing and exits 1 unless the network is already a verified sandbox network; the Linux deployment
uses it before restarting a rolled-back daemon after a failed migration.

Only session containers this install owns are removed: ones carrying its install label, or, made before containers
carried one, ones mounting the workspace of a session in its own database (read, never written). A member that is
another install's, or that nothing proves is this install's, makes it refuse, naming the members, before anything
changes; a per-command proxy network holding one is left alone.

Anything else is refused with a message saying what to do. Docker's own networks, `harness-app-api`, the CLI
networks and the proxy networks are never replaced as the sandbox network. Per-command proxy networks
(`<proxy_network>-<session id>`) made before the options are removed after their members are taken off; each command
makes a new one.

`--cli-networks` gives the same options to the internal networks the compose files make (`sandbox.CLI_NETWORKS`: each
CLI backend's network and the sandbox proxy's own network). Each one that exists without them is replaced, but only
one its compose file made (its compose project and network labels), and only when its one compose container (the
backend's egress proxy, the sandbox proxy, or the opencode forwarder) is its only member: a backend container still on
any of them makes it refuse before anything changes. That container is taken off, the network is removed by the ID
inspected and created again with the options and the old labels (without compose's hash of the old definition), it is
verified, and the container is put back with its service name as its alias. If the new network can't be created or
verified, the old definition is restored and the container put back, and the command fails. `--check` checks these
networks too; one that does not exist passes (compose creates it with the options).

A `--cli-networks` run that fails and leaves every CLI network as it was before it exits with `UNCHANGED_EXIT` (3),
not 1: a refusal before any change, an engine or inspection failure, or a failed step after which Docker shows the
old network as it was inspected (its driver, options, labels and members), with no other network changed before it.
A disconnect, removal or create the Docker client timed out on exits 1, even once the old network is back: the
engine may still complete it. A network that is missing while its compose container exists, the trace of a migration
that stopped part way, exits 1 although the run changed nothing, and so does one whose compose container can't be
read, whatever other failure comes with it (another network that can't be inspected, an engine too old). The code
speaks only for this run: the Linux deployment starts the previous daemon again after it only if that daemon was
running before the deployment stopped it. Any other failure exits 1.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Callable

from . import sandbox
from .config import SandboxConfig
from .sandbox import (CLI_NETWORKS, EGRESS_ROLE, FULL_ID, ICC_OFF, ICC_OFF_NETWORKS, NO_HOST_ADDRESS,
                      NO_HOST_ADDRESS_OPTIONS, OWNER_LABEL, SANDBOX_NETWORK_OPTIONS, SANDBOX_ROLE, SESSION_LABEL,
                      SandboxUnavailable, attachments, cli_network_problems, container_not_found, inspect_network,
                      network_problems)

# Never replaced, whatever their members: Docker's own networks and the ones other parts of the install own.
PROTECTED = frozenset({"bridge", "host", "none", "harness-app-api"})
PROTECTED_PREFIXES = ("harness-cli-",)
def _options(*opts: str) -> dict[str, str]:
    return {key: value for key, _, value in (opt.partition("=") for opt in opts)}


_LEGACY_OPTIONS = _options(ICC_OFF)
_ISOLATED_OPTIONS = _options(ICC_OFF, *NO_HOST_ADDRESS)


# `--cli-networks` failed and left every CLI network as it was before the command.
UNCHANGED_EXIT = 3
TIMED_OUT = 124   # run_cmd's code for a client stopped at its time limit; the engine may still finish the command


class MigrationError(Exception):
    """The migration refused, or stopped part way (the message says which). `changed` is False only where the code
    raising it knows that the networks are as they were before the command and that nothing it changed remains;
    anything else counts as a change."""

    def __init__(self, message: str, *, changed: bool = True):
        super().__init__(message)
        self.changed = changed


def _stopped(step: str, detail: str, command: str = "", *, changed: bool = True) -> MigrationError:
    return MigrationError(f"incomplete migration: {step} failed: {detail.strip()[:300]}. Fix the cause and run "
                          f"`{command or sandbox.MIGRATE_COMMAND}` again; it starts over from what Docker shows",
                          changed=changed)


async def _docker(*args: str) -> tuple[int, str, str]:
    return await sandbox.run_cmd(["docker", *args], timeout=60)


def check_protected(cfg: SandboxConfig) -> None:
    net = cfg.network
    if net in PROTECTED or net.startswith(PROTECTED_PREFIXES) or net in {cfg.egress_network, cfg.proxy_network}:
        raise MigrationError(f"{net} is not a sandbox network this command may replace")


def check_owned(info: dict, net: str, adopt: str | None) -> None:
    """The network carries the harness ownership label, or the owner adopted it by its exact ID and it has exactly
    the options the harness creates it with."""
    labels = info.get("Labels") or {}
    if labels.get(OWNER_LABEL) == SANDBOX_ROLE:
        return
    if adopt is None:
        raise MigrationError(
            f"{net} does not carry the label {OWNER_LABEL}={SANDBOX_ROLE}, so it is not replaced automatically. If it "
            f"is this install's sandbox network, stop the daemon and run: {sandbox.MIGRATE_COMMAND} --adopt "
            f"{info['Id']}")
    why = []
    if labels:
        why.append(f"it has labels ({', '.join(sorted(labels))})")
    if info.get("Driver") != "bridge":
        why.append(f"its driver is {info.get('Driver')!r}")
    if info.get("Internal") is not True:
        why.append("it is not internal")
    if (info.get("Options") or {}) not in (_LEGACY_OPTIONS, _ISOLATED_OPTIONS):
        why.append(f"its options {info.get('Options') or {}} are not exactly the ones the harness creates")
    if why:
        raise MigrationError(f"--adopt {adopt}: {net} is not a network the harness created ({'; '.join(why)}), so "
                             "it is left alone")


async def members_of(network_id: str) -> list[str]:
    """The full IDs of every container on the network, running or stopped."""
    code, out, err = await _docker("ps", "-a", "--no-trunc", "--filter", f"network={network_id}", "--format", "{{.ID}}")
    if code != 0:
        raise MigrationError(f"could not list the containers on network {network_id}: {(err or out).strip()[:300]}")
    members = out.split()
    bad = [m for m in members if not FULL_ID.fullmatch(m)]
    if bad:
        raise MigrationError(f"could not read the containers on network {network_id}: {', '.join(bad)[:200]}")
    return members


async def check_members(net: str, members: list[str], allowed: frozenset[str] = frozenset()) -> None:
    """Every member is a session container (or in `allowed`, by name) with no command running."""
    for member in members:
        code, out, err = await _docker("container", "inspect", "-f",
                                       f'{{{{json .ExecIDs}}}} {{{{.Name}}}} {{{{index .Config.Labels "{SESSION_LABEL}"}}}}',
                                       member)
        if code != 0:
            raise MigrationError(f"could not inspect container {member} on {net}: {(err or out).strip()[:300]}")
        execs, name, session = (out.strip().split(" ", 2) + ["", ""])[:3]
        name = name.lstrip("/")
        if not session.strip() and name not in allowed:
            raise MigrationError(f"{name or member} on {net} is not a session container, so {net} is left alone")
        if execs not in ("null", "[]"):
            raise MigrationError(f"a command is running in {name or member} on {net}; stop the daemon, wait for it "
                                 "to end and run the command again. Nothing was changed")


async def foreign_members(members: list[str], owns: Callable[[dict], bool]) -> list[str]:
    """The names of the members that are not provably this install's (`owns(inspection)`). An inspection that fails
    raises SandboxUnavailable, before anything changes."""
    foreign = []
    for member in members:
        info = await sandbox.inspect_container(member)
        if info is not None and not owns(info):
            foreign.append(str(info.get("Name") or member).lstrip("/"))
    return foreign


def workspace_reader(db_path: Path) -> Callable[[str], str | None]:
    """A session's resolved workspace from the install's database, opened read-only; None if it is not there."""
    def workspace_of(sid: str) -> str | None:
        if not db_path.is_file():
            return None
        try:
            with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT workspace FROM sessions WHERE id = ?", (sid,)).fetchone()
        except sqlite3.Error:
            return None
        return str(Path(row[0]).resolve()) if row and row[0] else None
    return workspace_of


async def _remove_container(net: str, member: str) -> None:
    code, out, err = await _docker("rm", "-f", member)
    if code == 0:
        return
    code2, out2, err2 = await _docker("container", "inspect", "-f", "{{.Id}}", member)
    if code2 != 0 and container_not_found(f"{out2}\n{err2}", member):
        return
    raise _stopped(f"removing session container {member} from {net}", err or out)


async def _create_verified(net: str, replaced: str | None = None) -> dict:
    code, out, err = await _docker("network", "create", *SANDBOX_NETWORK_OPTIONS, net)
    if code != 0:
        raise _stopped(f"creating {net} with {' and '.join(NO_HOST_ADDRESS)}", err or out)
    made = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not FULL_ID.fullmatch(made):
        raise _stopped(f"verifying {net}", "Docker did not print the new network's ID")
    info = await inspect_network(made)
    if info is None or info.get("Name") != net:
        raise _stopped(f"verifying {net}", "it does not exist under that name after the create")
    problems = network_problems(info, SANDBOX_ROLE)
    if problems or info["Id"] == replaced:
        raise _stopped(f"verifying {net}", "; ".join(problems) or "it is still the network it replaces")
    return info


async def remove_old_proxy_networks(cfg: SandboxConfig, owns: Callable[[dict], bool]) -> list[str]:
    """Remove each per-command proxy network the harness made before the gateway options (its members taken off
    first), unless a member other than the proxy is not this install's. Returns a line for each: removed or left."""
    code, out, err = await _docker("network", "ls", "--no-trunc", "--filter", "label=agent-harness.egress",
                                   "--format", "{{.ID}} {{.Name}}")
    if code != 0:
        raise MigrationError(f"could not list the per-command proxy networks: {(err or out).strip()[:300]}")
    removed = []
    for line in out.splitlines():
        network_id, _, name = line.strip().partition(" ")
        if not name.startswith(f"{cfg.proxy_network}-") or not FULL_ID.fullmatch(network_id):
            continue
        info = await inspect_network(network_id)
        if info is None or not [p for p in network_problems(info, EGRESS_ROLE) if "label" not in p]:
            continue
        members = await members_of(network_id)
        await check_members(name, members, allowed=frozenset({sandbox.proxy_container(cfg)}))
        foreign = [m for m in await foreign_members(members, owns) if m != sandbox.proxy_container(cfg)]
        if foreign:
            removed.append(f"left {name} alone: {', '.join(foreign)} not this install's")
            continue
        for member in members:
            code, out, err = await _docker("network", "disconnect", "-f", network_id, member)
            if code != 0:
                raise _stopped(f"taking {member} off {name}", err or out)
        code, out, err = await _docker("network", "rm", network_id)
        if code != 0:
            raise _stopped(f"removing {name}", err or out)
        removed.append(f"removed {name}, a per-command proxy network without the options")
    return removed


async def migrate(cfg: SandboxConfig, adopt: str | None = None, *, owns: Callable[[dict], bool]) -> list[str]:
    """Replace the install's sandbox network with one carrying the gateway options and the ownership label, if it
    is not one already. `owns(container inspection)` says whether a member is this install's (`install_owner`).
    Returns what was done, one line each. Raises MigrationError or SandboxUnavailable."""
    await sandbox.ensure_engine()
    check_protected(cfg)
    net = cfg.network
    if adopt is not None and not FULL_ID.fullmatch(adopt):
        raise MigrationError(f"--adopt needs the network's full 64-character ID (docker network inspect -f "
                             f"'{{{{.Id}}}}' {net}), not {adopt!r}")
    info = await inspect_network(net)
    done = []
    if info is not None and adopt is not None and info["Id"] != adopt:
        raise MigrationError(f"--adopt {adopt} is not {net}, whose ID is {info['Id']}; nothing was changed")
    if info is None:
        if adopt is not None:
            raise MigrationError(f"--adopt {adopt}: {net} does not exist; nothing was changed")
        await _create_verified(net)
        done.append(f"{net} created with {' and '.join(NO_HOST_ADDRESS)}")
    elif not network_problems(info, SANDBOX_ROLE):
        done.append(f"{net} already has {' and '.join(NO_HOST_ADDRESS)}")
    else:
        check_owned(info, net, adopt)
        old = info["Id"]
        members = await members_of(old)
        await check_members(net, members)
        foreign = await foreign_members(members, owns)
        if foreign:
            raise MigrationError(f"{', '.join(foreign)} on {net} not provably this install's (no install label of "
                                 "this install and no workspace mount of a session it knows), so nothing was changed. "
                                 "Remove them, or the install that owns them, first")
        for member in members:
            await _remove_container(net, member)
        left = await members_of(old)
        if left:
            raise _stopped(f"emptying {net}", f"containers still on it: {', '.join(left)}")
        code, out, err = await _docker("network", "rm", old)
        if code != 0:
            raise _stopped(f"removing {net} ({old})", err or out)
        await _create_verified(net, replaced=old)
        done.append(f"{net} replaced with {' and '.join(NO_HOST_ADDRESS)}; {len(members)} session container(s) "
                    "removed, created again on next use")
    done += await remove_old_proxy_networks(cfg, owns)
    return done


async def check(cfg: SandboxConfig) -> str:
    """Change nothing: raise MigrationError unless the configured network is a verified sandbox network (labelled,
    internal, both gateway options isolated, ICC off, no gateway address). Returns a line saying so."""
    net = cfg.network
    info = await inspect_network(net)
    if info is None:
        raise MigrationError(f"{net} does not exist")
    problems = network_problems(info, SANDBOX_ROLE)
    if problems:
        raise MigrationError(f"{net} is not a verified sandbox network: {'; '.join(problems)}. Run "
                             f"`{sandbox.MIGRATE_COMMAND}`")
    return f"{net} is a verified sandbox network ({info['Id']})"


# --- the CLI networks ------------------------------------------------------------------------------------------------

COMPOSE_PROJECT = "com.docker.compose.project"
COMPOSE_NETWORK = "com.docker.compose.network"
COMPOSE_HASH = "com.docker.compose.config-hash"   # compose's hash of the definition it made the network from


def _cli_stopped(step: str, detail: str, *, changed: bool = True) -> MigrationError:
    return _stopped(step, detail, sandbox.CLI_MIGRATE_COMMAND, changed=changed)


def check_cli_owned(net: str, info: dict) -> None:
    """The network was made by its compose file: a bridge carrying that file's compose project and network labels."""
    project = CLI_NETWORKS[net][0]
    labels = info.get("Labels") or {}
    if labels.get(COMPOSE_PROJECT) != project or labels.get(COMPOSE_NETWORK) != net or info.get("Driver") != "bridge":
        raise MigrationError(f"{net} was not made by its compose file (a bridge of compose project {project}), so it "
                             "is left alone; nothing was changed")


async def _cli_members(net: str, info: dict) -> list[str]:
    """The full IDs of the network's members, all of which must be its compose container; anything else refuses."""
    container = CLI_NETWORKS[net][2]
    keep, others = [], []
    for member in await members_of(info["Id"]):
        found = await sandbox.inspect_container(member)
        if found is None:
            continue
        name = str(found.get("Name") or member).lstrip("/")
        if name == container:
            keep.append(member)
        else:
            others.append(name)
    if others:
        raise MigrationError(f"{', '.join(others)} still use {net}: stop the daemon, wait for the backend's containers "
                             "to end and run the command again. Nothing was changed")
    return keep


def _cli_create_args(net: str, labels: dict) -> list[str]:
    icc = ["-o", ICC_OFF] if net in ICC_OFF_NETWORKS else []
    return ["network", "create", "--driver", "bridge", "--internal", *icc, *NO_HOST_ADDRESS_OPTIONS,
            *[arg for key, value in sorted(labels.items()) if key != COMPOSE_HASH for arg in ("--label", f"{key}={value}")],
            net]


def _restore_args(net: str, info: dict) -> list[str]:
    """`docker network create` arguments for the network as it was inspected: its driver, options and labels."""
    return ["network", "create", "--driver", str(info.get("Driver") or "bridge"),
            *(["--internal"] if info.get("Internal") is True else []),
            *[arg for key, value in sorted((info.get("Options") or {}).items()) for arg in ("-o", f"{key}={value}")],
            *[arg for key, value in sorted((info.get("Labels") or {}).items()) for arg in ("--label", f"{key}={value}")],
            net]


async def _connect(net: str, members: list[str]) -> None:
    """Put each member back on `net` with its compose service name as its alias, as compose does."""
    service = CLI_NETWORKS[net][1]
    for member in members:
        code, out, err = await _docker("network", "connect", "--alias", service, net, member)
        if code != 0:
            raise _cli_stopped(f"putting {CLI_NETWORKS[net][2]} back on {net}", err or out)


async def _create_cli_verified(net: str, info: dict) -> None:
    """Create `net` with the options and verify it, or remove what was made and raise. The error's `changed` says
    whether a network it made may remain: one whose ID Docker did not print, or whose removal failed."""
    code, out, err = await _docker(*_cli_create_args(net, info.get("Labels") or {}))
    if code != 0:
        raise _cli_stopped(f"creating {net} with {' and '.join(NO_HOST_ADDRESS)}", err or out,
                           changed=code == TIMED_OUT)
    made = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not FULL_ID.fullmatch(made):
        raise _cli_stopped(f"verifying {net}", "Docker did not print the new network's ID")
    try:
        new = await inspect_network(made)
    except SandboxUnavailable as e:
        raise _cli_stopped(f"verifying {net}", str(e), changed=not await _removed(made)) from e
    problems = ["it does not exist under that name after the create"] if new is None or new.get("Name") != net \
        else cli_network_problems(net, new) or (["it is still the network it replaces"] if new["Id"] == info["Id"] else [])
    if problems:
        raise _cli_stopped(f"verifying {net}", "; ".join(problems), changed=not await _removed(made))


async def _removed(network_id: str) -> bool:
    """Remove a network the migration made; whether Docker removed it."""
    code, _out, _err = await _docker("network", "rm", network_id)
    return code == 0


async def _replace_cli(net: str, info: dict, members: list[str]) -> str:
    old = info["Id"]
    code = 0
    try:
        for member in members:
            code, out, err = await _docker("network", "disconnect", "-f", old, member)
            if code != 0:
                raise _cli_stopped(f"taking {CLI_NETWORKS[net][2]} off {net}", err or out)
        code, out, err = await _docker("network", "rm", old)
        if code != 0:
            raise _cli_stopped(f"removing {net} ({old})", err or out)
    except MigrationError as e:
        # A command that failed may still have been done: it is as it was only once Docker shows the old network with
        # every member back on it. A command the client timed out on may still be done after that, so it never is.
        try:
            back = await _members_back(net, old, members)
        except MigrationError as failed:
            raise MigrationError(f"{e}; {failed}") from e
        e.changed = code == TIMED_OUT or not back
        raise
    try:
        await _create_cli_verified(net, info)
    except (MigrationError, SandboxUnavailable) as e:
        try:
            code, out, err = await _docker(*_restore_args(net, info))
            if code != 0:
                raise _cli_stopped(f"restoring the previous {net}", err or out) from e
            await _connect(net, members)
        except MigrationError as restore:
            raise MigrationError(f"{e}; {restore}") from e
        # It is as it was only if Docker shows the restored network as the old one, and no network the create made
        # remains.
        differences = await _restore_differences(out, net, info, members)
        if differences:
            raise MigrationError(f"{e}; the previous {net} was made again without the options, but not as it was: "
                                 f"{'; '.join(differences)}") from e
        raise MigrationError(f"{e}; the previous {net} was restored, without the options",
                             changed=not isinstance(e, MigrationError) or e.changed) from e
    await _connect(net, members)
    return f"{net} replaced with {' and '.join(NO_HOST_ADDRESS)}" + \
        (f"; {CLI_NETWORKS[net][2]} put back on it" if members else "")


async def _members_back(net: str, old: str, members: list[str]) -> bool:
    """After a failed disconnect or removal: put each member that is off the old network (ID `old`) back on it, and
    whether Docker then shows that network with every member on it. A network that is gone or can't be read is not
    as it was. Raises MigrationError when putting a member back fails."""
    try:
        info = await inspect_network(old)
        if info is None or info.get("Id") != old or info.get("Name") != net:
            return False
        on = set(await members_of(old))
    except (MigrationError, SandboxUnavailable):
        return False
    await _connect(net, [member for member in members if member not in on])
    try:
        return set(members) <= set(await members_of(old))
    except MigrationError:
        return False


async def _restore_differences(out: str, net: str, info: dict, members: list[str]) -> list[str]:
    """How the network the restore made (its create printed `out`) differs from `info`, the inspection of the one it
    replaces: its name, driver, internal flag, options, labels and members. Anything that can't be read differs."""
    made = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not FULL_ID.fullmatch(made):
        return ["Docker did not print its ID"]
    try:
        new = await inspect_network(made)
        on = set(await members_of(made)) if new is not None else set()
    except (MigrationError, SandboxUnavailable) as e:
        return [str(e)]
    if new is None:
        return ["it does not exist after the create"]
    want = {"Name": net, "Driver": info.get("Driver") or "bridge", "Internal": info.get("Internal") is True}
    seen = {"Name": new.get("Name"), "Driver": new.get("Driver"), "Internal": new.get("Internal") is True}
    differences = [f"its {key.lower()} is {seen[key]!r}, not {want[key]!r}" for key in want if seen[key] != want[key]]
    differences += [f"its {key.lower()} differ" for key in ("Options", "Labels")
                    if (new.get(key) or {}) != (info.get(key) or {})]
    if on != set(members):
        differences.append("its members are not the ones it had")
    return differences


async def _off_network(net: str) -> dict | None:
    """The inspection of the network's compose container when it exists but is not on `net` (a migration that
    stopped before it was put back), else None. A container whose networks can't be read counts as not on it."""
    found = await sandbox.inspect_container(CLI_NETWORKS[net][2])
    if found is None:
        return None
    nets = attachments(found)
    return None if nets is not None and net in nets else found


async def _rejoin(net: str) -> str | None:
    """Put the network's compose container back on the verified `net` if it exists and is not on it (a rerun after
    a migration that stopped before it was put back)."""
    found = await _off_network(net)
    if found is None:
        return None
    await _connect(net, [str(found["Id"])])
    return f"{CLI_NETWORKS[net][2]} put back on {net}"


async def _missing_with_container(net: str) -> str | None:
    """For a network that does not exist: what to run when its compose container still does (a migration that
    stopped after removing the old network and before a new one was made), else None."""
    project, _service, container = CLI_NETWORKS[net]
    if await sandbox.inspect_container(container) is None:
        return None
    return f"{container} does; run `docker compose -f {sandbox.CLI_COMPOSE_FILES[project]} up -d` to make it again"


async def migrate_cli_networks() -> list[str]:
    """Give each CLI network (`CLI_NETWORKS`) that exists without the gateway options the options, as the module
    docstring says. Every network is inspected and its members checked before anything changes. Returns what was
    done, one line each. Raises MigrationError or SandboxUnavailable."""
    plan, done = await _plan_cli_networks()
    return done + await _apply_cli_networks(plan)


async def _missing_trace(net: str) -> str | None:
    """For a network that does not exist: why that is the trace of a migration that stopped part way, or may be,
    unless its compose container was read and does not exist (None)."""
    try:
        orphan = await _missing_with_container(net)
    except SandboxUnavailable as e:
        project, _service, container = CLI_NETWORKS[net]
        return (f"{net} does not exist, and whether {container} does could not be read ({e}); if it does, run "
                f"`docker compose -f {sandbox.CLI_COMPOSE_FILES[project]} up -d` to make it again")
    return f"{net} does not exist, but {orphan}" if orphan else None


async def _plan_cli_networks() -> tuple[list[tuple[str, dict | None, list[str]]], list[str]]:
    """Inspect every CLI network and check its members, changing nothing: what to replace, and a line for each that
    needs nothing. Raises MigrationError or SandboxUnavailable, all of which leave the networks as they were. Only
    the refusal on a missing network whose compose container exists or can't be read says it changed (see the module
    docstring): it comes before any other, even an engine too old or a network that can't be inspected."""
    try:
        await sandbox.ensure_engine()
        engine_error = None
    except SandboxUnavailable as e:
        engine_error = e
    found: dict[str, dict | None] = {}
    unread: SandboxUnavailable | None = None
    for net in CLI_NETWORKS:
        try:
            found[net] = await inspect_network(net)
        except SandboxUnavailable as e:
            unread = unread or e
    missing = [trace for net, info in found.items() if info is None and (trace := await _missing_trace(net))]
    if missing:
        # This run changed nothing, but the networks are the ones a migration that stopped part way left, not the
        # ones a daemon ran on.
        raise MigrationError(f"{'; '.join(missing)}, then run the command again. Nothing was changed", changed=True)
    for error in (engine_error, unread):
        if error is not None:
            raise error
    plan, done = [], []
    try:
        for net, info in found.items():
            if info is None:
                done.append(f"{net} does not exist here; compose creates it with {' and '.join(NO_HOST_ADDRESS)}")
            elif not cli_network_problems(net, info):
                done.append(f"{net} already has {' and '.join(NO_HOST_ADDRESS)}")
                plan.append((net, None, []))
            else:
                check_cli_owned(net, info)
                plan.append((net, info, await _cli_members(net, info)))
    except MigrationError as e:
        e.changed = False   # a refusal or a failed read before any change
        raise
    return plan, done


async def _apply_cli_networks(plan: list[tuple[str, dict | None, list[str]]]) -> list[str]:
    """Replace each planned network and put back each compose container that is off its verified network. A
    MigrationError says it changed nothing only when its own network is as it was and no network before it changed."""
    done: list[str] = []
    for net, info, members in plan:
        try:
            if info is not None:
                done.append(await _replace_cli(net, info, members))
            # A compose container that was already off the network (a migration that stopped before it was put
            # back, or a restore that could not put it back) goes on the verified one.
            line = await _rejoin(net)
        except MigrationError as e:
            e.changed = e.changed or bool(done)
            raise
        if line:
            done.append(line)
    return done


async def check_cli_networks() -> list[str]:
    """Change nothing: raise MigrationError unless every CLI network that exists has the gateway options, is
    internal and has no gateway address, and its compose container, if it exists, is on it. A network that does not
    exist passes only while its compose container does not exist either. Returns a line for each."""
    lines, bad = [], []
    for net in CLI_NETWORKS:
        info = await inspect_network(net)
        problems = cli_network_problems(net, info) if info is not None else []
        if info is not None and await _off_network(net) is not None:
            problems.append(f"{CLI_NETWORKS[net][2]} is not on it")
        orphan = await _missing_with_container(net) if info is None else None
        if orphan:
            problems.append(f"it does not exist, but {orphan}")
        if problems:
            bad.append(f"{net}: {'; '.join(problems)}")
        else:
            lines.append(f"{net} {'does not exist' if info is None else 'is internal with no host address'}")
    if bad:
        raise MigrationError(f"{' / '.join(bad)}. Stop the daemon and run `{sandbox.CLI_MIGRATE_COMMAND}`")
    return lines


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--check", action="store_true",
                    help="change nothing; exit 1 unless the sandbox network (not with --cli-networks) and the CLI "
                    "networks are verified ones")
    ap.add_argument("--cli-networks", action="store_true",
                    help="give the CLI backends' internal networks and the sandbox proxy's network the gateway options")
    ap.add_argument("--adopt", metavar="NETWORK_ID",
                    help="replace the sandbox network even without the harness label: its full ID, after checking it")
    ap.add_argument("--config-dir", help="the install's config directory (default: as the daemon resolves it)")
    ap.add_argument("--data-dir", help="the install's data directory (default: from the config)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness sandbox migrate-network",
                                 description="Replace the sandbox network with one carrying the gateway options")
    add_arguments(ap)
    return run(ap.parse_args(argv))


def run(args) -> int:
    from . import config as config_mod
    cfg = config_mod.load(args.config_dir, args.data_dir)
    if getattr(args, "check", False):
        return _run_check(cfg, cli_only=getattr(args, "cli_networks", False))
    if getattr(args, "cli_networks", False):
        return _run_cli_migration()
    try:
        owns = sandbox.install_owner(sandbox.install_identity(cfg.data_dir), workspace_reader(Path(cfg.db_path)))
        lines = asyncio.run(migrate(cfg.sandbox, getattr(args, "adopt", None), owns=owns))
    except (MigrationError, SandboxUnavailable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


def _run_cli_migration() -> int:
    """`--cli-networks`: 0 once every CLI network has the options, UNCHANGED_EXIT for a failure that left every one
    as it was before the command, 1 for any other failure."""
    try:
        plan, lines = asyncio.run(_plan_cli_networks())
    except SandboxUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        return UNCHANGED_EXIT
    except MigrationError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1 if e.changed else UNCHANGED_EXIT
    try:
        lines += asyncio.run(_apply_cli_networks(plan))
    except (MigrationError, SandboxUnavailable) as e:
        print(f"error: {e}", file=sys.stderr)
        return UNCHANGED_EXIT if isinstance(e, MigrationError) and not e.changed else 1
    for line in lines:
        print(line)
    return 0


def _run_check(cfg, cli_only: bool = False) -> int:
    """`--check`: the sandbox network (unless `cli_only`), then the CLI networks; each failure is reported, and any
    fails the command."""
    failed = False
    checks = [lambda: asyncio.run(check_cli_networks())]
    if not cli_only:
        checks.insert(0, lambda: [asyncio.run(check(cfg.sandbox))])
    for checking in checks:
        try:
            lines = checking()
        except (MigrationError, SandboxUnavailable) as e:
            print(f"error: {e}", file=sys.stderr)
            failed = True
            continue
        for line in lines:
            print(line)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
