"""The seccomp profiles of the CLI backend containers (harness/seccomp/cli.json and cursor.json).

Codex runs its commands in bubblewrap, and Cursor's Linux sandbox creates its own namespaces. Docker's default profile
refuses both without CAP_SYS_ADMIN, which these containers never get. Their `docker run` therefore names a profile
that is Docker's default profile (`sandbox.json`, pinned in `pin.json`) plus only the entries below, so every other
syscall the default profile refuses stays refused: `cli.json` for Codex, `cursor.json` for Cursor.

1. Each profile is `sandbox.json` with exactly the entries `added` lists for it, in Docker's own file layout, and each
   added entry names the upstream profile version it extends.
2. The added `clone` and `unshare` entries allow user, mount, PID, IPC and network namespaces (what bubblewrap asks
   for) and refuse UTS, cgroup and time namespaces. Cursor's sandbox also unshares a UTS namespace, so its `unshare`
   entry allows one; its `clone` entries are Codex's. `clone3` stays refused, since seccomp cannot read its flags.
3. Codex's container runs under `cli.json` and Cursor's under `cursor.json`. No backend container runs with seccomp
   unconfined, only Cursor's runs with AppArmor unconfined (`APPARMOR_UNCONFINED`), and no container has any other
   security option, an added capability or `--privileged`. Every CLI session class in harness/backends must have a
   container listed here.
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
CURSOR_PROFILE = SECCOMP_DIR / "cursor.json"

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
# What bubblewrap starts in: clone(NEWUSER|NEWNS|NEWPID|NEWIPC[|NEWNET]) and unshare(NEWUSER). Cursor's sandbox
# helper also calls unshare(NEWUSER|NEWNS|NEWUTS|NEWIPC|NEWNET), and its bubblewrap backend clone(NEWNS).
CLONE_ALLOWED = {"user", "mount", "pid", "ipc", "net"}
UNSHARE_ALLOWED = {"cli.json": CLONE_ALLOWED, "cursor.json": CLONE_ALLOWED | {"uts"}}
CLONE_REFUSED = CLONE_NEWUTS | CLONE_NEWCGROUP          # a time namespace cannot be asked for through clone
UNSHARE_REFUSED = {"cli.json": CLONE_NEWUTS | CLONE_NEWCGROUP | CLONE_NEWTIME,
                   "cursor.json": CLONE_NEWCGROUP | CLONE_NEWTIME}

S390 = ["s390", "s390x"]
WHY = {
    "cli.json": ("Added to Docker's default profile ({upstream}) for the Codex CLI container: bubblewrap, its inner "
                 "sandbox, starts in new user, mount, PID, IPC and network namespaces."),
    "cursor.json": ("Added to Docker's default profile ({upstream}) for the Cursor CLI container: its inner sandbox "
                    "starts in new user, mount, UTS, IPC and network namespaces, and its bubblewrap backend in a new "
                    "mount namespace."),
}
UNSHARE_NOTE = {"cli.json": " A UTS, cgroup or time namespace is still refused.",
                "cursor.json": " A cgroup or time namespace is still refused."}
PROFILES = sorted(WHY)


def added(upstream: str, profile: str = "cli.json") -> list[dict]:
    """The entries `profile` adds to Docker's default profile, in order."""
    why = WHY[profile].format(upstream=upstream)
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
         "args": [{"index": 0, "value": UNSHARE_REFUSED[profile], "op": "SCMP_CMP_MASKED_EQ"}],
         "comment": why + UNSHARE_NOTE[profile]},
        {"names": ["mount", "pivot_root", "umount2"], "action": "SCMP_ACT_ALLOW",
         "comment": why + " The sandbox builds its root file system inside its own mount namespace."},
    ]


def pin() -> dict:
    return json.loads((SECCOMP_DIR / "pin.json").read_text(encoding="utf-8"))


def upstream() -> str:
    return pin()["module"]


def base() -> dict:
    return json.loads((SECCOMP_DIR / pin()["profile"]).read_bytes())


def cli_profile(profile: str = "cli.json") -> dict:
    return json.loads((SECCOMP_DIR / profile).read_bytes())


def added_entries(profile: str) -> list[dict]:
    return cli_profile(profile)["syscalls"][len(base()["syscalls"]):]


def added_masks(profile: str, syscall: str) -> list[int]:
    """The namespace flags that each entry `profile` adds for `syscall` refuses, as the shipped file has them."""
    masks = [check["value"] for rule in added_entries(profile) if rule["names"] == [syscall] for check in rule["args"]]
    assert masks, (profile, syscall)
    return masks


def masked_allows(mask: int, flags: int) -> bool:
    """Whether an SCMP_CMP_MASKED_EQ argument check with `mask` and datum 0 passes for `flags`."""
    return flags & mask == 0


# 1. The files: Docker's default profile plus exactly the added entries.

