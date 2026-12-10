"""The seccomp profile of the CLI backend containers (harness/seccomp/cli.json).

Codex runs its commands in bubblewrap, and Cursor's Linux sandbox creates its own user namespace. Docker's default
profile refuses both without CAP_SYS_ADMIN, which these containers never get. Their `docker run` therefore names
`cli.json`: Docker's default profile (`sandbox.json`, pinned in `pin.json`) plus only the entries below, so every
other syscall the default profile refuses stays refused.

1. `cli.json` is `sandbox.json` with exactly the added entries `ADDED` lists, in Docker's own file layout, and each
   added entry names the upstream profile version it extends.
2. The added `clone` and `unshare` entries allow user, mount, PID, IPC and network namespaces (what bubblewrap asks
   for) and refuse UTS, cgroup and time namespaces. `clone3` stays refused, since seccomp cannot read its flags.
3. The Codex and Cursor containers run under `cli.json`. No backend container runs with seccomp unconfined, and only
   Cursor's runs with AppArmor unconfined (`APPARMOR_UNCONFINED`). Every CLI session class in harness/backends must
   have a container listed here.
"""

from __future__ import annotations

import importlib
import json
import pkgutil
from pathlib import Path

import pytest

from harness import backends as backends_package
from harness import cli_backends
from harness.cli_backends import (HARDENING, ClaudeSession, CodexSession, CursorSession, PrintModeSession,
                                  forwarder_url)
from harness.config import BackendConfig, ModelConfig, SandboxConfig
from harness.mcp_server import McpRelay
from test_cli_print_mode import opencode_backend

SECCOMP_DIR = Path(__file__).resolve().parent.parent / "harness" / "seccomp"
PROFILE = SECCOMP_DIR / "cli.json"

# Namespace flags (linux/sched.h).
CLONE_NEWTIME = 0x00000080
CLONE_NEWNS = 0x00020000
CLONE_NEWCGROUP = 0x02000000
CLONE_NEWUTS = 0x04000000
CLONE_NEWIPC = 0x08000000
CLONE_NEWUSER = 0x10000000
CLONE_NEWPID = 0x20000000
CLONE_NEWNET = 0x40000000
NAMESPACES = {"user": CLONE_NEWUSER, "mount": CLONE_NEWNS, "pid": CLONE_NEWPID, "ipc": CLONE_NEWIPC,
              "net": CLONE_NEWNET, "uts": CLONE_NEWUTS, "cgroup": CLONE_NEWCGROUP, "time": CLONE_NEWTIME}
# What the inner sandboxes start in: bubblewrap's clone(NEWUSER|NEWNS|NEWPID|NEWIPC[|NEWNET]) and unshare(NEWUSER).
ALLOWED = {"user", "mount", "pid", "ipc", "net"}
CLONE_REFUSED = CLONE_NEWUTS | CLONE_NEWCGROUP          # a time namespace cannot be asked for through clone
UNSHARE_REFUSED = CLONE_NEWUTS | CLONE_NEWCGROUP | CLONE_NEWTIME

S390 = ["s390", "s390x"]
WHY = ("Added to Docker's default profile ({upstream}) for the Codex and Cursor CLI containers: their inner sandboxes "
       "start in new user, mount, PID, IPC and network namespaces.")


def added(upstream: str) -> list[dict]:
    """The entries `cli.json` adds to Docker's default profile, in order."""
    why = WHY.format(upstream=upstream)
    return [
        {"names": ["clone"], "action": "SCMP_ACT_ALLOW",
         "args": [{"index": 0, "value": CLONE_REFUSED, "op": "SCMP_CMP_MASKED_EQ"}],
         "excludes": {"arches": S390},
         "comment": why + " A UTS or cgroup namespace is still refused."},
        {"names": ["clone"], "action": "SCMP_ACT_ALLOW",
         "args": [{"index": 1, "value": CLONE_REFUSED, "op": "SCMP_CMP_MASKED_EQ"}],
         "includes": {"arches": S390},
         "comment": why + " s390 parameter ordering for clone is different."},
        {"names": ["unshare"], "action": "SCMP_ACT_ALLOW",
         "args": [{"index": 0, "value": UNSHARE_REFUSED, "op": "SCMP_CMP_MASKED_EQ"}],
         "comment": why + " A UTS, cgroup or time namespace is still refused."},
        {"names": ["mount", "pivot_root", "umount2"], "action": "SCMP_ACT_ALLOW",
         "comment": why + " The sandbox builds its root file system inside its own mount namespace."},
    ]


