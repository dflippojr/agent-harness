"""Diagnose an install: python -m harness.doctor [--config-dir DIR] [--instance NAME]

Read-only. Prints OK / WARN / FAIL per check and exits 1 if anything failed. Generic counterpart of the tower's
ops/check-stack.ps1 (a `doctor` command as in Hermes Agent, docs/phase6a-hermes-study.md).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx

GREEN, YELLOW, RED, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[0m"


class Report:
    def __init__(self, *, not_started: bool = False, instance: str = "", existing_server: bool = False):
        self.failed = 0
        self.warned = 0
        self.not_started = not_started
        self.instance = instance  # module checks that read per-instance files (the llama unit, #832)
        self.existing_server = existing_server

    def ok(self, name: str, detail: str = "") -> None:
        print(f"{GREEN}[ OK ]{RESET} {name}  {detail}")

    def warn(self, name: str, detail: str) -> None:
        self.warned += 1
        print(f"{YELLOW}[WARN]{RESET} {name}  {detail}")

    def fail(self, name: str, detail: str) -> None:
        self.failed += 1
        print(f"{RED}[FAIL]{RESET} {name}  {detail}")


def run(args: list[str], timeout: float = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def check_data_dir(r: Report, cfg) -> None:
    try:
        data = cfg.data_dir
        data.mkdir(parents=True, exist_ok=True)
        probe = data / ".doctor-write-test"
        probe.write_text("ok")
        probe.unlink()
        free = shutil.disk_usage(data).free / 2**30
        (r.ok if free >= cfg.cleanup.min_free_gb else r.warn)(
            "Data directory", f"{data} writable, {free:.0f} GB free (sessions need {cfg.cleanup.min_free_gb})")
    except OSError as e:
        r.fail("Data directory", str(e))


SCHEMA_CHECK = "Database schema"


def check_schema_version(r: Report, cfg) -> None:
    """Compare each store's `user_version` and steps with the migrations this code ships: the main store, Stables' and
    every App's. Read-only; never migrates."""
    import sqlite3
    from contextlib import closing

    from . import migrations

    path = Path(cfg.db_path)
    if not path.is_file():
        r.ok(SCHEMA_CHECK, "skipped: no database yet (created on first start)")
        return
    try:
        steps = migrations.discover()
    except Exception as e:  # a broken NNNN_*.py can raise anything at import; report it, don't abort the doctor run
        r.fail(SCHEMA_CHECK, f"could not load migrations: {type(e).__name__}: {e}")
        return
    latest, failed = migrations.latest_version(steps), r.failed

    def version(store: Path, name: str) -> int | None:
        """The store's version; None once its problem is reported."""
        try:
            with closing(sqlite3.connect(f"{store.resolve().as_uri()}?mode=ro", uri=True)) as conn:
                current = migrations.user_version(conn)
                migrations.check_not_too_new(current, steps)
                migrations.check_same_steps(conn, current, steps)
                return current
        except (migrations.SchemaTooNewError, migrations.SchemaMismatchError) as e:
            r.fail(SCHEMA_CHECK, f"{name}{e}")
        except (sqlite3.Error, migrations.MigrationError) as e:
            r.fail(SCHEMA_CHECK, f"{store}: {e}")
        return None
    current = version(path, "")
    apps = [(store.parent.name, version(store, f"store of {store.parent.name}: "))
            for store in sorted((path.parent / "apps").glob(f"*/{path.name}"))]  # Stables' and each App's
    if r.failed > failed or current is None:
        return
    behind = ", ".join(f"{app}: v{v}" for app, v in apps if v is not None and v < latest)
    also = (f"; {len(apps)} App store{'s' if len(apps) > 1 else ''} too" if apps else "") + (
        f", these migrate when they are next opened: {behind}" if behind else "")
    if current < latest:
        r.warn(SCHEMA_CHECK, f"v{current}, will migrate to v{latest} on the next daemon start{also}")
    else:
        r.ok(SCHEMA_CHECK, f"v{current} (current){also}")


def check_github_token(r: Report, cfg) -> None:
    """Never print the token or its path."""
    if not cfg.github.token_file:
        r.ok("GitHub task token", "not configured")
        return
    from .github_tasks import token
    try:
        token(cfg)
    except Exception:
        r.warn("GitHub task token", "configured but unreadable or insecure")
    else:
        r.ok("GitHub task token", "configured and readable")


