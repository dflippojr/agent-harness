"""Give the sandbox network the gateway options: harness sandbox migrate-network [--check] [--adopt NETWORK_ID] [--config-dir DIR]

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
networks and the proxy networks are never replaced. Per-command proxy networks (`<proxy_network>-<session id>`) made
before the options are removed after their members are taken off; each command makes a new one.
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
from .sandbox import (EGRESS_ROLE, FULL_ID, ICC_OFF, NO_HOST_ADDRESS, OWNER_LABEL, SANDBOX_NETWORK_OPTIONS,
                      SANDBOX_ROLE, SESSION_LABEL, SandboxUnavailable, container_not_found, inspect_network,
                      network_problems)

# Never replaced, whatever their members: Docker's own networks and the ones other parts of the install own.
PROTECTED = frozenset({"bridge", "host", "none", "harness-app-api"})
PROTECTED_PREFIXES = ("harness-cli-",)
def _options(*opts: str) -> dict[str, str]:
    return {key: value for key, _, value in (opt.partition("=") for opt in opts)}


_LEGACY_OPTIONS = _options(ICC_OFF)
_ISOLATED_OPTIONS = _options(ICC_OFF, *NO_HOST_ADDRESS)


class MigrationError(Exception):
    """The migration refused, or stopped part way (the message says which)."""


def _stopped(step: str, detail: str) -> MigrationError:
    return MigrationError(f"incomplete migration: {step} failed: {detail.strip()[:300]}. Fix the cause and run "
                          f"`{sandbox.MIGRATE_COMMAND}` again; it starts over from what Docker shows")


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


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--check", action="store_true",
                    help="change nothing; exit 1 unless the sandbox network is already a verified one")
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
    try:
        if getattr(args, "check", False):
            lines = [asyncio.run(check(cfg.sandbox))]
        else:
            owns = sandbox.install_owner(sandbox.install_identity(cfg.data_dir), workspace_reader(Path(cfg.db_path)))
            lines = asyncio.run(migrate(cfg.sandbox, getattr(args, "adopt", None), owns=owns))
    except (MigrationError, SandboxUnavailable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