def pin() -> dict:
    return json.loads((SECCOMP_DIR / "pin.json").read_text(encoding="utf-8"))


def upstream() -> str:
    return pin()["module"]


def base() -> dict:
    return json.loads((SECCOMP_DIR / pin()["profile"]).read_bytes())


def cli_profile() -> dict:
    return json.loads(PROFILE.read_bytes())


def masked_allows(mask: int, flags: int) -> bool:
    """Whether an SCMP_CMP_MASKED_EQ argument check with `mask` and datum 0 passes for `flags`."""
    return flags & mask == 0


# 1. The file: Docker's default profile plus exactly the added entries.

def test_the_cli_profile_is_the_pinned_default_plus_only_the_added_entries():
    expected = base()
    expected["syscalls"] += added(upstream())
    assert PROFILE.read_bytes() == json.dumps(expected, indent="\t").encode("utf-8")


def test_each_added_entry_names_the_upstream_default_it_extends():
    assert upstream() == "github.com/moby/profiles/seccomp v0.2.4"
    entries = cli_profile()["syscalls"][len(base()["syscalls"]):]
    assert entries and all(f"({upstream()})" in rule["comment"] for rule in entries), entries


def test_the_profile_path_is_the_packaged_file():
    assert cli_backends.CLI_SECCOMP_PROFILE == PROFILE
    assert cli_backends.INNER_SANDBOX_SECCOMP == ("--security-opt", f"seccomp={PROFILE}")


# 2. What the added entries let through.

def test_the_added_namespace_entries_check_their_flags():
    """Every added entry for a namespace syscall carries its argument check: no unconditional allow."""
    entries = cli_profile()["syscalls"][len(base()["syscalls"]):]
    for rule in entries:
        if {"clone", "unshare"} & set(rule["names"]):
            assert rule["args"] and all(a["op"] == "SCMP_CMP_MASKED_EQ" for a in rule["args"]), rule
        assert not {"clone3", "setns", "sethostname", "open_tree", "move_mount", "fsopen", "mount_setattr"} & set(
            rule["names"]), rule


@pytest.mark.parametrize("namespace", sorted(NAMESPACES))
def test_unshare_allows_only_the_sandbox_namespaces(namespace):
    rule = next(r for r in cli_profile()["syscalls"] if r["names"] == ["unshare"] and "args" in r)
    (check,) = rule["args"]
    assert check["index"] == 0 and check.get("valueTwo", 0) == 0
    assert masked_allows(check["value"], NAMESPACES[namespace]) is (namespace in ALLOWED)
    assert masked_allows(check["value"], NAMESPACES[namespace] | CLONE_NEWUSER) is (namespace in ALLOWED)


@pytest.mark.parametrize("namespace", sorted(set(NAMESPACES) - {"time"}))
def test_clone_allows_only_the_sandbox_namespaces(namespace):
    rules = [r for r in cli_profile()["syscalls"][len(base()["syscalls"]):] if r["names"] == ["clone"]]
    assert [r["args"][0]["index"] for r in rules] == [0, 1]
    for rule in rules:
        assert masked_allows(rule["args"][0]["value"], NAMESPACES[namespace] | 17) is (namespace in ALLOWED)


def test_bubblewraps_own_calls_pass_and_others_do_not():
    clone = CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWUSER | CLONE_NEWPID | CLONE_NEWNET | 17   # 17: SIGCHLD
    assert masked_allows(CLONE_REFUSED, clone)
    assert masked_allows(CLONE_REFUSED, clone & ~CLONE_NEWNET)
    assert masked_allows(UNSHARE_REFUSED, CLONE_NEWUSER)
    assert not masked_allows(CLONE_REFUSED, clone | CLONE_NEWUTS)
    assert not masked_allows(UNSHARE_REFUSED, CLONE_NEWUSER | CLONE_NEWCGROUP)