def check_claude_token(r: Report, cfg) -> None:
    """The owner's `claude setup-token` token (#390): presence and expiry only, never the value or its path."""
    from . import claude_token
    claude = cfg.backends.get("claude")
    path = getattr(claude, "oauth_token_file", "") if claude is not None else ""
    if not path:
        return
    if not claude_token.read_token(path):
        r.warn("Claude token", "configured but missing or empty; run ops/backends/login.ps1 claude -Token")
        return
    end = claude_token.expiry(path)
    note = claude_token.reminder(path)
    if end is None:
        r.warn("Claude token", "present, but its expiry date is unknown (no .expires file)")
    elif note:
        r.warn("Claude token", note)
    else:
        r.ok("Claude token", f"present, expires {end}")


def check_provider_containers(r: Report, cfg) -> None:
    """Provider CLI images and their egress proxies; service profile only."""
    for image in sorted({backend.image for backend in cfg.backends.values() if backend.enabled}):
        code, _ = run(["docker", "image", "inspect", image])
        (r.ok if code == 0 else r.fail)("Provider CLI image", image if code == 0 else f"{image} missing")
    for name, backend in cfg.backends.items():
        if not backend.enabled:
            continue
        container = f"harness-egress-{name}"
        code, status = run(["docker", "inspect", "--format", "{{.State.Status}}", container])
        (r.ok if code == 0 and status == "running" else r.fail)(
            "Provider egress", f"{name}: {status}" if code == 0 else f"{container} missing")


def check_sandbox_proxy(r: Report, cfg) -> None:
    """The session sandbox's egress proxy (#671): `run_shell network: true` fails closed without it."""
    from .sandbox import PROXY_START, proxy_container
    container = proxy_container(cfg.sandbox)
    code, status = run(["docker", "inspect", "--format", "{{.State.Status}}", container])
    if code == 0 and status == "running":
        r.ok("Sandbox egress", f"{container}: running")
    else:
        r.fail("Sandbox egress", f"{container} {status if code == 0 else 'missing'}: network commands fail until "
                                 f"you run: {PROXY_START}")


def check_sandbox_network(r: Report, cfg) -> None:
    """The session sandbox network gives containers no host address: internal, both gateway options, no gateway
    address, the harness ownership label. Only a network Docker positively reports as missing is OK (the first
    session creates it); any other failed inspection fails the check."""
    import json
    from .sandbox import MIGRATE_COMMAND, SANDBOX_ROLE, network_not_found, network_problems
    net = cfg.sandbox.network
    code, out = run(["docker", "network", "inspect", net])
    if code != 0:
        if network_not_found(out, net):
            r.ok("Sandbox network", f"{net} not created yet: the first session creates it with the gateway options")
        else:
            r.fail("Sandbox network", f"could not inspect {net}: {out.strip()[:300] or f'exit {code}'}")
        return
    try:
        info = json.loads(out)[0]
        problems = network_problems(info, SANDBOX_ROLE)
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        r.fail("Sandbox network", f"could not read the inspection of {net}")
        return
    if problems:
        r.fail("Sandbox network", f"{net}: {'; '.join(problems)}. Stop the daemon and run: {MIGRATE_COMMAND}")
    else:
        r.ok("Sandbox network", f"{net}: internal, no host address")


def check_cli_networks(r: Report, cfg) -> None:
    """The CLI backends' internal networks and the sandbox proxy's network (`sandbox.CLI_NETWORKS`) give containers
    no host address: internal, both gateway options, no gateway address. One Docker positively reports as missing is
    OK (compose creates it with the options) while its compose container does not exist either; any other failed
    inspection, or a network without the options, fails
    the check. An enabled backend's `network`, or `sandbox.proxy_network`, that names another network fails it too:
    nothing checks or migrates that one, and the daemon refuses it."""
    import json
    from .sandbox import (CLI_COMPOSE_FILES, CLI_MIGRATE_COMMAND, CLI_NETWORKS, cli_network_problems,
                          container_not_found, network_not_found, proxy_network_problem, unknown_network)
    backends = getattr(cfg, "backends", None) or {}
    for name, backend in sorted(backends.items()):
        unknown = unknown_network(f"backends.{name}.network", backend.network, CLI_NETWORKS) if backend.enabled \
            else None
        if unknown:
            r.fail("CLI network", unknown)
    sandbox_cfg = getattr(cfg, "sandbox", None)
    unknown = proxy_network_problem(sandbox_cfg) if sandbox_cfg is not None else None
    if unknown:
        r.fail("CLI network", unknown)
    for net in CLI_NETWORKS:
        code, out = run(["docker", "network", "inspect", net])
        if code != 0:
            if network_not_found(out, net):
                project, _service, container = CLI_NETWORKS[net]
                code, out = run(["docker", "container", "inspect", container])
                if code == 0:
                    r.fail("CLI network", f"{net} does not exist, but {container} does: run docker compose -f "
                                          f"{CLI_COMPOSE_FILES[project]} up -d to make it again")
                elif container_not_found(out, container):
                    r.ok("CLI network", f"{net} not created here")
                else:
                    r.fail("CLI network", f"could not inspect {container}: {out.strip()[:300] or f'exit {code}'}")
            else:
                r.fail("CLI network", f"could not inspect {net}: {out.strip()[:300] or f'exit {code}'}")
            continue
        try:
            problems = cli_network_problems(net, json.loads(out)[0])
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            r.fail("CLI network", f"could not read the inspection of {net}")
            continue
        if problems:
            r.fail("CLI network", f"{net}: {'; '.join(problems)}. Stop the daemon and run: {CLI_MIGRATE_COMMAND}")
        else:
            r.ok("CLI network", f"{net}: internal, no host address")