@pytest.mark.parametrize("profile", PROFILES)
def test_the_cli_profile_is_the_pinned_default_plus_only_the_added_entries(profile):
    expected = base()
    expected["syscalls"] += added(upstream(), profile)
    assert (SECCOMP_DIR / profile).read_bytes() == json.dumps(expected, indent="\t").encode("utf-8")


@pytest.mark.parametrize("profile", PROFILES)
def test_each_added_entry_names_the_upstream_default_it_extends(profile):
    assert upstream() == "github.com/moby/profiles/seccomp v0.2.4"
    entries = added_entries(profile)
    assert entries and all(f"({upstream()})" in rule["comment"] for rule in entries), entries


def test_the_cursor_profile_differs_from_the_codex_one_only_in_its_unshare_mask_and_comments():
    def shape(profile: str) -> list[dict]:
        return [{k: v for k, v in rule.items() if k != "comment"} for rule in added_entries(profile)]
    codex_rules, cursor_rules = shape("cli.json"), shape("cursor.json")
    differ = [i for i, (a, b) in enumerate(zip(codex_rules, cursor_rules, strict=True)) if a != b]
    assert [codex_rules[i]["names"] for i in differ] == [["unshare"]]
    assert cursor_rules[differ[0]]["args"][0]["value"] == CLONE_NEWCGROUP | CLONE_NEWTIME


def test_the_profile_paths_are_the_packaged_files():
    assert cli_backends.CLI_SECCOMP_PROFILE == PROFILE
    assert cli_backends.INNER_SANDBOX_SECCOMP == ("--security-opt", f"seccomp={PROFILE}")
    assert cli_backends.CURSOR_SECCOMP_PROFILE == CURSOR_PROFILE
    assert cli_backends.CURSOR_SANDBOX_SECCOMP == ("--security-opt", f"seccomp={CURSOR_PROFILE}")


# 2. What the added entries let through.

@pytest.mark.parametrize("profile", PROFILES)
def test_the_added_namespace_entries_check_their_flags(profile):
    """Every added entry for a namespace syscall carries its argument check: no unconditional allow."""
    for rule in added_entries(profile):
        if {"clone", "unshare"} & set(rule["names"]):
            assert rule["args"] and all(a["op"] == "SCMP_CMP_MASKED_EQ" for a in rule["args"]), rule
        assert not {"clone3", "setns", "sethostname", "open_tree", "move_mount", "fsopen", "mount_setattr"} & set(
            rule["names"]), rule


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("namespace", sorted(NAMESPACES))
def test_unshare_allows_only_the_sandbox_namespaces(profile, namespace):
    (rule,) = [r for r in added_entries(profile) if r["names"] == ["unshare"]]
    (check,) = rule["args"]
    assert check["index"] == 0 and check.get("valueTwo", 0) == 0
    allowed = UNSHARE_ALLOWED[profile]
    assert masked_allows(check["value"], NAMESPACES[namespace]) is (namespace in allowed)
    assert masked_allows(check["value"], NAMESPACES[namespace] | CLONE_NEWUSER) is (namespace in allowed)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("namespace", sorted(set(NAMESPACES) - {"time"}))
def test_clone_allows_only_the_sandbox_namespaces(profile, namespace):
    rules = [r for r in added_entries(profile) if r["names"] == ["clone"]]
    assert [r["args"][0]["index"] for r in rules] == [0, 1]
    for rule in rules:
        assert masked_allows(rule["args"][0]["value"], NAMESPACES[namespace] | 17) is (namespace in CLONE_ALLOWED)


def test_bubblewraps_own_calls_pass_and_others_do_not():
    clone = CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWUSER | CLONE_NEWPID | CLONE_NEWNET | 17   # 17: SIGCHLD
    for mask in added_masks("cli.json", "clone") + added_masks("cursor.json", "clone"):
        assert masked_allows(mask, clone)
        assert masked_allows(mask, clone & ~CLONE_NEWNET)
        assert masked_allows(mask, CLONE_NEWNS | 17)   # Cursor's bubblewrap backend
        assert not masked_allows(mask, clone | CLONE_NEWUTS)
    (unshare,) = added_masks("cli.json", "unshare")
    assert masked_allows(unshare, CLONE_NEWUSER)
    assert not masked_allows(unshare, CLONE_NEWUSER | CLONE_NEWCGROUP)


def test_cursors_sandbox_calls_pass_under_its_profile_only():
    helper = CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWUTS | CLONE_NEWIPC | CLONE_NEWNET
    (codex_mask,), (cursor_mask,) = added_masks("cli.json", "unshare"), added_masks("cursor.json", "unshare")
    assert masked_allows(cursor_mask, helper)
    assert masked_allows(cursor_mask, CLONE_NEWUSER)
    assert not masked_allows(codex_mask, helper)
    assert not masked_allows(cursor_mask, helper | CLONE_NEWCGROUP)
    assert not masked_allows(cursor_mask, helper | CLONE_NEWTIME)