def test_clone3_stays_refused():
    """The default profile answers clone3 with ENOSYS (so callers fall back to clone, whose flags it checks), and the
    CLI profile adds no clone3 entry."""
    rules = [r for r in cli_profile()["syscalls"] if "clone3" in r["names"]]
    assert rules == [r for r in base()["syscalls"] if "clone3" in r["names"]]
    plain = [r for r in rules if "CAP_SYS_ADMIN" not in r.get("includes", {}).get("caps", [])]
    assert [(r["action"], r["errnoRet"]) for r in plain] == [("SCMP_ACT_ERRNO", 38)]


# 3. The backend containers.

def _backend(**kw) -> BackendConfig:
    return BackendConfig(enabled=True, proxy="http://proxy:8888", volume="auth", network="cli-net", **kw)


def codex(tmp_path: Path, **kw) -> list[str]:
    return CodexSession(session_id="abc", workspace=tmp_path, backend=_backend(), sandbox=SandboxConfig(),
                        system_prompt="s", **kw).command()


def codex_relay(**kw) -> dict:
    return {"mcp": McpRelay(session_id="abc", backend=_backend(), server=None), "mcp_token": "t", **kw}


def cursor(tmp_path: Path, **kw) -> list[str]:
    return CursorSession(session_id="abc", workspace=tmp_path, backend=_backend(model="m"), sandbox=SandboxConfig(),
                         system_prompt="s", **kw).command("do it")


def claude(tmp_path: Path) -> list[str]:
    return ClaudeSession(session_id="abc", workspace=tmp_path, backend=_backend(), sandbox=SandboxConfig(),
                         system_prompt="s").command()


def opencode(tmp_path: Path) -> list[str]:
    backend = opencode_backend(model="qwen")
    model = ModelConfig(name="qwen", base_url="http://127.0.0.1:8091")
    return PrintModeSession(session_id="abc", workspace=tmp_path, backend=backend, sandbox=SandboxConfig(),
                            system_prompt="s", name="opencode", model_config=model,
                            base_url=forwarder_url(backend, model.base_url),
                            config_dir=tmp_path / "cfg").command("do it")


# Every backend container, by name: (backend, how its `docker run` is built).
CONTAINERS = {
    "codex": ("codex", codex),
    "codex-api-key": ("codex", lambda p: codex(p, api_key="k", backend_session_id="r")),
    "codex-mcp": ("codex", lambda p: codex(p, **codex_relay())),
    "codex-tools-only": ("codex", lambda p: codex(p, **codex_relay(tools_only=True))),
    "codex-split": ("codex", lambda p: codex(p, **codex_relay(split=True))),
    "cursor": ("cursor", cursor),
    "cursor-api-key-resumed": ("cursor", lambda p: cursor(p, api_key="k", backend_session_id="r")),
    "claude": ("claude", claude),
    "opencode": ("opencode", opencode),
}
# The backends whose inner sandbox needs the CLI profile.
INNER_SANDBOX = {"codex", "cursor"}
# The one container that runs with AppArmor unconfined until a Cursor AppArmor profile is loaded on the Docker host.
APPARMOR_UNCONFINED = {"cursor"}


def security_options(command: list[str]) -> list[str]:
    """Every `--security-opt` value in a `docker run`, in either spelling."""
    options = [command[i + 1] for i, a in enumerate(command[:-1]) if a == "--security-opt"]
    return options + [a.split("=", 1)[1] for a in command if a.startswith("--security-opt=")]


def confinement_problem(backend: str, command: list[str]) -> str | None:
    """Why a backend container's `docker run` is not confined as it should be, or None if it is."""
    options = security_options(command)
    seccomp = [o for o in options if o.startswith(("seccomp=", "seccomp:"))]
    apparmor = [o for o in options if o.startswith(("apparmor=", "apparmor:"))]
    if any(o.split("=", 1)[-1].split(":", 1)[-1] == "unconfined" for o in seccomp) or any(
            "seccomp=unconfined" in a or "seccomp:unconfined" in a for a in command):
        return f"seccomp unconfined: {seccomp}"
    if backend in INNER_SANDBOX and seccomp != [f"seccomp={PROFILE}"]:
        return f"not the CLI profile: {seccomp}"
    if backend not in INNER_SANDBOX and seccomp:
        return f"an unexpected seccomp option: {seccomp}"
    if apparmor and (backend not in APPARMOR_UNCONFINED or apparmor != ["apparmor=unconfined"]):
        return f"an unexpected AppArmor option: {apparmor}"
    return None