def check_docker(r: Report, cfg) -> None:
    code, out = run(["docker", "version", "--format", "{{.Server.Version}}"])
    if code != 0:
        r.fail("Docker", "engine not reachable: install and start Docker Engine or Docker Desktop")
        return
    from .sandbox import engine_problem
    problem = engine_problem(out)
    if problem:
        r.fail("Docker", f"{problem}: the sandbox networks need Docker Engine 28.0 or newer")
    else:
        r.ok("Docker", f"engine {out}")
    code, _ = run(["docker", "image", "inspect", cfg.sandbox.image])
    if code == 0:
        r.ok("Sandbox image", cfg.sandbox.image)
    else:
        r.fail("Sandbox image", f"{cfg.sandbox.image} missing: docker build -t {cfg.sandbox.image} sandbox")
    from .snippets import LANGUAGES
    missing = [lang.tag for lang in LANGUAGES.values() if run(["docker", "image", "inspect", lang.image])[0] != 0]
    if missing:
        r.warn("Chat snippet runner", f"pinned toolchain images missing ({', '.join(missing)}); Run fails for those "
                                      "languages until you run: python -m harness.snippets pull")
    else:
        r.ok("Chat snippet runner", ", ".join(lang.tag for lang in LANGUAGES.values()))
    check_sandbox_network(r, cfg)
    check_cli_networks(r, cfg)
    check_sandbox_proxy(r, cfg)
    if cfg.profile == "service":
        check_provider_containers(r, cfg)


def _get(cfg, url: str, timeout: float):
    """GET from the local daemon as the owner: it answers local callers only with its local owner token."""
    from . import local_owner
    response = httpx.get(url, timeout=timeout, headers={local_owner.HEADER: local_owner.read_token(cfg.data_dir)})
    if response.status_code >= 400:
        raise ValueError(f"HTTP {response.status_code}")
    return response.json()


def check_daemon_profile(r: Report, cfg, base: str) -> None:
    """Health, plus model state or provider logins - whichever the profile runs."""
    health = _get(cfg, f"{base}/health", timeout=5)
    if health.get("profile") != cfg.profile:
        raise ValueError(f"daemon reports profile {health.get('profile')!r}, expected {cfg.profile!r}")
    if cfg.module_effective("local_model"):
        state = _get(cfg, f"{base}/models/status", timeout=10)[0]["state"]
        r.ok("Daemon", f"{base} up; model state {state}")
        return
    r.ok("Daemon", f"{base} up; {cfg.profile} profile")
    if cfg.modules.local_model:
        return  # The core local backend can use a server supervised outside the harness.
    backends = _get(cfg, f"{base}/backends", timeout=100)
    logged_in = [backend["name"] for backend in backends if backend.get("logged_in")]
    (r.ok if logged_in else r.warn)(
        "Provider login", ", ".join(logged_in) if logged_in else
        "none detected; run ops/backends/login.sh (Unix) or ops\\backends\\login.ps1 (Windows)")


def check_daemon(r: Report, cfg) -> None:
    base = f"http://127.0.0.1:{cfg.port}"
    try:
        check_daemon_profile(r, cfg, base)
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        r.fail("Daemon", f"{base} not answering ({type(e).__name__}); see {cfg.data_dir / 'logs'}")


def _autostart_windows(r: Report, args, with_server: bool) -> None:
    for suffix in (("LlamaServer", "Daemon") if with_server else ("Daemon",)):
        task = f"AgentHarness-{args.instance}-{suffix}"
        code, out = run(["schtasks", "/Query", "/TN", task, "/FO", "CSV", "/NH"])
        if code == 0:
            r.ok("Autostart", f"{task}: {out.split(',')[-1].strip(chr(34))}")
        else:
            r.warn("Autostart", f"{task} not registered (run install.ps1 without -NoTasks)")


