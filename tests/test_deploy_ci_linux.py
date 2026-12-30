"""The tower deployment script's Linux path (#812): pwsh 7, systemd, and the installer's supervisor.

tests/test_deploy_ci.py covers the Windows path with Windows PowerShell; these run the same script under pwsh on
Linux with fake docker and systemctl commands on PATH, and a fake git or, for what follows a tested commit on main
(#1345), the real one with made-up repositories. The daemon is a systemd user unit, so a fake sudo on PATH only
records calls, and every run asserts there were none.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from tests import main_tip_cases as tips


ROOT = Path(__file__).parents[1]
PWSH = shutil.which("pwsh") if sys.platform.startswith("linux") else None
COMMIT = "1" * 40
PREVIOUS_COMMIT = "2" * 40
STABLES_COMMIT = "3" * 40
UNIT = "agent-harness-main-daemon.service"
OLD_SUPERVISOR = "#!/usr/bin/env bash\n# the supervisor an older install left\n"

pytestmark = pytest.mark.skipif(PWSH is None, reason="needs pwsh on Linux")

FAKE_GIT = r"""#!/usr/bin/env bash
if [[ $2 == "$FAKE_STABLES" && $3 == rev-parse ]]; then echo "$FAKE_STABLES_COMMIT"; exit 0; fi
case $3 in
    rev-parse)
        if [[ $4 == origin/main || $2 == "$FAKE_RELEASE" ]]; then echo "$FAKE_COMMIT"; else cat "$FAKE_CHECKOUT_STATE"; fi ;;
    branch) [[ -n $FAKE_BRANCH ]] && echo "$FAKE_BRANCH" ;;
    status|fetch) ;;
    merge-base) [[ $FAKE_NOT_ANCESTOR == 1 ]] && exit 1 ;;
    merge) [[ $FAKE_FAIL_MERGE == 1 ]] && { echo "fatal: Not possible to fast-forward, aborting." >&2; exit 128; }
        echo "$5" >"$FAKE_CHECKOUT_STATE" ;;
    reset) [[ $FAKE_FAIL_RESET == 1 ]] && { echo "fatal: Could not reset index file to revision." >&2; exit 128; }
        echo "$5" >"$FAKE_CHECKOUT_STATE" ;;
    *) exit 91 ;;