@pytest.mark.parametrize("name", sorted(CONTAINERS))
def test_every_backend_container_is_confined(tmp_path, name):
    backend, build = CONTAINERS[name]
    command = build(tmp_path)
    assert command[:2] == ["docker", "run"], command
    assert confinement_problem(backend, command) is None, command
    # The shared hardening options are still there, unchanged and in order.
    assert any(tuple(command[at:at + len(HARDENING)]) == HARDENING for at in range(len(command))), command


# The session class that builds each backend's `docker run`.
SESSION_CLASS = {"codex": CodexSession, "cursor": CursorSession, "claude": ClaudeSession, "opencode": PrintModeSession}


def _subclasses(cls: type) -> set[type]:
    return {s for sub in cls.__subclasses__() for s in {sub, *_subclasses(sub)}}


def test_the_listed_containers_cover_every_backend():
    """Every CLI session class in harness/backends is checked above, so a new backend's container fails until it is
    listed in CONTAINERS."""
    for module in pkgutil.iter_modules(backends_package.__path__):
        importlib.import_module(f"{backends_package.__name__}.{module.name}")
    sessions = _subclasses(cli_backends.JsonlProcess) | _subclasses(cli_backends.TurnProcess)
    assert sessions == set(SESSION_CLASS.values()), sessions
    assert {backend for backend, _ in CONTAINERS.values()} == set(SESSION_CLASS)


def test_only_cursor_runs_with_apparmor_unconfined(tmp_path):
    for name, (backend, build) in CONTAINERS.items():
        has = "apparmor=unconfined" in security_options(build(tmp_path))
        assert has is (backend in APPARMOR_UNCONFINED), name


def _swap(command: list[str], old: str, new: str) -> list[str]:
    return [new if a == old else a for a in command]


def _drop(command: list[str], option: str) -> list[str]:
    at = command.index(option)
    return command[:at - 1] + command[at + 1:]


def _insert(command: list[str], *args: str) -> list[str]:
    return [*command[:2], *args, *command[2:]]


@pytest.mark.parametrize(("backend", "change"), [
    ("codex", lambda c: _swap(c, f"seccomp={PROFILE}", "seccomp=unconfined")),
    ("codex", lambda c: _swap(c, f"seccomp={PROFILE}", "seccomp:unconfined")),
    ("codex", lambda c: _insert(c, "--security-opt=seccomp=unconfined")),
    ("codex", lambda c: _insert(c, "--security-opt", "seccomp=unconfined")),
    ("codex", lambda c: _swap(c, f"seccomp={PROFILE}", f"seccomp={SECCOMP_DIR / 'sandbox.json'}")),
    ("codex", lambda c: _drop(c, f"seccomp={PROFILE}")),
    ("codex", lambda c: _insert(c, "--security-opt", "apparmor=unconfined")),
    ("cursor", lambda c: _swap(c, f"seccomp={PROFILE}", "seccomp=unconfined")),
    ("cursor", lambda c: _insert(c, "--security-opt", f"seccomp={PROFILE}")),
    ("cursor", lambda c: _swap(c, "apparmor=unconfined", "apparmor=other")),
    ("claude", lambda c: _insert(c, "--security-opt", "seccomp=unconfined")),
    ("claude", lambda c: _insert(c, "--security-opt", "apparmor=unconfined")),
    ("opencode", lambda c: _insert(c, "--security-opt", f"seccomp={PROFILE}")),
], ids=["codex-unconfined", "codex-colon-form", "codex-joined-second", "codex-second", "codex-default-profile",
        "codex-missing", "codex-apparmor", "cursor-unconfined", "cursor-second", "cursor-other-apparmor",
        "claude-unconfined", "claude-apparmor", "opencode-cli-profile"])
def test_the_confinement_check_fails_for_anything_else(tmp_path, backend, change):
    command = CONTAINERS[backend][1](tmp_path)
    assert confinement_problem(backend, command) is None
    assert confinement_problem(backend, change(command)) is not None