def _autostart_linux(r: Report, args, with_server: bool) -> None:
    for suffix in (("llama", "daemon") if with_server else ("daemon",)):
        unit = f"agent-harness-{args.instance.lower()}-{suffix}.service"
        code, status = run(["systemctl", "--user", "is-active", unit])
        (r.ok if code == 0 and status == "active" else r.warn)(
            "Autostart", f"{unit}: {status or 'not active'}")


def _autostart_macos(r: Report, args) -> None:
    label = f"com.agent-harness.{args.instance.lower()}.daemon"
    code, _ = run(["launchctl", "print", f"gui/{os.getuid()}/{label}"])
    (r.ok if code == 0 else r.warn)("Autostart", f"{label}: " + ("loaded" if code == 0 else "not loaded"))


def check_autostart(r: Report, cfg, args) -> None:
    """Scheduled task / systemd unit / launchd agent, whichever the platform installs."""
    if not args.instance:
        return
    with_server = not (args.existing_server or not cfg.modules.local_model)
    if sys.platform == "win32":
        _autostart_windows(r, args, with_server)
    elif sys.platform.startswith("linux"):
        _autostart_linux(r, args, with_server)
    elif sys.platform == "darwin":
        _autostart_macos(r, args)


def check_secret_scanner(r: Report, cfg) -> None:
    """Review push/merge fail closed without the pinned gitleaks (issue #263); the daemon fetches it at start."""
    from . import secret_scan
    scanner = secret_scan.Scanner(secret_scan.tools_dir(cfg))
    problem = scanner.problem()
    if not problem:
        r.ok("Secret scanner", f"{secret_scan.SCANNER} at {scanner.binary}")
        return
    last = scanner.bootstrap_error()
    r.warn("Secret scanner", f"{problem}; Review push and merge are blocked until it is fixed "
                             f"(python -m harness.secret_scan install)" + (f". Last fetch: {last}" if last else ""))


def check_optional(r: Report, cfg) -> None:
    if cfg.web.enabled and not getattr(r, "not_started", False):
        try:
            response = httpx.get(f"{cfg.web.searxng_url}/search", params={"q": "test", "format": "json"}, timeout=15)
            n = len(response.raise_for_status().json().get("results", []))  # a refusal is not "0 results" (#733)
            r.ok("Web search", f"SearXNG answered with {n} results")
        except (httpx.HTTPError, ValueError) as e:
            r.fail("Web search", f"SearXNG at {cfg.web.searxng_url} not answering ({type(e).__name__})")
    from .modules import present
    for module in present(cfg):  # add-on modules' own checks (harness/modules.py)
        if module.doctor is not None:
            module.doctor(r, cfg)
    code, out = run(["tailscale", "serve", "status", "--json"])
    if code == 0 and str(cfg.port) in out:
        r.ok("Phone access", "tailscale serve publishes the daemon")
    else:
        r.warn("Phone access", "not published on a tailnet (optional; see docs/INSTALL.md)")


def check_canary(r: Report, cfg) -> None:
    reason = getattr(getattr(cfg, "canary", None), "disabled_reason", "")
    if reason:
        r.fail("Canary", f"disabled: {reason}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Diagnose an agent-harness install")
    ap.add_argument("--config-dir")
    ap.add_argument("--instance", default="", help="scheduled task name prefix used by install.ps1, e.g. Main")
    ap.add_argument("--existing-server", action="store_true", help="the install uses a model server it doesn't run")
    ap.add_argument("--not-started", action="store_true",
                    help="check an install whose startup was disabled; skip live daemon and optional service probes")
    args = ap.parse_args(argv)
    r = Report(not_started=args.not_started, instance=args.instance, existing_server=args.existing_server)

    from . import config as config_mod
    try:
        cfg = config_mod.load(args.config_dir)
        mode = f"model {cfg.default_model}" if cfg.modules.local_model else "hosted providers only"
        where = config_mod.resolve_config_dir(args.config_dir)  # what load read: the argument, the variable or the default
        r.ok("Config", f"{where}; {cfg.profile} profile, {mode}, port {cfg.port}")
    except Exception as e:  # noqa: BLE001 - report any config problem
        r.fail("Config", f"{type(e).__name__}: {e}")
        return 1

    check_data_dir(r, cfg)
    check_schema_version(r, cfg)
    check_github_token(r, cfg)
    check_claude_token(r, cfg)
    check_canary(r, cfg)
    check_docker(r, cfg)
    if args.not_started:
        r.warn("Live services", "not checked: startup was disabled; run doctor again after starting the daemon")
    else:
        check_daemon(r, cfg)
        check_autostart(r, cfg, args)
    check_secret_scanner(r, cfg)
    check_optional(r, cfg)

    print(f"\n{r.failed} failed, {r.warned} warnings")
    return 1 if r.failed else 0


if __name__ == "__main__":
    sys.exit(main())