@pytest.mark.parametrize("profile", PROFILES)
def test_clone3_stays_refused(profile):
    """The default profile answers clone3 with ENOSYS (so callers fall back to clone, whose flags it checks), and the
    CLI profiles add no clone3 entry."""
    rules = [r for r in cli_profile(profile)["syscalls"] if "clone3" in r["names"]]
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
# The backends whose inner sandbox needs a CLI profile, and which.
INNER_SANDBOX = {"codex": PROFILE, "cursor": CURSOR_PROFILE}
# The one container that runs with AppArmor unconfined until a Cursor AppArmor profile is loaded on the Docker host.
APPARMOR_UNCONFINED = {"cursor"}


def expected_security_options(backend: str) -> list[str]:
    """Every `--security-opt` value a backend's `docker run` has, in order: nothing else is allowed."""
    options = [f"seccomp={INNER_SANDBOX[backend]}"] if backend in INNER_SANDBOX else []
    options += ["apparmor=unconfined"] if backend in APPARMOR_UNCONFINED else []
    return [*options, "no-new-privileges"]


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
    if backend in INNER_SANDBOX and seccomp != [f"seccomp={INNER_SANDBOX[backend]}"]:
        return f"not the CLI profile: {seccomp}"
    if backend not in INNER_SANDBOX and seccomp:
        return f"an unexpected seccomp option: {seccomp}"
    if apparmor and (backend not in APPARMOR_UNCONFINED or apparmor != ["apparmor=unconfined"]):
        return f"an unexpected AppArmor option: {apparmor}"
    # An exact list: each backend has only the security options expected_security_options names, no added capability
    # and no --privileged, so its container runs under exactly the profiles listed above.
    if sorted(options) != sorted(expected_security_options(backend)):
        return f"unexpected security options: {options}"
    if privileged := [a for a in command if a == "--privileged" or a.startswith("--privileged=")]:
        return f"privileged: {privileged}"
    if added_caps := [a for a in command if a == "--cap-add" or a.startswith("--cap-add=")]:
        return f"an added capability: {added_caps}"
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
    ("codex", lambda c: _swap(c, f"seccomp={PROFILE}", f"seccomp={CURSOR_PROFILE}")),
    ("codex", lambda c: _insert(c, "--privileged")),
    ("codex", lambda c: _insert(c, "--privileged=true")),
    ("codex", lambda c: _insert(c, "--cap-add", "SYS_ADMIN")),
    ("codex", lambda c: _insert(c, "--cap-add=SYS_ADMIN")),
    ("codex", lambda c: _insert(c, "--security-opt", "systempaths=unconfined")),
    ("codex", lambda c: _insert(c, "--security-opt", "label=disable")),
    ("codex", lambda c: _drop(c, "no-new-privileges")),
    ("cursor", lambda c: _swap(c, f"seccomp={CURSOR_PROFILE}", "seccomp=unconfined")),
    ("cursor", lambda c: _insert(c, "--security-opt", f"seccomp={CURSOR_PROFILE}")),
    ("cursor", lambda c: _swap(c, f"seccomp={CURSOR_PROFILE}", f"seccomp={PROFILE}")),
    ("cursor", lambda c: _swap(c, "apparmor=unconfined", "apparmor=other")),
    ("cursor", lambda c: _insert(c, "--privileged")),
    ("cursor", lambda c: _insert(c, "--cap-add", "SYS_ADMIN")),
    ("cursor", lambda c: _insert(c, "--cap-add=ALL")),
    ("cursor", lambda c: _insert(c, "--security-opt", "systempaths=unconfined")),
    ("cursor", lambda c: _insert(c, "--security-opt=label=disable")),
    ("claude", lambda c: _insert(c, "--security-opt", "seccomp=unconfined")),
    ("claude", lambda c: _insert(c, "--security-opt", "apparmor=unconfined")),
    ("claude", lambda c: _insert(c, "--privileged")),
    ("claude", lambda c: _insert(c, "--cap-add", "SYS_ADMIN")),
    ("opencode", lambda c: _insert(c, "--security-opt", f"seccomp={PROFILE}")),
    ("opencode", lambda c: _insert(c, "--security-opt", "systempaths=unconfined")),
], ids=["codex-unconfined", "codex-colon-form", "codex-joined-second", "codex-second", "codex-default-profile",
        "codex-missing", "codex-apparmor", "codex-cursor-profile", "codex-privileged", "codex-privileged-true",
        "codex-cap-add", "codex-cap-add-joined", "codex-systempaths", "codex-label", "codex-no-nnp",
        "cursor-unconfined", "cursor-second", "cursor-codex-profile", "cursor-other-apparmor", "cursor-privileged",
        "cursor-cap-add", "cursor-cap-add-joined", "cursor-systempaths", "cursor-label-joined",
        "claude-unconfined", "claude-apparmor", "claude-privileged", "claude-cap-add",
        "opencode-cli-profile", "opencode-systempaths"])
def test_the_confinement_check_fails_for_anything_else(tmp_path, backend, change):
    command = CONTAINERS[backend][1](tmp_path)
    assert confinement_problem(backend, command) is None
    assert confinement_problem(backend, change(command)) is not None