esac
exit 0
"""

# A pulled tag's image id is its name; a stable tag's is whatever was last tagged to it.
# The egress proxies (ops/egress/compose.yaml) live in $FAKE_EGRESS: compose's definition hash of each service
# (desired-<service>), each container's state, image id, config-hash label and the sha256 it reads at its mount
# (<service>.status, .image, .hash, .mounted; no .status file means no container), each proxy image tag's id
# (tag-sandbox, tag-proxy) and the id its build produces (build-sandbox, build-proxy). `compose build` and
# `compose up` append their arguments and the daemon unit's state at that moment to $FAKE_EGRESS/log.
FAKE_DOCKER = r"""#!/usr/bin/env bash
eg=$FAKE_EGRESS
kind() { [[ $1 == sandbox ]] && echo sandbox || echo proxy; }
source_of() { [[ $1 == sandbox ]] && echo "$FAKE_DEPLOY/ops/egress/sandbox-proxy.conf" || echo "$FAKE_DEPLOY/ops/egress/filters/$1.txt"; }
target_of() { [[ $1 == sandbox ]] && echo /etc/egress/sandbox-proxy.conf || echo /etc/tinyproxy/filter; }
case $1 in
    pull) ;;
    image)
        case $5 in
            agent-harness-sandbox:py312) cat "$FAKE_SANDBOX_STATE" ;;
            agent-harness-cli:1) cat "$FAKE_CLI_STATE" ;;
            agent-harness-egress-sandbox:1) cat "$eg/tag-sandbox" ;;
            agent-harness-egress:1) cat "$eg/tag-proxy" ;;
            *) echo "$5" ;;
        esac ;;
    tag)
        [[ $3 == agent-harness-sandbox:py312 ]] && echo "$2" >"$FAKE_SANDBOX_STATE"
        [[ $3 == agent-harness-cli:1 ]] && echo "$2" >"$FAKE_CLI_STATE" ;;
    ps)
        [[ $2 == --all && $4 == name=harness-egress- ]] || exit 102
        for f in "$eg"/*.status; do [[ -e $f ]] && echo "harness-egress-$(basename "$f" .status)"; done ;;
    container)
        [[ $2 == inspect ]] || exit 103
        s=${5#harness-egress-}
        [[ -f $eg/$s.status ]] || { echo "Error: No such container: $5" >&2; exit 1; }
        [[ $(kind "$s") == sandbox ]] && tag=agent-harness-egress-sandbox:1 || tag=agent-harness-egress:1
        printf '{"status":"%s","image":"%s","tag":"%s","hash":"%s","mounts":[{"Type":"bind","Source":"%s","Destination":"%s","Mode":"ro","RW":false}]}\n' \
            "$(cat "$eg/$s.status")" "$(cat "$eg/$s.image")" "$tag" "$(cat "$eg/$s.hash")" "$(source_of "$s")" "$(target_of "$s")" ;;
    exec)
        s=${2#harness-egress-}
        [[ $3 == sha256sum && $4 == "$(target_of "$s")" && $(cat "$eg/$s.status") == running ]] || exit 126
        echo "$(cat "$eg/$s.mounted")  $4" ;;
    compose)
        [[ $2 == -f && $3 == "$FAKE_DEPLOY/ops/egress/compose.yaml" ]] || exit 104
        case $4 in
            config)
                [[ $5 == --hash && $6 == '*' ]] || exit 105
                for s in $FAKE_EGRESS_SERVICES; do echo "$s $(cat "$eg/desired-$s")"; done ;;
            build)
                echo "build $(cat "$FAKE_UNIT_STATE") ${*:5}" >>"$eg/log"
                [[ $FAKE_EGRESS_FAIL == build ]] && { echo "failed to solve: process did not complete" >&2; exit 17; }
                for s in "${@:5}"; do k=$(kind "$s"); cp "$eg/build-$k" "$eg/tag-$k"; done ;;
            up)
                [[ $5 == -d && $6 == --no-build && $7 == --no-deps && $8 == --force-recreate ]] || exit 106
                echo "up $(cat "$FAKE_UNIT_STATE") ${*:9}" >>"$eg/log"
                [[ $FAKE_EGRESS_FAIL == up ]] && { echo "Error response from daemon: Conflict" >&2; exit 18; }
                for s in "${@:9}"; do
                    cp "$eg/tag-$(kind "$s")" "$eg/$s.image"
                    cp "$eg/desired-$s" "$eg/$s.hash"
                    sha256sum "$(source_of "$s")" | cut -d' ' -f1 >"$eg/$s.mounted"
                    if [[ $FAKE_EGRESS_FAIL == exits ]]; then echo exited; else echo running; fi >"$eg/$s.status"
                done ;;
            *) exit 107 ;;
        esac ;;
    *) exit 92 ;;
esac
exit 0
"""

EGRESS_SERVICES = ("claude", "codex", "cursor", "reviewer", "sandbox")
# The tower's service profile has every proxy; the default layout has the sandbox's and one provider's.
INSTALLED_EGRESS = ("claude", "sandbox")


# The user manager, as `systemctl --user` reaches it: only through $XDG_RUNTIME_DIR, the way systemd connects when
# DBUS_SESSION_BUS_ADDRESS is unset. The system manager has no such unit. A start or restart that launches the unit's
# supervisor records the environment it reads from .venv-path (the installer's when there is none) in
# $FAKE_SUPERVISOR_VENV and the Stables it reads from .stables-path (none when there is none) in
# $FAKE_SUPERVISOR_STABLES; a start on an active unit is a no-op, as in systemd, so it keeps the ones it has.
FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
if [[ $1 != --user ]]; then echo "Failed to stop ${@: -1}: Unit ${@: -1} not found." >&2; exit 5; fi
shift
if [[ -z $XDG_RUNTIME_DIR ]]; then
    echo 'Failed to connect to user scope bus via local transport: $DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined' >&2
    exit 1
fi
echo "$XDG_RUNTIME_DIR" >"$FAKE_RUNTIME_DIR_SEEN"
if [[ $1 == show ]]; then
    [[ $2 == --property=LoadState && $3 == "$FAKE_UNIT" ]] || exit 93
    if [[ $FAKE_UNIT_MISSING == 1 ]]; then echo LoadState=not-found; exit 0; fi
    echo LoadState=loaded
    exit 0
fi
[[ $2 == "$FAKE_UNIT" ]] || exit 95
echo "$1" >>"$FAKE_SYSTEMCTL_LOG"
calls=$(grep -c "^$1\$" "$FAKE_SYSTEMCTL_LOG")
launch() {
    echo active >"$FAKE_UNIT_STATE"
    if [[ -f $FAKE_DEPLOY/.venv-path ]]; then cat "$FAKE_DEPLOY/.venv-path"; else echo installer; fi >"$FAKE_SUPERVISOR_VENV"
    if [[ -f $FAKE_DEPLOY/.stables-path ]]; then cat "$FAKE_DEPLOY/.stables-path"; else echo none; fi >"$FAKE_SUPERVISOR_STABLES"
}
state=$(cat "$FAKE_UNIT_STATE")
case $1 in
    stop)
        [[ ,$FAKE_FAIL_STOP_CALLS, == *,$calls,* ]] && { echo "Failed to stop $FAKE_UNIT: Transport endpoint is not connected" >&2; exit 1; }
        echo inactive >"$FAKE_UNIT_STATE" ;;
    start) [[ $state == active ]] || launch ;;
    restart)
        [[ $FAKE_FAIL_RESTART == 1 ]] && { echo "Failed to restart $FAKE_UNIT: Transport endpoint is not connected" >&2; exit 1; }
        launch ;;
    is-active) echo "$state"; [[ $state == active ]] || exit 3 ;;
    *) exit 96 ;;
esac
exit 0
"""

# The release's network migration, as the deploy checkout's `python -m harness.sandbox_migrate` finds it: it records
# its arguments. A sandbox network migration leaves the network as $FAKE_MIGRATE_LEAVES says ("verified", or "missing"
# when its create failed after the removal, or "legacy" when it changed nothing) in $FAKE_NETWORK_STATE and exits with
# $FAKE_MIGRATE_EXIT. With `--cli-networks` it leaves the CLI networks as $FAKE_CLI_MIGRATE_LEAVES says in
# $FAKE_CLI_NETWORK_STATE and exits with $FAKE_CLI_MIGRATE_EXIT. A migration that fails says why on stderr, as the real
# one does ($FAKE_MIGRATE_MESSAGE or $FAKE_CLI_MIGRATE_MESSAGE). `--check` exits 0 only when both are verified, and
# `--cli-networks --check` when the CLI networks are.
FAKE_MIGRATE = """import json, os, sys
with open(os.environ["FAKE_MIGRATE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
state, cli_state = os.environ["FAKE_NETWORK_STATE"], os.environ["FAKE_CLI_NETWORK_STATE"]
def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()
if "--check" in sys.argv:
    network = "verified" if "--cli-networks" in sys.argv else read(state)
    cli = read(cli_state)
    print(f"harness-sandbox: {network}; CLI networks: {cli}")
    sys.exit(0 if network == cli == "verified" else 1)
cli = "--cli-networks" in sys.argv
prefix = "FAKE_CLI_MIGRATE" if cli else "FAKE_MIGRATE"
with open(cli_state if cli else state, "w", encoding="utf-8") as f:
    f.write(os.environ.get(f"{prefix}_LEAVES", "verified"))
code = int(os.environ.get(f"{prefix}_EXIT", "0"))
if code:
    print(f"error: {os.environ.get(f'{prefix}_MESSAGE', 'the fake migration failed')}", file=sys.stderr)
sys.exit(code)
"""

# systemd's D-Bus API as `busctl --user --json=short` answers: the unit's object path, and its ExecStart as the
# structured JSON in $FAKE_EXEC_JSON.
FAKE_BUSCTL = r"""#!/usr/bin/env bash
[[ $1 == --user && $2 == --json=short ]] || exit 98
case $3 in
    call)
        [[ $4 == org.freedesktop.systemd1 && $7 == GetUnit && $8 == s && $9 == "$FAKE_UNIT" ]] || exit 99
        echo '{"type":"o","data":["/org/freedesktop/systemd1/unit/agent_2dharness_2dmain_2ddaemon_2eservice"]}' ;;
    get-property)
        [[ $5 == /org/freedesktop/systemd1/unit/agent_2dharness_2dmain_2ddaemon_2eservice && $7 == ExecStart ]] || exit 100
        cat "$FAKE_EXEC_JSON" ;;
    *) exit 101 ;;
esac
"""


def exec_json(argv: list[str]) -> str:
    """The ExecStart property as busctl --json=short prints it, for one command line."""
    return json.dumps({"type": "a(sasbttttuii)", "data": [[argv[0], argv, False, 0, 0, 0, 0, 0, 0, 0]]})


FAKE_SUDO = r"""#!/usr/bin/env bash
echo "$*" >>"$FAKE_SUDO_LOG"
exit 97
"""


def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _layout(
    tmp_path: Path, *, python: Path | None = None, exec_argv: list[str] | None = None, home: Path | None = None,
    config: Path | None = None,
) -> dict[str, object]:
    """A release checkout, a live checkout, an installer layout, and fake commands on PATH.

    With `home`, the checkout and the installer sit at the script's Linux defaults under that home directory.
    """
    release = tmp_path / "release"
    deploy = tmp_path / "agent-harness" if home is None else home / "Projects" / "agent-harness"
    install = tmp_path / "install" if home is None else home / ".local" / "share" / "agent-harness"
    (release / ".git").mkdir(parents=True)
    (deploy / ".git").mkdir(parents=True)
    (deploy / "harness").mkdir()
    (deploy / "harness" / "__init__.py").write_text("", encoding="utf-8")
    (deploy / "harness" / "sandbox_migrate.py").write_text(FAKE_MIGRATE, encoding="utf-8")
    (release / "requirements.txt").write_text("# intentionally empty\n", encoding="utf-8")
    (release / "install").mkdir()
    shutil.copy2(ROOT / "install/run-daemon.sh", release / "install/run-daemon.sh")
    (release / "tools" / "stables").mkdir(parents=True)
    (release / "tools" / "stables" / "pin.json").write_text(json.dumps(
        {"repository": "dflippojr/stables", "tag": "v9.9.9", "commit": STABLES_COMMIT}), encoding="utf-8")
    stables = release / "stables-release"
    (stables / "public").mkdir(parents=True)
    (stables / "public" / "index.html").write_text("<!doctype html><title>Stables</title>\n", encoding="utf-8")

    supervisor = install / "bin" / "run-daemon.sh"
    supervisor.parent.mkdir(parents=True)
    _executable(supervisor, OLD_SUPERVISOR)
    if python is None:
        python = install / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.touch()

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    _executable(bin_dir / "git", FAKE_GIT)
    _executable(bin_dir / "docker", FAKE_DOCKER)
    _executable(bin_dir / "systemctl", FAKE_SYSTEMCTL)
    _executable(bin_dir / "sudo", FAKE_SUDO)
    _executable(bin_dir / "busctl", FAKE_BUSCTL)

    egress_dir = deploy / "ops" / "egress"
    (egress_dir / "filters").mkdir(parents=True)
    (egress_dir / "sandbox-proxy.conf").write_text("# the reviewed sandbox proxy policy\n", encoding="utf-8")
    for service in EGRESS_SERVICES[:-1]:
        (egress_dir / "filters" / f"{service}.txt").write_text(f"^{service}\\.example$\n", encoding="utf-8")
    egress = tmp_path / "egress-state"
    egress.mkdir()
    for kind in ("sandbox", "proxy"):
        (egress / f"tag-{kind}").write_text(f"sha256:egress-{kind}-v1\n", encoding="utf-8")
        (egress / f"build-{kind}").write_text(f"sha256:egress-{kind}-v1\n", encoding="utf-8")
    for service in EGRESS_SERVICES:
        (egress / f"desired-{service}").write_text(f"hash-{service}-1\n", encoding="utf-8")
    for service in INSTALLED_EGRESS:
        set_egress(egress, service, deploy)
    (egress / "log").write_text("", encoding="utf-8")

    state = {name: tmp_path / f"{name}.txt"
             for name in ("checkout", "unit", "supervisor_venv", "supervisor_stables", "systemctl_log", "sudo_log",
                          "runtime_dir", "sandbox", "cli", "migrate", "network", "cli_network")}
    state["checkout"].write_text(PREVIOUS_COMMIT, encoding="utf-8")
    state["unit"].write_text("active", encoding="utf-8")
    state["supervisor_venv"].write_text("installer", encoding="utf-8")
    state["supervisor_stables"].write_text("none", encoding="utf-8")
    state["systemctl_log"].write_text("", encoding="utf-8")
    state["sudo_log"].write_text("", encoding="utf-8")
    state["sandbox"].write_text("sha256:old-sandbox", encoding="utf-8")
    state["cli"].write_text("sha256:old-cli", encoding="utf-8")
    state["migrate"].write_text("", encoding="utf-8")
    state["network"].write_text("legacy", encoding="utf-8")
    state["cli_network"].write_text("legacy", encoding="utf-8")
    config = install / "config" if config is None else config
    config.mkdir(parents=True, exist_ok=True)
    (config / "harness.yaml").write_text("# the daemon's config\n", encoding="utf-8")
    if exec_argv is None:
        exec_argv = ["/bin/bash", str(supervisor), str(deploy), str(config), str(python), f"{install}/logs"]
    exec_file = tmp_path / "exec-start.json"
    exec_file.write_text(exec_json(exec_argv), encoding="utf-8")
    env = {
        **{key: value for key, value in os.environ.items() if key != "DBUS_SESSION_BUS_ADDRESS"},
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_COMMIT": COMMIT,
        "FAKE_BRANCH": "main",
        "FAKE_RELEASE": str(release),
        "FAKE_STABLES": str(stables),
        "FAKE_STABLES_COMMIT": STABLES_COMMIT,
        "FAKE_CHECKOUT_STATE": str(state["checkout"]),
        "FAKE_UNIT": UNIT,
        "FAKE_UNIT_STATE": str(state["unit"]),
        "FAKE_DEPLOY": str(deploy),
        "FAKE_SUPERVISOR_VENV": str(state["supervisor_venv"]),
        "FAKE_SUPERVISOR_STABLES": str(state["supervisor_stables"]),
        "FAKE_UNHEALTHY_VENV": "",
        "FAKE_SYSTEMCTL_LOG": str(state["systemctl_log"]),
        "FAKE_SUDO_LOG": str(state["sudo_log"]),
        "FAKE_RUNTIME_DIR_SEEN": str(state["runtime_dir"]),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "FAKE_SANDBOX_STATE": str(state["sandbox"]),
        "FAKE_CLI_STATE": str(state["cli"]),
        "FAKE_EXEC_JSON": str(exec_file),
        "FAKE_UNIT_MISSING": "0",
        "FAKE_NOT_ANCESTOR": "0",
        "FAKE_FAIL_MERGE": "0",
        "FAKE_FAIL_RESET": "0",
        "FAKE_FAIL_STOP_CALLS": "",
        "FAKE_FAIL_RESTART": "0",
        "FAKE_MIGRATE_LOG": str(state["migrate"]),
        "FAKE_MIGRATE_EXIT": "0",
        "FAKE_MIGRATE_LEAVES": "verified",
        "FAKE_NETWORK_STATE": str(state["network"]),
        "FAKE_CLI_MIGRATE_EXIT": "0",
        "FAKE_CLI_MIGRATE_LEAVES": "verified",
        "FAKE_CLI_NETWORK_STATE": str(state["cli_network"]),
        "FAKE_EGRESS": str(egress),
        "FAKE_EGRESS_SERVICES": " ".join(EGRESS_SERVICES),
        "FAKE_EGRESS_FAIL": "",
    }
    if home is not None:
        env["HOME"] = str(home)
    return {
        "release": release, "deploy": deploy, "install": install, "supervisor": supervisor,
        "stables": stables, "env": env, "state": state, "config": config, "egress": egress,
    }


def set_egress(egress: Path, service: str, deploy: Path, *, status: str = "running", image: str | None = None,
               mounted: str | None = None, label: str | None = None) -> None:
    """One proxy container; by default it runs exactly what the checkout describes."""
    kind = "sandbox" if service == "sandbox" else "proxy"
    source = deploy / "ops" / "egress" / ("sandbox-proxy.conf" if kind == "sandbox" else f"filters/{service}.txt")
    (egress / f"{service}.status").write_text(status + "\n", encoding="utf-8")
    (egress / f"{service}.image").write_text(
        (image or (egress / f"tag-{kind}").read_text(encoding="utf-8").strip()) + "\n", encoding="utf-8")
    (egress / f"{service}.hash").write_text(
        (label or (egress / f"desired-{service}").read_text(encoding="utf-8").strip()) + "\n", encoding="utf-8")
    (egress / f"{service}.mounted").write_text(
        (mounted or hashlib.sha256(source.read_bytes()).hexdigest()) + "\n", encoding="utf-8")


def _deploy_object(layout: dict[str, object]) -> dict[str, str]:
    return {
        "Commit": str(layout.get("commit", COMMIT)),
        "ReleaseRoot": str(layout["release"]),
        "DeployDir": str(layout["deploy"]),
        "InstallDir": str(layout["install"]),
        "StablesRelease": str(layout["stables"]),
        "Registry": "example.invalid/harness",
    }


def _deploy_arguments(layout: dict[str, object]) -> list[str]:
    return [part for name, value in _deploy_object(layout).items() for part in (f"-{name}", value)]


def dry_run(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    """The dry run as the tower runs it: `pwsh -File deploy-ci.ps1 ... -DryRun`."""
    layout = _layout(tmp_path)
    layout["env"].update(env)
    result = subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(ROOT / "ops/harness/deploy-ci.ps1"),
         *_deploy_arguments(layout), "-DryRun"],
        cwd=ROOT, env=layout["env"], capture_output=True, text=True, timeout=60, check=False,
    )
    assert_no_sudo(layout)
    return result, layout


WRAPPER = r"""param([string]$DeployScript, [string]$StatusPath, [string]$Failure, [string]$DeployArgumentsJson, [switch]$DryRun)
$ErrorActionPreference = 'Stop'
# The health poll and its waits; the unit's state and its supervisor's environment come from the fake systemctl.
function Start-Sleep { }
function Invoke-RestMethod {
    $active = (Get-Content -Raw -LiteralPath $env:FAKE_UNIT_STATE).Trim() -eq 'active'
    $venv = (Get-Content -Raw -LiteralPath $env:FAKE_SUPERVISOR_VENV).Trim()
    [pscustomobject]@{ ok = $active -and $venv -ne $env:FAKE_UNHEALTHY_VENV }
}
$exitCode = 0
$errorMessage = ''
$arguments = @{}
(ConvertFrom-Json $DeployArgumentsJson).psobject.Properties | ForEach-Object { $arguments[$_.Name] = $_.Value }
try {
    & $DeployScript @arguments -DryRunFailure $Failure -DryRun:$DryRun
} catch {
    $exitCode = 1
    $errorMessage = $_.Exception.Message
    Write-Output $errorMessage
}
[ordered]@{
    unit_state = (Get-Content -Raw -LiteralPath $env:FAKE_UNIT_STATE).Trim()
    supervisor_venv = (Get-Content -Raw -LiteralPath $env:FAKE_SUPERVISOR_VENV).Trim()
    supervisor_stables = (Get-Content -Raw -LiteralPath $env:FAKE_SUPERVISOR_STABLES).Trim()
    systemctl = @(Get-Content -LiteralPath $env:FAKE_SYSTEMCTL_LOG | Where-Object { $_ })
    error = $errorMessage
} | ConvertTo-Json | Set-Content -LiteralPath $StatusPath
exit $exitCode
"""


def invoke(
    tmp_path: Path, layout: dict[str, object], failure: str = "None", *, dry: bool = False
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    """Runs the script through WRAPPER, which records the unit's state and the unwrapped error message."""
    wrapper = tmp_path / "invoke-deploy.ps1"
    wrapper.write_text(WRAPPER, encoding="utf-8")
    status_path = tmp_path / "status.json"
    result = subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(wrapper),
         "-DeployScript", str(ROOT / "ops/harness/deploy-ci.ps1"), "-StatusPath", str(status_path),
         "-Failure", failure, "-DeployArgumentsJson", json.dumps(_deploy_object(layout)),
         *(["-DryRun"] if dry else [])],
        cwd=ROOT, env=layout["env"], capture_output=True, text=True, timeout=180, check=False,
    )
    assert_no_sudo(layout)
    return result, json.loads(status_path.read_text(encoding="utf-8-sig"))


def assert_no_sudo(layout: dict[str, object]) -> None:
    assert layout["state"]["sudo_log"].read_text(encoding="utf-8") == "", "the deployment called sudo"


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_linux_dry_run_plans_systemd_steps_against_linux_paths_without_restarting(tmp_path):
    result, layout = dry_run(tmp_path)
    assert result.returncode == 0, output(result)

    plan = result.stdout
    assert f"Deployed {COMMIT}" in plan
    guards = plan.index("[deploy] guards passed")
    unit = plan.index(f"[deploy] {UNIT} runs {layout['supervisor']}")
    verified = plan.index("[deploy] Stables v9.9.9 verified")
    resolve = plan.index("[deploy] dependencies staged")
    staged = plan.index("[deploy] Stables staged")
    stop = plan.index(f"[dry run] systemctl --user stop {UNIT}")
    stopped = plan.index("[deploy] daemon stopped")
    swap = plan.index("[deploy] virtual environment swapped")
    selected = plan.index("[deploy] Stables v9.9.9 selected")
    supervisor = plan.index("[deploy] supervisor updated")
    merge = plan.index("[deploy] checkout fast-forwarded")
    python = f"[dry run] {tmp_path}/.agent-harness.venv.deploy-{COMMIT}/bin/python -m harness.sandbox_migrate"
    cli_migrate = plan.index(f"{python} --cli-networks --config-dir {layout['config']}")
    cli_checked = plan.index("[deploy] CLI networks checked")
    egress = plan.index("[dry run] docker compose -f")
    migrate = plan.index(f"{python} --config-dir {layout['config']}")
    checked = plan.index("[deploy] sandbox network checked")
    start = plan.index(f"[dry run] systemctl --user start {UNIT}")
    started = plan.index("[deploy] daemon started and healthy")
    assert unit < guards < verified < resolve < staged < stop < stopped < swap < selected < supervisor < merge
    assert merge < cli_migrate < cli_checked < egress < migrate < checked < start < started

    # The installer's environment builds the side-by-side one, which holds the release's requirements.
    install = layout["install"]
    staged_venv = tmp_path / f".agent-harness.venv.deploy-{COMMIT}"
    assert f"[dry run] {install}/venv/bin/python -m venv {staged_venv}" in plan
    assert f"[dry run] {staged_venv}/bin/python -m pip install" in plan
    assert f"{layout['release']}/requirements.txt" in plan
    assert f"{layout['deploy']}/.venv-path -> {staged_venv}" in plan
    assert f".agent-harness.stables-{STABLES_COMMIT}/public" in plan[staged:selected]
    assert f"{layout['release']}/install/run-daemon.sh -> {layout['supervisor']}" in plan[selected:supervisor]
    assert f"[dry run] docker tag example.invalid/harness/agent-harness-sandbox:sha-{COMMIT}" in plan

    # No Windows paths, tools or services on the Linux path.
    for windows in ("\\", "Scripts", "python.exe", "powershell.exe", "D:", "ScheduledTask", "-Mode Stop"):
        assert windows not in plan, windows
    assert "sudo" not in plan
    # A dry run changes nothing: it never stops or starts the unit and writes nothing.
    assert layout["state"]["systemctl_log"].read_text(encoding="utf-8") == ""
    assert layout["state"]["unit"].read_text(encoding="utf-8") == "active"
    assert layout["supervisor"].read_text(encoding="utf-8") == OLD_SUPERVISOR
    assert not (layout["deploy"] / ".venv-path").exists()
    assert not staged_venv.exists()


def test_linux_default_paths_follow_the_user_home_not_the_owner(tmp_path):
    """Without -DeployDir and -InstallDir, the Linux defaults are under $HOME, so a service user's deploy finds its own
    checkout and installer (#1070)."""
    layout = _layout(tmp_path, home=tmp_path / "service-home")
    # The defaults are the only paths left out, so the run takes both from $HOME.
    arguments = [part for name, value in _deploy_object(layout).items()
                 if name not in ("DeployDir", "InstallDir") for part in (f"-{name}", value)]
    result = subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(ROOT / "ops/harness/deploy-ci.ps1"),
         *arguments, "-DryRun"],
        cwd=ROOT, env=layout["env"], capture_output=True, text=True, timeout=60, check=False,
    )
    assert_no_sudo(layout)
    assert result.returncode == 0, output(result)

    plan = result.stdout
    install = layout["install"]
    assert f"[dry run] {install}/venv/bin/python -m venv" in plan
    assert f"{layout['deploy']}/.venv-path -> " in plan
    # pytest's temp folder can itself be under the owner's home, and then so are this test's own paths (its release
    # checkout and its service home). Those are masked first: only a default the script invented may hold the literal.
    invented = plan.replace(str(tmp_path), "<test temp>")
    assert "/home/daniel" not in invented

    script = (ROOT / "ops/harness/deploy-ci.ps1").read_text(encoding="utf-8")
    assert "/home/daniel" not in script
    assert r"else { 'D:\Projects\agent-harness' }" in script, "the Windows default changed"


def test_linux_deploy_refuses_a_unit_that_does_not_run_the_installed_supervisor(tmp_path):
    layout = _layout(tmp_path, exec_argv=["/usr/bin/python3", "-m", "harness"])
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert status["error"].startswith(f"{UNIT} does not run {layout['supervisor']} for {layout['deploy']}")
    assert status["systemctl"] == []
    assert "[deploy] guards passed" not in output(result)


def test_linux_deploy_refuses_when_the_user_unit_is_missing(tmp_path):
    layout = _layout(tmp_path)
    layout["env"]["FAKE_UNIT_MISSING"] = "1"
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert status["error"].startswith(f"user unit {UNIT} is not installed for this user (LoadState=not-found)")
    assert status["systemctl"] == []
    assert status["unit_state"] == "active"
    assert "[deploy] guards passed" not in output(result)


def test_linux_deploy_sets_the_runtime_dir_a_runner_service_lacks(tmp_path):
    # A runner installed as a service has no user session: neither XDG_RUNTIME_DIR nor DBUS_SESSION_BUS_ADDRESS.
    layout = _layout(tmp_path)
    del layout["env"]["XDG_RUNTIME_DIR"]
    result, status = invoke(tmp_path, layout, dry=True)
    assert result.returncode == 0, output(result)
    runtime_dir = f"/run/user/{os.getuid()}"
    assert f"[deploy] XDG_RUNTIME_DIR={runtime_dir}" in output(result)
    assert layout["state"]["runtime_dir"].read_text(encoding="utf-8").strip() == runtime_dir
    assert f"[deploy] {UNIT} runs {layout['supervisor']}" in output(result)


def test_linux_deploy_keeps_the_runtime_dir_it_was_given(tmp_path):
    layout = _layout(tmp_path)
    result, _ = invoke(tmp_path, layout, dry=True)
    assert result.returncode == 0, output(result)
    assert "[deploy] XDG_RUNTIME_DIR=" not in output(result)
    assert layout["state"]["runtime_dir"].read_text(encoding="utf-8").strip() == layout["env"]["XDG_RUNTIME_DIR"]


def test_linux_deploy_refuses_a_non_fast_forward_without_touching_the_daemon(tmp_path):
    layout = _layout(tmp_path)
    layout["env"]["FAKE_NOT_ANCESTOR"] = "1"
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert status["error"].startswith(f"live checkout is not an ancestor of {COMMIT}")
    assert status["systemctl"] == []
    assert status["unit_state"] == "active"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT


@pytest.fixture(scope="session")
def deploy_venv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    venv = tmp_path_factory.mktemp("deploy-venv") / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, capture_output=True, text=True, timeout=120)
    return venv


def real_deploy(
    tmp_path: Path, deploy_venv: Path, failure: str, *, fail_stop_calls: str = "", fail_restart: bool = False,
    fail_merge: bool = False, unhealthy: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict[str, object], dict[str, object]]:
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"]["FAKE_FAIL_STOP_CALLS"] = fail_stop_calls
    layout["env"]["FAKE_FAIL_RESTART"] = "1" if fail_restart else "0"
    layout["env"]["FAKE_FAIL_MERGE"] = "1" if fail_merge else "0"
    if unhealthy:
        # The new release's daemon never answers /health.
        layout["env"]["FAKE_UNHEALTHY_VENV"] = str(tmp_path / f".agent-harness.venv.deploy-{COMMIT}")
    old_stables = tmp_path / f".agent-harness.stables-{'5' * 40}" / "public"
    old_stables.mkdir(parents=True)
    (old_stables / "index.html").write_text("old Stables", encoding="utf-8")
    (layout["deploy"] / ".stables-path").write_text(str(old_stables), encoding="utf-8")
    layout["state"]["supervisor_stables"].write_text(str(old_stables), encoding="utf-8")
    layout["old_stables"] = old_stables
    layout["staged_stables"] = tmp_path / f".agent-harness.stables-{STABLES_COMMIT}"
    layout["staged_venv"] = tmp_path / f".agent-harness.venv.deploy-{COMMIT}"

    result, status = invoke(tmp_path, layout, failure)
    return result, status, layout


def test_linux_real_deploy_switches_environment_stables_and_supervisor(tmp_path, deploy_venv):
    result, status, layout = real_deploy(tmp_path, deploy_venv, "None")

    assert result.returncode == 0, output(result)
    assert status["systemctl"] == ["is-active", "stop", "start"]
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == str(layout["staged_venv"])
    assert "daemon up after 2 s" in output(result)
    assert (layout["deploy"] / ".venv-path").read_text(encoding="utf-8") == str(layout["staged_venv"])
    assert (layout["staged_venv"] / "bin" / "python").exists()
    staged = layout["staged_stables"] / "public"
    assert (layout["deploy"] / ".stables-path").read_text(encoding="utf-8") == str(staged)
    assert (staged / "index.html").read_text(encoding="utf-8").startswith("<!doctype html>")
    assert not layout["old_stables"].parent.exists()
    assert layout["supervisor"].read_bytes() == (ROOT / "install/run-daemon.sh").read_bytes()
    assert os.access(layout["supervisor"], os.X_OK)
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == COMMIT
    assert layout["state"]["sandbox"].read_text(encoding="utf-8").strip().endswith(f"agent-harness-sandbox:sha-{COMMIT}")
    # Each network migration ran once, from the new release, with the daemon's config, before the start: the CLI
    # networks' first, then the sandbox network's.
    assert migrations(layout) == [["--cli-networks", "--config-dir", str(layout["config"])],
                                  ["--config-dir", str(layout["config"])]]
    out = output(result)
    assert out.index("[deploy] checkout fast-forwarded") < out.index("[deploy] CLI networks checked") < \
        out.index("[deploy] sandbox network checked") < out.index("[deploy] daemon started and healthy")
    # The installer's environment is never a managed deployment environment, so it stays for rollback.
    assert (layout["install"] / "venv" / "bin" / "python").exists()


@pytest.mark.parametrize("failure", ["AfterStop", "AfterSwap", "AfterMerge", "AfterStart"])
def test_linux_real_rollback_restores_previous_deployment(tmp_path, deploy_venv, failure):
    result, status, layout = real_deploy(tmp_path, deploy_venv, failure)

    assert result.returncode != 0
    assert "simulated" in output(result)
    assert "deployment failed after daemon stop; previous deployment restored" in output(result)
    # The deployment reads the unit's state before it stops it. The rollback always stops the unit first (a no-op when
    # it is already inactive) and confirms it is inactive, then starts the old daemon.
    deployed = ["is-active", "stop", "start"] if failure == "AfterStart" else ["is-active", "stop"]
    assert status["systemctl"] == [*deployed, "stop", "is-active", "start"]
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == "installer"
    # The first deployment had no pointer: the installer's environment stays the daemon's.
    assert not (layout["deploy"] / ".venv-path").exists()
    assert not layout["staged_venv"].exists()
    assert (layout["deploy"] / ".stables-path").read_text(encoding="utf-8") == str(layout["old_stables"])
    assert (layout["old_stables"] / "index.html").is_file()
    assert not layout["staged_stables"].exists()
    assert layout["supervisor"].read_text(encoding="utf-8") == OLD_SUPERVISOR
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert layout["state"]["sandbox"].read_text(encoding="utf-8").strip() == "sha256:old-sandbox"
    assert layout["state"]["cli"].read_text(encoding="utf-8").strip() == "sha256:old-cli"


def test_linux_failed_sandbox_network_migration_rolls_back(tmp_path, deploy_venv):
    """A migration that fails after the network is verified (a later step stopped) fails the deployment before the
    new daemon starts: the network is checked, and the previous release is restored and restarted."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"]["FAKE_MIGRATE_EXIT"] = "1"
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "failed with exit code 1" in status["error"], status["error"]
    assert "[deploy] sandbox network checked" not in output(result)
    assert "[deploy] daemon started and healthy" not in output(result)
    assert status["systemctl"][:2] == ["is-active", "stop"] and status["systemctl"][-1] in ("start", "restart")
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == "installer"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert migrations(layout) == [["--cli-networks", "--config-dir", str(layout["config"])],
                                  ["--config-dir", str(layout["config"])],
                                  ["--check", "--config-dir", str(layout["config"])]]


@pytest.mark.parametrize("leaves", ["missing", "legacy"])
def test_linux_rollback_leaves_the_daemon_stopped_without_a_verified_sandbox_network(tmp_path, deploy_venv, leaves):
    """The migration removed the network and its create failed ("missing"), or it changed nothing ("legacy"). The
    previous release is restored but not started: its daemon would run on a network that is not verified."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"].update(FAKE_MIGRATE_EXIT="1", FAKE_MIGRATE_LEAVES=leaves)
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "rollback also failed" in status["error"], status["error"]
    assert "left stopped" in status["error"] and "harness sandbox migrate-network --config-dir" in status["error"]
    assert "[rollback] previous daemon started and healthy" not in output(result)
    assert status["systemctl"][:2] == ["is-active", "stop"]
    assert not {"start", "restart"} & set(status["systemctl"][1:]), status["systemctl"]
    assert status["unit_state"] == "inactive"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert status["supervisor_venv"] == "installer"
    assert migrations(layout)[-1] == ["--check", "--config-dir", str(layout["config"])]


def test_linux_failed_cli_network_migration_rolls_back_before_the_proxies(tmp_path, deploy_venv):
    """A CLI network migration that fails after its networks are verified fails the deployment before the egress
    proxies are touched and before the new daemon starts: the networks are checked, and the previous release is
    restored and restarted."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"]["FAKE_CLI_MIGRATE_EXIT"] = "1"
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "failed with exit code 1" in status["error"], status["error"]
    assert "deployment failed after daemon stop; previous deployment restored" in status["error"], status["error"]
    assert "[deploy] CLI networks checked" not in output(result)
    assert egress_calls(layout) == []
    assert "[deploy] daemon started and healthy" not in output(result)
    assert status["systemctl"][:2] == ["is-active", "stop"] and status["systemctl"][-1] in ("start", "restart")
    assert status["unit_state"] == "active"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    # Only the CLI networks are checked: the sandbox network's maintenance never began.
    assert migrations(layout) == [["--cli-networks", "--config-dir", str(layout["config"])],
                                  ["--cli-networks", "--check", "--config-dir", str(layout["config"])]]


@pytest.mark.parametrize("leaves", ["missing", "legacy"])
def test_linux_rollback_leaves_the_daemon_stopped_without_verified_cli_networks(tmp_path, deploy_venv, leaves):
    """The CLI network migration failed and left a network without the gateway options: the previous release is
    restored but not started, and the error names the command that gives them."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"].update(FAKE_CLI_MIGRATE_EXIT="1", FAKE_CLI_MIGRATE_LEAVES=leaves)
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "rollback also failed" in status["error"], status["error"]
    assert "left stopped" in status["error"]
    assert "harness sandbox migrate-network --cli-networks --config-dir" in status["error"]
    assert "[rollback] previous daemon started and healthy" not in output(result)
    assert not {"start", "restart"} & set(status["systemctl"][1:]), status["systemctl"]
    assert status["unit_state"] == "inactive"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert migrations(layout)[-1] == ["--cli-networks", "--check", "--config-dir", str(layout["config"])]


def test_linux_rollback_starts_the_previous_daemon_when_the_cli_network_migration_changed_nothing(tmp_path, deploy_venv):
    """The CLI network migration refused before changing anything (exit 3): the CLI networks are the ones the previous
    daemon ran on a minute earlier, still without the gateway options. The previous release is restored and started
    on them without the check that would fail on them, and the deployment fails with the migration's own message.
    The new release never starts, and no later step began."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    refusal = "harness-s1-codex still use harness-cli-codex: stop the daemon. Nothing was changed"
    layout["env"].update(FAKE_CLI_MIGRATE_EXIT="3", FAKE_CLI_MIGRATE_LEAVES="legacy", FAKE_CLI_MIGRATE_MESSAGE=refusal)
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert status["error"].startswith("deployment failed after daemon stop; previous deployment restored: "), \
        status["error"]
    assert "failed with exit code 3" in status["error"] and refusal in status["error"], status["error"]
    assert "rollback also failed" not in status["error"]
    out = output(result)
    assert "[deploy] CLI networks checked" not in out and "[deploy] daemon started and healthy" not in out
    assert "[rollback] the CLI network migration changed nothing" in out
    assert "[rollback] previous daemon started and healthy" in out
    assert status["systemctl"][:2] == ["is-active", "stop"] and status["systemctl"][-1] == "start", status["systemctl"]
    assert status["unit_state"] == "active"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert status["supervisor_venv"] == "installer"
    assert layout["state"]["cli"].read_text(encoding="utf-8").strip() == "sha256:old-cli"
    assert egress_calls(layout) == []
    # The migration ran once; no check ran after it, and the sandbox network's migration never began.
    assert migrations(layout) == [["--cli-networks", "--config-dir", str(layout["config"])]]


@pytest.mark.parametrize("step", ["egress", "sandbox-network"])
def test_linux_a_later_step_failure_after_the_cli_networks_keeps_the_check(tmp_path, deploy_venv, step):
    """The CLI network migration completed, and a later step failed: the rollback checks the networks before it
    starts the previous daemon, as before, and leaves it stopped when they are not verified."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    # The check finds a CLI network that is not verified, whatever the later step was.
    layout["env"]["FAKE_CLI_MIGRATE_LEAVES"] = "legacy"
    if step == "egress":
        set_egress(layout["egress"], "sandbox", layout["deploy"], image="sha256:egress-sandbox-v0")
        layout["env"]["FAKE_EGRESS_FAIL"] = "build"
    else:
        layout["env"]["FAKE_MIGRATE_EXIT"] = "1"
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "rollback also failed" in status["error"] and "left stopped" in status["error"], status["error"]
    assert "[rollback] the CLI network migration changed nothing" not in output(result)
    assert "[rollback] previous daemon started and healthy" not in output(result)
    assert status["unit_state"] == "inactive"
    assert migrations(layout)[-1][-3:-2] == ["--check"]


@pytest.mark.parametrize("unit_before", ["inactive", "failed", "activating", ""],
                         ids=["inactive", "failed", "activating", "no-state"])
@pytest.mark.parametrize("leaves", ["missing", "legacy"])
def test_linux_a_rerun_after_a_failed_cli_network_migration_keeps_a_stopped_unit_stopped(tmp_path, deploy_venv, leaves,
                                                                                       unit_before):
    """An earlier deployment's CLI network migration failed and left the unit stopped (or failed, still starting, or
    showing no state), with a network missing or with some networks replaced and one restored without the options.
    This deployment's migration then changes nothing (exit 3), but the networks are not the ones a running daemon
    used before the stop: only a unit that was active ran on them. The rollback checks them as before, and the unit
    stays stopped."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["state"]["unit"].write_text(unit_before, encoding="utf-8")
    layout["env"].update(FAKE_CLI_MIGRATE_EXIT="3", FAKE_CLI_MIGRATE_LEAVES=leaves,
                         FAKE_CLI_MIGRATE_MESSAGE="incomplete migration: creating harness-cli-opencode failed")
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "previous deployment restored" not in status["error"], status["error"]
    assert "rollback also failed" in status["error"] and "left stopped" in status["error"], status["error"]
    assert "harness sandbox migrate-network --cli-networks --config-dir" in status["error"]
    out = output(result)
    assert f"{UNIT} was {unit_before or 'unknown'} before the deployment stopped it" in out
    assert "[rollback] the CLI network migration changed nothing" not in out
    assert "[rollback] previous daemon started and healthy" not in out
    assert not {"start", "restart"} & set(status["systemctl"]), status["systemctl"]
    assert status["unit_state"] == "inactive"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert migrations(layout) == [["--cli-networks", "--config-dir", str(layout["config"])],
                                  ["--cli-networks", "--check", "--config-dir", str(layout["config"])]]


def test_linux_a_cli_network_migration_that_changed_nothing_starts_nothing_after_a_failed_restore(tmp_path,
                                                                                                    deploy_venv):
    """The CLI network migration changed nothing (exit 3) and the unit was running before the stop, but restoring
    the previous checkout fails. The previous daemon starts on the networks without the gateway options only as the
    previous release, so it is not started: the unit stays stopped and the error says why."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"].update(FAKE_CLI_MIGRATE_EXIT="3", FAKE_CLI_MIGRATE_LEAVES="legacy", FAKE_FAIL_RESET="1",
                         FAKE_CLI_MIGRATE_MESSAGE="harness-s1-codex still use harness-cli-codex. Nothing was changed")
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "rollback also failed" in status["error"], status["error"]
    assert "checkout: git failed with exit code 128" in status["error"]
    assert "left stopped" in status["error"] and f"systemctl --user start {UNIT}" in status["error"]
    assert "[rollback] previous daemon started and healthy" not in output(result)
    assert not {"start", "restart"} & set(status["systemctl"]), status["systemctl"]
    assert status["unit_state"] == "inactive"
    assert egress_calls(layout) == []


def migrations(layout: dict[str, object]) -> list[list[str]]:
    """The argument lists each sandbox network migration ran with."""
    return [json.loads(line) for line in layout["state"]["migrate"].read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("name", ["my config", "it's \"quoted\"", "semi;colon dir", "back\\slash $HOME"],
                         ids=["spaces", "quotes", "semicolon", "backslash-dollar"])
def test_linux_deploy_passes_the_whole_config_directory_from_the_unit(tmp_path, deploy_venv, name):
    """The config directory is one argument of the unit, whatever it holds. A prefix of it that holds another
    install's harness.yaml is never what the migration reads."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    prefix = tmp_path / name.split(" ")[0].split(";")[0]
    prefix.mkdir(exist_ok=True)
    (prefix / "harness.yaml").write_text("# another install\n", encoding="utf-8")
    layout = _layout(tmp_path, python=venv / "bin" / "python", config=tmp_path / name)
    result, status = invoke(tmp_path, layout)
    assert result.returncode == 0, output(result)
    assert migrations(layout) == [["--cli-networks", "--config-dir", str(tmp_path / name)],
                                  ["--config-dir", str(tmp_path / name)]]


@pytest.mark.parametrize("change", ["extra argument", "missing argument", "no harness.yaml", "relative", "two commands"])
def test_linux_deploy_refuses_a_unit_it_cannot_read_exactly(tmp_path, change):
    """An ExecStart that is not the installer's six arguments, or a config directory without its harness.yaml, stops
    the deployment before the daemon is touched."""
    layout = _layout(tmp_path)
    argv = ["/bin/bash", str(layout["supervisor"]), str(layout["deploy"]), str(layout["config"]), "/usr/bin/python3",
            "/logs"]
    if change == "extra argument":
        argv.append("--extra")
    elif change == "missing argument":
        argv = argv[:4]
    elif change == "no harness.yaml":
        (layout["config"] / "harness.yaml").unlink()
    elif change == "relative":
        argv[3] = "config"
    exec_file = Path(layout["env"]["FAKE_EXEC_JSON"])
    if change == "two commands":
        data = json.loads(exec_json(argv))
        data["data"].append(data["data"][0])
        exec_file.write_text(json.dumps(data), encoding="utf-8")
    else:
        exec_file.write_text(exec_json(argv), encoding="utf-8")
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert "refusing deployment" in status["error"], status["error"]
    assert status["systemctl"] == []
    assert migrations(layout) == []
    assert "[deploy] guards passed" not in output(result)


def test_linux_failed_fast_forward_restarts_the_previous_daemon(tmp_path, deploy_venv):
    result, status, layout = real_deploy(tmp_path, deploy_venv, "None", fail_merge=True)

    assert result.returncode != 0
    assert "deployment failed after daemon stop; previous deployment restored: git failed" in output(result)
    # The new release never starts: the rollback starts the previous daemon once, so the unit is not left stopped.
    assert status["systemctl"] == ["is-active", "stop", "stop", "is-active", "start"]
    assert status["unit_state"] == "active"
    assert not (layout["deploy"] / ".venv-path").exists()
    assert layout["supervisor"].read_text(encoding="utf-8") == OLD_SUPERVISOR
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert layout["state"]["sandbox"].read_text(encoding="utf-8").strip() == "sha256:old-sandbox"


def assert_previous_files_restored(layout: dict[str, object]) -> None:
    assert not (layout["deploy"] / ".venv-path").exists()
    assert (layout["deploy"] / ".stables-path").read_text(encoding="utf-8") == str(layout["old_stables"])
    assert layout["supervisor"].read_text(encoding="utf-8") == OLD_SUPERVISOR
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    assert layout["state"]["sandbox"].read_text(encoding="utf-8").strip() == "sha256:old-sandbox"
    assert layout["state"]["cli"].read_text(encoding="utf-8").strip() == "sha256:old-cli"


# The new release's supervisor is up but its daemon never answers /health, and the rollback's stop fails: a start on
# the still-active unit would be a no-op, leaving that supervisor on the new environment the cleanup removes.
def test_linux_rollback_retries_a_failed_stop_before_restoring(tmp_path, deploy_venv):
    result, status, layout = real_deploy(tmp_path, deploy_venv, "None", fail_stop_calls="2", unhealthy=True)

    assert result.returncode != 0
    assert "daemon did not come back within 60 s" in output(result)
    assert "deployment failed after daemon stop; previous deployment restored" in output(result)
    assert "stop attempt 1 failed" in output(result)
    assert status["systemctl"] == ["is-active", "stop", "start", "stop", "is-active", "stop", "is-active", "start"]
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == "installer"
    assert_previous_files_restored(layout)
    assert not layout["staged_venv"].exists()


def test_linux_rollback_restarts_a_unit_it_cannot_stop(tmp_path, deploy_venv):
    result, status, layout = real_deploy(tmp_path, deploy_venv, "None", fail_stop_calls="2,3,4", unhealthy=True)

    assert result.returncode != 0
    assert f"{UNIT} is still active after 3 attempts" in output(result)
    assert "[rollback] restarted the unit on the restored pointers" in output(result)
    assert "deployment failed after daemon stop; previous deployment restored" in output(result)
    assert status["systemctl"] == ["is-active", "stop", "start", *["stop", "is-active"] * 3, "restart"]
    # A fresh supervisor reads the restored pointers, so the new environment and Stables are no longer anyone's.
    assert status["supervisor_venv"] == "installer"
    assert status["supervisor_stables"] == str(layout["old_stables"])
    assert_previous_files_restored(layout)
    assert not layout["staged_venv"].exists()
    assert not layout["staged_stables"].exists()


def test_linux_rollback_keeps_the_new_environment_for_a_supervisor_it_cannot_replace(tmp_path, deploy_venv):
    result, status, layout = real_deploy(
        tmp_path, deploy_venv, "None", fail_stop_calls="2,3,4", fail_restart=True, unhealthy=True)

    assert result.returncode != 0
    text = " ".join(output(result).split())
    assert "rollback also failed: daemon stop: " + f"{UNIT} is still active after 3 attempts" in text
    assert "daemon restart: systemctl failed" in text
    kept = f"{layout['staged_venv']} and {layout['staged_stables']}"
    assert f"staged environment cleanup: kept {kept} because {UNIT} is still active" in text
    assert f"run systemctl --user restart {UNIT}, then remove {kept}" in text
    assert status["systemctl"] == ["is-active", "stop", "start", *["stop", "is-active"] * 3, "restart"]
    # The new release's supervisor still runs, on the environment and Stables the rollback kept for it.
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == str(layout["staged_venv"])
    assert (layout["staged_venv"] / "bin" / "python").exists()
    assert status["supervisor_stables"] == str(layout["staged_stables"] / "public")
    assert (layout["staged_stables"] / "public" / "index.html").is_file()
    assert_previous_files_restored(layout)


def test_linux_rerun_of_the_deployed_commit_is_a_verified_no_op(tmp_path, deploy_venv):
    result, status, layout = real_deploy(tmp_path, deploy_venv, "None")
    assert result.returncode == 0, output(result)

    rerun, status = invoke(tmp_path, layout)
    assert rerun.returncode == 0, output(rerun)
    assert f"{COMMIT} is already deployed and the daemon is healthy; nothing to do" in output(rerun)
    assert "staged" not in output(rerun)
    assert status["systemctl"] == ["is-active", "stop", "start", "is-active"]
    assert status["supervisor_venv"] == str(layout["staged_venv"])
    assert (layout["staged_venv"] / "bin" / "python").exists()
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"]]


# Git is the real one in the tests below; only the Stables checkout's commit is made up. deploy-ci.ps1 names the folder
# with -C; ci_gate.py runs git in it, and that must be the live checkout.
REAL_GIT = r"""#!/usr/bin/env bash
if [[ $1 == -C ]]; then command=$3; else command=$1
    if [[ ! . -ef $FAKE_DEPLOY ]]; then echo "fatal: git $command outside the live checkout, in $PWD" >&2; exit 97; fi
fi
if [[ $2 == "$FAKE_STABLES" && $3 == rev-parse ]]; then echo "$FAKE_STABLES_COMMIT"; exit 0; fi
if [[ $command == "$FAKE_GIT_FAILS" ]]; then echo "fatal: made-up $command failure" >&2; exit 128; fi
exec "$REAL_GIT" "$@"
"""


@pytest.fixture(scope="session")
def tip_origin(tmp_path_factory: pytest.TempPathFactory) -> tips.Origin:
    return tips.write_origin(tmp_path_factory.mktemp("tips"))


def tip_layout(tmp_path: Path, deploy_venv: Path, history: tips.Origin) -> dict[str, object]:
    """The layout with real repositories: the live checkout is at LIVE, and `release_of` sets its origin's main."""
    # A deployment only runs the installer's environment, so a link to the shared one does.
    venv = tmp_path / "install" / "venv"
    venv.parent.mkdir()
    venv.symlink_to(deploy_venv, target_is_directory=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"]["REAL_GIT"] = shutil.which("git")
    _executable(tmp_path / "fake-bin" / "git", REAL_GIT)
    origin = tmp_path / "origin.git"
    tips.git(tmp_path, "clone", "-q", "--bare", "--shared", str(history.path), str(origin))
    deploy, release = layout["deploy"], layout["release"]
    for checkout in (deploy, release):
        tips.git(checkout, "init", "-q", "-b", "main")
        tips.git(checkout, "remote", "add", "origin", str(origin))
    # The layout's own files (the fake migration, the egress policies) and the deployment's pointers.
    (deploy / ".git" / "info").mkdir(exist_ok=True)
    (deploy / ".git" / "info" / "exclude").write_text(
        "__pycache__/\n/harness/*\n/ops/\n/.venv-path\n/.stables-path\n", encoding="utf-8")
    tips.git(deploy, "fetch", "-q", "origin", history.id(tips.LIVE))
    tips.git(deploy, "reset", "-q", "--hard", history.id(tips.LIVE))
    (release / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "ci_gate.py", release / "scripts" / "ci_gate.py")
    return {**layout, "origin": origin}


def release_of(layout: dict[str, object], commit: str, main: str) -> None:
    """The next deployment is of `commit`, and when it leaves the queue main's tip is `main`."""
    tips.git(layout["origin"], "update-ref", "refs/heads/main", main)
    tips.git(layout["release"], "fetch", "-q", "origin", commit)
    tips.git(layout["release"], "update-ref", "--no-deref", "HEAD", commit)
    layout["commit"] = commit


def assert_live(layout: dict[str, object], commit: str) -> None:
    assert tips.git(layout["deploy"], "rev-parse", "HEAD") == commit
    assert tips.git(layout["deploy"], "status", "--porcelain") == ""
    for image in ("sandbox", "cli"):
        assert layout["state"][image].read_text(encoding="utf-8").strip().endswith(f"agent-harness-{image}:sha-{commit}")


@pytest.mark.parametrize("case", tips.CASES, ids=lambda case: case.name)
def test_linux_deploy_judges_what_follows_the_tested_commit_as_guard_does(tmp_path, deploy_venv, tip_origin, case):
    layout = tip_layout(tmp_path, deploy_venv, tip_origin)
    tested = tip_origin.id(tips.TESTED)
    release_of(layout, tested, tip_origin.id(case.tip))
    result, status = invoke(tmp_path, layout)
    assert result.returncode == 0, output(result)
    if case.deploys:
        assert f"Deployed {tested}" in output(result)
        assert_live(layout, tested)  # the tested commit, never the untested docs commit after it
        return
    assert f"skipping obsolete deployment for {tested}" in output(result)
    assert status["systemctl"] == []
    assert tips.git(layout["deploy"], "rev-parse", "HEAD") == tip_origin.id(tips.LIVE)
    assert layout["state"]["sandbox"].read_text(encoding="utf-8") == "sha256:old-sandbox"
    assert layout["state"]["cli"].read_text(encoding="utf-8") == "sha256:old-cli"


@pytest.mark.parametrize(("broken", "message"), [
    ("rule", "could not judge the commits after"), ("python", "deployment Python is missing"),
    ("fetch", "git failed with exit code 128"), ("cat-file", "could not judge the commits after"),
    ("diff-tree", "could not judge the commits after")])
def test_linux_deploy_changes_nothing_when_it_cannot_judge_a_docs_commit(tmp_path, deploy_venv, tip_origin, broken, message):
    layout = tip_layout(tmp_path, deploy_venv, tip_origin)
    release_of(layout, tip_origin.id(tips.TESTED), tip_origin.id(tips.DOCS))
    if broken == "rule":
        (layout["release"] / "scripts" / "ci_gate.py").write_text("raise RuntimeError\n", encoding="utf-8")
    elif broken == "python":
        (layout["deploy"] / ".venv-path").write_text(str(tmp_path / "gone"), encoding="utf-8")
    else:
        layout["env"]["FAKE_GIT_FAILS"] = broken
    result, status = invoke(tmp_path, layout)
    assert result.returncode != 0
    assert message in status["error"]
    assert "skipping obsolete" not in output(result)
    assert status["systemctl"] == []
    assert tips.git(layout["deploy"], "rev-parse", "HEAD") == tip_origin.id(tips.LIVE)
    assert layout["state"]["sandbox"].read_text(encoding="utf-8") == "sha256:old-sandbox"
    assert layout["state"]["cli"].read_text(encoding="utf-8") == "sha256:old-cli"


def test_linux_deploys_around_a_docs_commit_only_move_forward(tmp_path, deploy_venv, tip_origin):
    layout = tip_layout(tmp_path, deploy_venv, tip_origin)
    tested, docs, following = (tip_origin.id(mark) for mark in (tips.TESTED, tips.DOCS, tips.NEXT))

    release_of(layout, tested, docs)
    result, _ = invoke(tmp_path, layout)
    assert result.returncode == 0, output(result)
    assert_live(layout, tested)

    result, _ = invoke(tmp_path, layout)
    assert f"{tested} is already deployed and the daemon is healthy; nothing to do" in output(result)

    release_of(layout, following, following)
    result, _ = invoke(tmp_path, layout)
    assert result.returncode == 0, output(result)
    assert_live(layout, following)  # a fast-forward over the docs commit

    release_of(layout, tested, following)
    result, _ = invoke(tmp_path, layout)
    assert f"skipping obsolete deployment for {tested}" in output(result)
    assert_live(layout, following)


@pytest.mark.parametrize("service", INSTALLED_EGRESS)
@pytest.mark.parametrize(("field", "value", "reason"), [
    ("image", "sha256:previous-image", "it runs image sha256:previous-image"),
    ("mounted", "0" * 64, "it reads an older"),
    ("hash", "previous-definition", "its definition in ops/egress/compose.yaml changed"),
])
def test_linux_rerun_verifies_each_egress_proxy_without_redeploying(
    tmp_path, deploy_venv, service, field, value, reason,
):
    result, _, layout = real_deploy(tmp_path, deploy_venv, "None")
    assert result.returncode == 0, output(result)
    (layout["egress"] / f"{service}.{field}").write_text(value + "\n", encoding="utf-8")

    rerun, status = invoke(tmp_path, layout)
    assert rerun.returncode != 0, output(rerun)
    assert f"egress proxies: harness-egress-{service}" in status["error"]
    assert reason in status["error"]
    assert status["error"].endswith("refusing to redeploy over the active environment")
    assert "nothing to do" not in output(rerun)
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"]]
    assert status["systemctl"] == ["is-active", "stop", "start", "is-active"]
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == str(layout["staged_venv"])
    assert (layout["staged_venv"] / "bin" / "python").exists()
    assert (layout["deploy"] / ".venv-path").read_text(encoding="utf-8") == str(layout["staged_venv"])


@pytest.mark.parametrize("missing", ["image", "definition", "policy"])
def test_linux_rerun_requires_expected_egress_image_and_definition(tmp_path, deploy_venv, missing):
    result, _, layout = real_deploy(tmp_path, deploy_venv, "None")
    assert result.returncode == 0, output(result)
    if missing == "policy":
        (layout["deploy"] / "ops/egress/sandbox-proxy.conf").unlink()
    else:
        target = "tag-sandbox" if missing == "image" else "desired-sandbox"
        (layout["egress"] / target).write_text("\n", encoding="utf-8")

    rerun, status = invoke(tmp_path, layout)
    assert rerun.returncode != 0, output(rerun)
    assert "egress proxies:" in status["error"]
    assert "sandbox" in status["error"]
    assert "nothing to do" not in output(rerun)
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"]]
    assert status["systemctl"] == ["is-active", "stop", "start", "is-active"]
    assert status["unit_state"] == "active"
    assert (layout["staged_venv"] / "bin" / "python").exists()


def test_linux_rerun_of_an_unhealthy_deployed_commit_fails_without_touching_it(tmp_path, deploy_venv):
    result, _, layout = real_deploy(tmp_path, deploy_venv, "None")
    assert result.returncode == 0, output(result)
    layout["state"]["unit"].write_text("failed", encoding="utf-8")

    rerun, status = invoke(tmp_path, layout)
    assert rerun.returncode != 0
    assert status["error"].startswith(f"live checkout is already at {COMMIT}, but its deployment is incomplete")
    assert f"{UNIT} is failed" in status["error"]
    assert status["error"].endswith("refusing to redeploy over the active environment")
    assert status["systemctl"] == ["is-active", "stop", "start", "is-active"]
    assert (layout["deploy"] / ".venv-path").read_text(encoding="utf-8") == str(layout["staged_venv"])
    assert (layout["staged_venv"] / "bin" / "python").exists()


# /health answers without a frontend or with an interpreter gone from under the running daemon, so a rerun checks
# that the pointers' targets exist. It fails instead of redeploying: the commit's environment is the active one.
@pytest.mark.parametrize("missing", ["interpreter", "index"])
def test_linux_rerun_with_a_missing_pointer_target_fails_without_touching_it(tmp_path, deploy_venv, missing):
    result, _, layout = real_deploy(tmp_path, deploy_venv, "None")
    assert result.returncode == 0, output(result)
    target = {
        "interpreter": layout["staged_venv"] / "bin" / "python",
        "index": layout["staged_stables"] / "public" / "index.html",
    }[missing]
    target.unlink()

    rerun, status = invoke(tmp_path, layout)
    assert rerun.returncode != 0
    assert status["error"].startswith(f"live checkout is already at {COMMIT}, but its deployment is incomplete")
    assert f"{target} is missing" in status["error"]
    assert status["error"].endswith("refusing to redeploy over the active environment")
    assert "nothing to do" not in output(rerun)
    assert "staged" not in output(rerun)
    # The failed check never stops the unit or removes, restages or repoints what the running daemon uses.
    assert status["systemctl"] == ["is-active", "stop", "start", "is-active"]
    assert status["unit_state"] == "active"
    assert status["supervisor_venv"] == str(layout["staged_venv"])
    assert (layout["deploy"] / ".venv-path").read_text(encoding="utf-8") == str(layout["staged_venv"])
    assert (layout["deploy"] / ".stables-path").read_text(encoding="utf-8") == str(layout["staged_stables"] / "public")
    assert (layout["staged_venv"] / "pyvenv.cfg").is_file()
    assert layout["staged_stables"].is_dir()
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == COMMIT


# The egress proxies (ops/egress/compose.yaml): the deployment rebuilds their images and recreates each container
# that does not run what the fast-forwarded checkout describes, only while the daemon is stopped.
def egress_calls(layout: dict[str, object]) -> list[list[str]]:
    """Each `compose build` and `compose up`: [verb, the daemon unit's state at the call, *services]."""
    return [line.split() for line in (layout["egress"] / "log").read_text(encoding="utf-8").splitlines()]


def egress_state(layout: dict[str, object], service: str) -> dict[str, str]:
    return {field: (layout["egress"] / f"{service}.{field}").read_text(encoding="utf-8").strip()
            for field in ("status", "image", "hash", "mounted")}


def egress_deploy(tmp_path: Path, deploy_venv: Path, prepare=None, failure: str = "None", **env: str):
    """A real deployment whose egress proxies `prepare(layout)` sets up first."""
    venv = tmp_path / "install" / "venv"
    shutil.copytree(deploy_venv, venv, symlinks=True)
    layout = _layout(tmp_path, python=venv / "bin" / "python")
    layout["env"].update(env)
    if prepare is not None:
        prepare(layout)
    result, status = invoke(tmp_path, layout, failure)
    return result, status, layout


def test_linux_deploy_leaves_unchanged_egress_proxies_alone(tmp_path, deploy_venv):
    before = {}

    def prepare(layout):
        before.update({service: egress_state(layout, service) for service in INSTALLED_EGRESS})

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare)
    assert result.returncode == 0, output(result)
    # The images are rebuilt (a cached build changes nothing), but no container is recreated.
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"]]
    assert {service: egress_state(layout, service) for service in INSTALLED_EGRESS} == before
    out = output(result)
    assert "[deploy] egress proxies unchanged: claude, sandbox" in out
    for absent in ("codex", "cursor", "reviewer"):
        assert f"[deploy] egress proxy {absent} is not installed here; left alone" in out
        assert not (layout["egress"] / f"{absent}.status").exists()
    assert "egress:  unchanged" in out


def test_linux_deploy_recreates_the_sandbox_proxy_when_its_policy_file_changed(tmp_path, deploy_venv):
    """git writes a changed file as a new one, so the running proxy keeps reading the old policy until it is
    recreated; the claude proxy, whose filter did not change, is left alone."""
    claude_before = {}

    def prepare(layout):
        conf = layout["deploy"] / "ops" / "egress" / "sandbox-proxy.conf"
        set_egress(layout["egress"], "sandbox", layout["deploy"], mounted=hashlib.sha256(conf.read_bytes()).hexdigest())
        conf.write_text("# the reviewed sandbox proxy policy, revised\n", encoding="utf-8")
        claude_before.update(egress_state(layout, "claude"))

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare)
    assert result.returncode == 0, output(result)
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"], ["up", "inactive", "sandbox"]]
    conf = layout["deploy"] / "ops" / "egress" / "sandbox-proxy.conf"
    assert egress_state(layout, "sandbox")["mounted"] == hashlib.sha256(conf.read_bytes()).hexdigest()
    assert egress_state(layout, "claude") == claude_before
    out = output(result)
    assert f"[deploy] egress proxy sandbox: it reads an older {conf} at /etc/egress/sandbox-proxy.conf" in out
    assert "[deploy] egress proxies recreated: sandbox" in out
    assert "egress:  recreated sandbox" in out


@pytest.mark.parametrize(("kind", "recreated", "kept"), [("sandbox", "sandbox", "claude"), ("proxy", "claude", "sandbox")])
def test_linux_deploy_recreates_egress_proxies_whose_image_was_rebuilt(tmp_path, deploy_venv, kind, recreated, kept):
    kept_before = {}

    def prepare(layout):
        (layout["egress"] / f"build-{kind}").write_text(f"sha256:egress-{kind}-v2\n", encoding="utf-8")
        kept_before.update(egress_state(layout, kept))

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare)
    assert result.returncode == 0, output(result)
    assert egress_calls(layout)[1:] == [["up", "inactive", recreated]]
    assert egress_state(layout, recreated)["image"] == f"sha256:egress-{kind}-v2"
    assert egress_state(layout, recreated)["status"] == "running"
    assert egress_state(layout, kept) == kept_before
    assert f"[deploy] egress proxy {recreated}: it runs image sha256:egress-{kind}-v1" in output(result)


@pytest.mark.parametrize("drift", ["behind its tag", "definition", "stopped", "missing sandbox"])
def test_linux_deploy_recreates_an_egress_proxy_that_already_differs(tmp_path, deploy_venv, drift):
    """A proxy can differ before this release changes anything: its tag was rebuilt without recreating it, its compose
    definition changed, or it is not running. The session sandbox's proxy runs on every install, so a missing one is
    created."""

    def prepare(layout):
        egress, deploy = layout["egress"], layout["deploy"]
        if drift == "behind its tag":
            set_egress(egress, "sandbox", deploy, image="sha256:egress-sandbox-v0")
        elif drift == "definition":
            set_egress(egress, "sandbox", deploy, label="hash-sandbox-0")
        elif drift == "stopped":
            set_egress(egress, "sandbox", deploy, status="exited")
        else:
            for field in ("status", "image", "hash", "mounted"):
                (egress / f"sandbox.{field}").unlink()

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare)
    assert result.returncode == 0, output(result)
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"], ["up", "inactive", "sandbox"]]
    assert egress_state(layout, "sandbox") == {
        "status": "running", "image": "sha256:egress-sandbox-v1", "hash": "hash-sandbox-1",
        "mounted": hashlib.sha256((layout["deploy"] / "ops/egress/sandbox-proxy.conf").read_bytes()).hexdigest(),
    }
    reason = {"behind its tag": "it runs image sha256:egress-sandbox-v0, not agent-harness-egress-sandbox:1",
              "definition": "its definition in ops/egress/compose.yaml changed",
              "stopped": "it is exited", "missing sandbox": "it has no container"}[drift]
    assert f"[deploy] egress proxy sandbox: {reason}" in output(result)


def test_linux_deploy_recreates_every_installed_egress_proxy_that_changed(tmp_path, deploy_venv):
    """On a service-profile install every proxy is checked; each one that changed is recreated, in one call."""

    def prepare(layout):
        for service in EGRESS_SERVICES:
            set_egress(layout["egress"], service, layout["deploy"])
        (layout["egress"] / "build-proxy").write_text("sha256:egress-proxy-v2\n", encoding="utf-8")

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare)
    assert result.returncode == 0, output(result)
    assert egress_calls(layout) == [["build", "inactive", *EGRESS_SERVICES],
                                    ["up", "inactive", "claude", "codex", "cursor", "reviewer"]]
    for service in ("claude", "codex", "cursor", "reviewer"):
        assert egress_state(layout, service)["image"] == "sha256:egress-proxy-v2"
    assert egress_state(layout, "sandbox")["image"] == "sha256:egress-sandbox-v1"


def test_linux_deploy_recreates_egress_proxies_only_while_the_daemon_is_stopped(tmp_path, deploy_venv):
    def prepare(layout):
        set_egress(layout["egress"], "sandbox", layout["deploy"], image="sha256:egress-sandbox-v0")

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare)
    assert result.returncode == 0, output(result)
    assert status["systemctl"] == ["is-active", "stop", "start"]
    assert [call[1] for call in egress_calls(layout)] == ["inactive", "inactive"]
    out = output(result)
    assert out.index("[deploy] daemon stopped") < out.index("[deploy] checkout fast-forwarded") < \
        out.index("[deploy] CLI networks checked") < out.index("[deploy] egress proxy sandbox:") < \
        out.index("[deploy] egress proxies recreated: sandbox") < out.index("[deploy] sandbox network checked") < \
        out.index("[deploy] daemon started and healthy")


def test_linux_dry_run_plans_the_egress_step_without_touching_docker(tmp_path):
    result, layout = dry_run(tmp_path)
    assert result.returncode == 0, output(result)
    plan = result.stdout
    compose = f"{layout['deploy']}/ops/egress/compose.yaml"
    build = plan.index(f"[dry run] docker compose -f {compose} build")
    up = plan.index(f"[dry run] docker compose -f {compose} up -d --no-build --no-deps --force-recreate")
    assert plan.index("[deploy] checkout fast-forwarded") < build < up < plan.index("[deploy] sandbox network checked")
    assert egress_calls(layout) == []


def test_linux_failed_egress_rebuild_fails_the_deployment_and_keeps_the_proxies(tmp_path, deploy_venv):
    before = {}

    def prepare(layout):
        set_egress(layout["egress"], "sandbox", layout["deploy"], image="sha256:egress-sandbox-v0")
        before.update({service: egress_state(layout, service) for service in INSTALLED_EGRESS})

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare, FAKE_EGRESS_FAIL="build")
    assert result.returncode != 0
    assert status["error"].startswith(
        "deployment failed after daemon stop; previous deployment restored: egress proxies: could not rebuild "
        "claude, sandbox (docker failed with exit code 17); the running proxies were not changed"), status["error"]
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"]]
    assert {service: egress_state(layout, service) for service in INSTALLED_EGRESS} == before
    # The previous release is restored and its daemon started again.
    assert status["systemctl"] == ["is-active", "stop", "stop", "is-active", "start"]
    assert status["unit_state"] == "active"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT
    # The CLI networks were migrated before the proxies and are checked before the previous daemon starts; the
    # sandbox network's migration never ran.
    config = str(layout["config"])
    assert migrations(layout) == [["--cli-networks", "--config-dir", config],
                                  ["--cli-networks", "--check", "--config-dir", config]]


@pytest.mark.parametrize("fail", ["up", "exits"])
def test_linux_failed_egress_recreation_fails_the_deployment_naming_the_proxy(tmp_path, deploy_venv, fail):
    """`compose up` fails, or succeeds while the proxy exits at once: the deployment fails, the previous release is
    restored, and the error names the proxy and the command that starts it."""

    def prepare(layout):
        set_egress(layout["egress"], "sandbox", layout["deploy"], image="sha256:egress-sandbox-v0")

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare, FAKE_EGRESS_FAIL=fail)
    assert result.returncode != 0
    error = status["error"]
    cause = {"up": "egress proxies: could not recreate sandbox (docker failed with exit code 18)",
             "exits": "egress proxies: harness-egress-sandbox does not run this release after it was recreated "
                      "(it is exited)"}[fail]
    assert error.startswith(f"deployment failed after daemon stop ({cause}); rollback also failed: "), error
    compose = f"{layout['deploy']}/ops/egress/compose.yaml"
    assert ("egress proxies: sandbox may be stopped or missing after the failed recreation; start them from the "
            f"checkout with docker compose -f {compose} up -d --build sandbox") in error
    assert egress_calls(layout) == [["build", "inactive", "claude", "sandbox"], ["up", "inactive", "sandbox"]]
    assert "[deploy] daemon started and healthy" not in output(result)
    assert status["systemctl"] == ["is-active", "stop", "stop", "is-active", "start"]
    assert status["unit_state"] == "active"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT


def test_linux_rollback_after_egress_recreation_says_the_proxies_keep_the_release(tmp_path, deploy_venv):
    def prepare(layout):
        set_egress(layout["egress"], "sandbox", layout["deploy"], image="sha256:egress-sandbox-v0")

    result, status, layout = egress_deploy(tmp_path, deploy_venv, prepare, failure="AfterStart")
    assert result.returncode != 0
    assert status["error"] == ("deployment failed after daemon stop; previous deployment restored: simulated dry-run "
                               f"failure after start; egress proxies sandbox keep release {COMMIT} until the next "
                               "deployment")
    assert egress_state(layout, "sandbox")["image"] == "sha256:egress-sandbox-v1"
    assert status["unit_state"] == "active"
    assert layout["state"]["checkout"].read_text(encoding="utf-8").strip() == PREVIOUS_COMMIT


def egress_compose_services(text):
    """Read this compose file's small mapping/inline-list subset without a YAML dependency.

    Only the shared proxy anchor is supported. Unexpected syntax, duplicate keys or indentation must fail rather
    than silently omitting a service or a mount from the deployment contract check.
    """
    document = {}
    stack = [(-2, document)]
    explicit_keys = set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"( *)([\w.-]+|<<):(?: (.+))?", line)
        assert match, f"unsupported compose syntax at line {number}: {line}"
        indent, key, value = len(match[1]), match[2], match[3]
        while stack[-1][0] >= indent:
            stack.pop()
        assert indent == stack[-1][0] + 2, f"unexpected compose indentation at line {number}"
        mapping = stack[-1][1]
        identity = (id(mapping), key)
        assert identity not in explicit_keys, f"duplicate compose key at line {number}: {key}"
        explicit_keys.add(identity)
        if key == "<<":
            assert value == "*proxy" and indent == 4, "unsupported compose merge"
            assert stack[-2][1] is document.get("services"), "merge must belong to a service"
            assert "x-proxy" in document, "proxy anchor must precede services"
            for inherited, setting in document["x-proxy"].items():
                mapping.setdefault(inherited, setting)
        elif value is None or value == "&proxy":
            if key == "x-proxy" or value is not None:
                assert indent == 0 and key == "x-proxy", "unsupported compose anchor"
                assert value == "&proxy", "shared proxy must define its anchor"
            mapping[key] = {}
            stack.append((indent, mapping[key]))
        elif value.startswith('["'):
            mapping[key] = json.loads(value)
            assert isinstance(mapping[key], list) and all(isinstance(item, str) for item in mapping[key])
        elif value.startswith("["):
            assert re.fullmatch(r"\[[\w./-]+(?:, [\w./-]+)*\]", value), f"unsupported compose list: {value}"
            mapping[key] = value[1:-1].split(", ")
        else:
            assert re.fullmatch(r'[\w./:-]+|"(?:true|false)"', value), f"unsupported compose scalar: {value}"
            mapping[key] = value
    assert set(document) == {"name", "x-proxy", "services", "networks"}, "unexpected compose sections"
    return document["services"]


def test_egress_compose_services_follow_the_names_the_deployment_inspects():
    """The deployment inspects harness-egress-<service> and compares every bind-mounted file. A new proxy service
    must keep that container name, an image tag and file mounts, or the deployment would not see it."""
    services = egress_compose_services((ROOT / "ops/egress/compose.yaml").read_text(encoding="utf-8"))
    assert tuple(services) == EGRESS_SERVICES
    for name, service in services.items():
        assert service["container_name"] == f"harness-egress-{name}"
        assert service["image"] in ("agent-harness-egress:1", "agent-harness-egress-sandbox:1")
        assert "build" in service
        for volume in service["volumes"]:
            source, _, mode = volume.split(":")
            assert mode == "ro" and (ROOT / "ops/egress" / source).is_file(), volume


def test_egress_compose_contract_does_not_require_pyyaml(monkeypatch):
    import builtins

    original_import = builtins.__import__

    def without_yaml(name, *args, **kwargs):
        if name == "yaml" or name.startswith("yaml."):
            raise ModuleNotFoundError("the compose contract must not require PyYAML")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_yaml)
    test_egress_compose_services_follow_the_names_the_deployment_inspects()


# install/run-daemon.sh: the systemd unit's supervisor reads the pointers a deployment writes.
FAKE_DAEMON_PYTHON = r"""#!/usr/bin/env bash
{
    echo "python=$0"
    echo "args=$*"
    echo "supervised=${HARNESS_SUPERVISED-}"
    echo "build=${HARNESS_BUILD_COMMIT-<unset>}"
    echo "stables=${HARNESS_STABLES_DIR-<unset>}"
} >"$FAKE_DAEMON_ENV"
kill -TERM "$PPID"
"""


def run_supervisor(tmp_path: Path, *, venv_pointer: str | None, stables_pointer: str | None):
    app = tmp_path / "app dir"
    app.mkdir()
    installer_python = tmp_path / "installer venv" / "bin" / "python"
    deployed_venv = tmp_path / f".agent-harness.venv.deploy-{'AB' * 20}"
    for python in (installer_python, deployed_venv / "bin" / "python"):
        python.parent.mkdir(parents=True)
        _executable(python, FAKE_DAEMON_PYTHON)
    if venv_pointer is not None:
        (app / ".venv-path").write_text(venv_pointer.format(deployed=deployed_venv), encoding="utf-8")
    if stables_pointer is not None:
        (app / ".stables-path").write_text(stables_pointer, encoding="utf-8")
    env_file = tmp_path / "daemon-env.txt"
    env = {key: value for key, value in os.environ.items() if not key.startswith("HARNESS_")}
    env["FAKE_DAEMON_ENV"] = str(env_file)
    result = subprocess.run(
        ["bash", str(ROOT / "install/run-daemon.sh"), str(app), str(tmp_path / "config"), str(installer_python),
         str(tmp_path / "logs")],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    seen = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines()) \
        if env_file.exists() else {}
    return result, seen, installer_python, deployed_venv


@pytest.mark.skipif(shutil.which("bash") is None or sys.platform == "win32", reason="needs bash on Unix")
def test_supervisor_runs_the_deployed_environment_and_stables(tmp_path):
    result, seen, _, deployed = run_supervisor(
        tmp_path, venv_pointer="{deployed}\n", stables_pointer="/srv/stables copy/public\n")
    assert result.returncode == 0, result.stderr
    assert seen["python"] == str(deployed / "bin" / "python")
    assert seen["args"] == "-u -m harness"
    assert seen["supervised"] == "1"
    assert seen["build"] == "ab" * 20
    assert seen["stables"] == "/srv/stables copy/public"


@pytest.mark.skipif(shutil.which("bash") is None or sys.platform == "win32", reason="needs bash on Unix")
def test_supervisor_without_pointers_runs_the_installer_environment(tmp_path):
    result, seen, installer_python, _ = run_supervisor(tmp_path, venv_pointer=None, stables_pointer=None)
    assert result.returncode == 0, result.stderr
    assert seen["python"] == str(installer_python)
    assert seen["build"] == "<unset>"
    assert seen["stables"] == "<unset>"


@pytest.mark.skipif(shutil.which("bash") is None or sys.platform == "win32", reason="needs bash on Unix")
@pytest.mark.parametrize(("venv", "stables", "message"), [
    ("relative/venv", None, "invalid deployment virtual environment pointer"),
    (None, "relative/public", "invalid Stables pointer"),
])
def test_supervisor_refuses_relative_pointers(tmp_path, venv, stables, message):
    result, seen, _, _ = run_supervisor(tmp_path, venv_pointer=venv, stables_pointer=stables)
    assert result.returncode != 0
    assert message in result.stderr
    assert seen == {}


# A docker that answers ops/backends/login.ps1: the image exists, the proxy runs, `version` prints $FAKE_VERSION and
# `network inspect` prints $FAKE_NETWORK (its JSON) or, when that is empty, Docker's "not found". Every call is
# appended to $FAKE_CALLS.
LOGIN_FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >>"$FAKE_CALLS"
case "$1 $2" in
    "image inspect") echo '[{}]' ;;
    "inspect -f") echo true ;;
    "version --format") echo "$FAKE_VERSION" ;;
    "network inspect")
        [[ -n $FAKE_NETWORK ]] || { echo "Error response from daemon: network $3 not found" >&2; exit 1; }
        echo "$FAKE_NETWORK" ;;
esac
exit 0
"""


LOGIN_OPTION_KEYS = ("com.docker.network.bridge.gateway_mode_ipv4", "com.docker.network.bridge.gateway_mode_ipv6")


def _login_network(internal: object = True, options: tuple[str, ...] = ("isolated", "isolated"), gateway: str = "",
                   driver: str = "bridge", keys: tuple[str, ...] = LOGIN_OPTION_KEYS) -> str:
    return json.dumps([{"Name": "harness-cli-claude", "Driver": driver, "Internal": internal,
                        "Options": {k: v for k, v in zip(keys, options, strict=True) if v},
                        "IPAM": {"Config": [{"Subnet": "172.31.0.0/16", **({"Gateway": gateway} if gateway else {})}]}}])


LOGIN_PS1_CASES = {
    "isolated": ("29.7.1", _login_network(), ""),
    "without the options": ("29.7.1", _login_network(options=("", ""), gateway="172.31.0.1"),
                            "network harness-cli-claude is not isolated (lacks com.docker.network.bridge.gateway_mode_ipv4"
                            "=isolated; lacks com.docker.network.bridge.gateway_mode_ipv6=isolated; has a gateway address"
                            " (172.31.0.1))"),
    "not internal": ("29.7.1", _login_network(internal=False), "(not internal)"),
    "missing": ("29.7.1", "", "network harness-cli-claude does not exist"),
    "an engine older than 28": ("27.5.1", _login_network(), "Docker Engine 27.5.1 is too old"),
    # Compared exactly, as the daemon and login.sh compare them: case counts, and Internal must be the boolean true.
    "an option value in capitals": ("29.7.1", _login_network(options=("Isolated", "isolated")),
                                    "(lacks com.docker.network.bridge.gateway_mode_ipv4=isolated)"),
    "an option name in capitals": ("29.7.1", _login_network(keys=(LOGIN_OPTION_KEYS[0], LOGIN_OPTION_KEYS[1].upper())),
                                   "(lacks com.docker.network.bridge.gateway_mode_ipv6=isolated)"),
    "the driver in capitals": ("29.7.1", _login_network(driver="BRIDGE"), "(driver 'BRIDGE', not bridge)"),
    "Internal as the number 1": ("29.7.1", _login_network(internal=1), "(not internal)"),
    "Internal as the string true": ("29.7.1", _login_network(internal="true"), "(not internal)"),
}


# -Token on an isolated network would then wait for a pasted token, so only its refusals run.
@pytest.mark.parametrize("case, mode", [(case, "-Status") for case in LOGIN_PS1_CASES] +
                         [(case, "-Token") for case in LOGIN_PS1_CASES if LOGIN_PS1_CASES[case][2]])
def test_login_ps1_runs_no_container_on_a_network_that_is_not_isolated(tmp_path, case, mode):
    """login.ps1 checks the backend's network as the daemon does, before either `docker run` on it (the login and
    -Token) and before any volume change."""
    version, network, refusal = LOGIN_PS1_CASES[case]
    stubs, calls = tmp_path / "stubs", tmp_path / "calls"
    stubs.mkdir()
    (stubs / "docker").write_text(LOGIN_FAKE_DOCKER)
    (stubs / "docker").chmod(0o755)
    env = {"PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_CALLS": str(calls),
           "FAKE_VERSION": version, "FAKE_NETWORK": network}
    result = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(ROOT / "ops/backends/login.ps1"),
                             "claude", mode, "-TokenFile", str(tmp_path / "token")],
                            env=env, capture_output=True, text=True, timeout=120, check=False)
    ran = [line for line in calls.read_text().splitlines() if line.startswith(("run ", "volume "))]
    # pwsh colours an error and wraps it on `|` lines; read it as one line of plain text.
    output = re.sub(r"\s+(\|\s+)?", " ", re.sub(r"\x1b\[[0-9;]*m", "", result.stdout + result.stderr))
    if not refusal:
        assert result.returncode == 0, output
        assert any("--network harness-cli-claude" in line for line in ran), ran
        return
    assert result.returncode != 0 and ran == [], (output, ran)
    assert "the login can't start: " in output and refusal in output, output
    if "not isolated" in output:
        assert "Stop the daemon and run: harness sandbox migrate-network --cli-networks" in output
