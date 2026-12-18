"""Per-session Docker sandbox.

Each session gets one long-lived container, labelled with the session, so a daemon restart can find it again. Each
container gets a name of its own, never reused, and every Docker call after its creation names its full ID.
Only the session workspace is mounted. The container sits on an internal network with no route out. An approved
network command (and the project setup command) gets a fresh internal network holding only this container and the
sandbox egress proxy, and runs with the proxy variables set; the proxy forwards to public addresses only (#671).
Both kinds of network give the bridge no address on the Docker host (`NO_HOST_ADDRESS`).
"""

from __future__ import annotations

import asyncio
import calendar
import codecs
import hashlib
import json
import logging
import os
import re
import secrets
import select
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from .config import SandboxConfig
from .disk_watch import DiskLimitExceeded, DiskLimits, DiskWatch
from .fileops import CappedStream
from .network_destinations import (CONNECTIONS, ConnectionLog, before_closing, closing_request,
                                   proxy_connections, unattributed)
from .principal import OWNER_USER_ID

log = logging.getLogger(__name__)


SETUP_TIMEOUT = 600
PUMP_WAKE_WAIT = 10
PROXY_START = "docker compose -f ops/egress/compose.yaml up -d --build sandbox"
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


class SandboxUnavailable(Exception):
    """Docker isn't reachable or the container can't be started."""


class ProxyNotRunning(SandboxUnavailable):
    """The sandbox egress proxy's container is not running, so no network command (or setup command) can run."""


class PlacementError(SandboxUnavailable):
    """Docker does not show the sandbox container on exactly the networks the command may run with, or a detach did not
    take. The command is refused; it is never reported as a failed setup command."""


if os.name == "nt":
    import ctypes
    import msvcrt
    _CancelIoEx = ctypes.WinDLL("kernel32", use_last_error=True).CancelIoEx
    _CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _CancelIoEx.restype = ctypes.c_int
else:
    msvcrt = None
    _CancelIoEx = None


def _spawn(args: list[str], has_input: bool, env: dict | None) -> subprocess.Popen:
    return subprocess.Popen(
        args, stdin=subprocess.PIPE if has_input else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env={**os.environ, **env} if env else None,
    )


def _pump_stream(stream, cap: CappedStream) -> None:
    """Drain `stream` (binary) into `cap`. read1 returns whatever the OS has already delivered instead of waiting to
    fill a buffer, so output the parent wrote before exiting is fed even if a detached child keeps the pipe open and
    the blocked read is later cancelled (#315)."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while True:
            block = stream.read1(65536)
            if not block:
                break
            text = decoder.decode(block)
            if text:
                cap.feed(text)
    except (ValueError, OSError):
        pass
    tail = decoder.decode(b"", final=True)
    if tail:
        cap.feed(tail)


@contextmanager
def _wake_pipe():
    """(read end, write end) of a pipe that wakes the pumps when its write end closes; (None, None) on Windows, which
    can't poll a pipe. Made before the spawn so running out of descriptors can't strand a child."""
    if _CancelIoEx is not None:
        yield None, None
        return
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as read_end, os.fdopen(write_fd, "wb", buffering=0) as write_end:
        yield read_end, write_end


class _WakeableRead:
    """A pump's read of `stream` that ends, as if at end of stream, once the wake pipe's write end closes. Read1 leaves
    nothing buffered when asked for more than the buffer holds, so a poll sees everything still to come."""

    def __init__(self, stream, wake_read):
        self._stream = stream
        self._wake_fd = wake_read.fileno()
        self._poll = select.poll()
        self._poll.register(stream.fileno(), select.POLLIN)
        self._poll.register(self._wake_fd, select.POLLIN)

    def read1(self, size: int) -> bytes:
        if any(fd == self._wake_fd for fd, _ in self._poll.poll()):
            return b""
        return self._stream.read1(size)


def _read_handle(stream) -> int | None:
    """The native handle CancelIoEx needs, captured before a pump blocks in read(). None off Windows."""
    if stream is None or msvcrt is None:
        return None
    try:
        return msvcrt.get_osfhandle(stream.fileno())
    except (OSError, ValueError):
        return None


def _wake_pumps(pumps: list[threading.Thread], wake_write, handles: list[int | None]) -> None:
    """Wake pumps blocked in read() because a grandchild still holds the write end, and wait for them to return.

    Never closes a read end: its stream owns the descriptor and would close that number again, by then perhaps another
    thread's file (#877). Closing the wake pipe ends a POSIX pump's poll. On Windows CancelIoEx aborts the pending read,
    repeatedly, because a pump between two reads has nothing pending to cancel yet. The caller still holds the streams,
    so the handles stay valid.
    """
    if wake_write is not None:
        wake_write.close()
    deadline = time.monotonic() + PUMP_WAKE_WAIT
    while any(t.is_alive() for t in pumps) and time.monotonic() < deadline:
        if _CancelIoEx is not None:
            for handle in handles:
                if handle is not None:
                    _CancelIoEx(handle, None)
        for t in pumps:
            t.join(timeout=0.05)


def _run_blocking(args: list[str], input_: str | None, timeout: float, env: dict | None,
                  started: list, cancelled: threading.Event) -> tuple[int, str, str]:
    """Spawn, wait and kill in one worker thread. The process is published in `started` the moment it exists, and
    `cancelled` is checked right after: a cancel that lands while Popen is still running cannot be stopped in that
    thread, so this side kills the child instead (the awaiting side kills whatever is already published).

    Each of stdout and stderr is drained with a 1,000,000-character ceiling so a runaway command cannot exhaust
    daemon memory. Timeout is exit 124, matching the previous communicate() path.
    """
    with _wake_pipe() as (wake_read, wake_write):
        proc = _spawn(args, input_ is not None, env)
        started.append(proc)
        if cancelled.is_set():
            proc.kill()
        out_cap, err_cap = CappedStream(), CappedStream()
        handles = [_read_handle(proc.stdout), _read_handle(proc.stderr)]
        out_read = proc.stdout if wake_read is None else _WakeableRead(proc.stdout, wake_read)
        err_read = proc.stderr if wake_read is None else _WakeableRead(proc.stderr, wake_read)
        pumps = [
            threading.Thread(target=_pump_stream, args=(out_read, out_cap), daemon=True),
            threading.Thread(target=_pump_stream, args=(err_read, err_cap), daemon=True),
        ]
        for t in pumps:
            t.start()
        if input_ is not None and proc.stdin is not None:
            def _write_stdin() -> None:
                try:
                    proc.stdin.write(input_.encode("utf-8", errors="replace"))
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
            threading.Thread(target=_write_stdin, daemon=True).start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        for t in pumps:
            t.join(timeout=1)
        if any(t.is_alive() for t in pumps):
            _wake_pumps(pumps, wake_write, handles)
        if any(t.is_alive() for t in pumps):
            proc.stdout = proc.stderr = None    # a pump still in read() keeps its stream, which closes when it returns
        else:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
    out, err = out_cap.get(), err_cap.get()
    if timed_out:
        return 124, out, err + f"\n[timed out after {timeout:.0f}s]"
    return proc.returncode, out, err


async def run_cmd(args: list[str], timeout: float = 60, input_: str | None = None,
                  env: dict | None = None, drain: float = 0,
                  finished: asyncio.Event | None = None, late: bool = False) -> tuple[int, str, str]:
    """subprocess.run that can be cancelled: cancelling the awaiting task kills the process, including one that is
    still being spawned. With `drain`, the cancelled task also waits (up to that many seconds) until the process is
    gone, so a client still starting up cannot act after the cancel, and `finished` is set once it really is gone
    (with `late`, also later, if it outlives the drain). `env` is merged over the daemon's environment. Deliberately thread-based
    rather than asyncio subprocesses: on Python 3.12 the asyncio subprocess machinery left a cancelled call hanging
    when the loop shut down (#207)."""
    started: list = []
    cancelled = threading.Event()
    work = asyncio.ensure_future(asyncio.to_thread(_run_blocking, args, input_, timeout, env, started, cancelled))
    try:
        return await (asyncio.shield(work) if drain else work)
    except asyncio.CancelledError:
        cancelled.set()
        for proc in started.copy():
            proc.kill()
        if drain:
            await asyncio.wait({work}, timeout=drain)
            if work.done():
                work.exception()    # retrieved, so a failure here is not logged as unhandled
            elif finished is not None and late:
                work.add_done_callback(lambda w: (w.cancelled() or w.exception(), finished.set()))
        raise
    finally:
        if finished is not None and work.done() and not work.cancelled():  # the worker thread has returned
            finished.set()


# The bridge of each sandbox network gets no address on the Docker host (gateway mode `isolated`, Docker Engine 28.0
# or newer, internal networks only): a container on it has its own subnet and nothing else.
NO_HOST_ADDRESS = ("com.docker.network.bridge.gateway_mode_ipv4=isolated",
                   "com.docker.network.bridge.gateway_mode_ipv6=isolated")
NO_HOST_ADDRESS_OPTIONS = [arg for opt in NO_HOST_ADDRESS for arg in ("-o", opt)]
ICC_OFF = "com.docker.network.bridge.enable_icc=false"
MIN_ENGINE = (28, 0, 0)
# Every sandbox network the harness creates carries this label, with its role as the value: the positive ownership
# mark `harness sandbox migrate-network` requires before it recreates a network.
OWNER_LABEL = "agent-harness.network"
SANDBOX_ROLE, EGRESS_ROLE = "sandbox", "egress"
SANDBOX_NETWORK_OPTIONS = ["--internal", "-o", ICC_OFF, *NO_HOST_ADDRESS_OPTIONS,
                           "--label", f"{OWNER_LABEL}={SANDBOX_ROLE}"]
EGRESS_NETWORK_OPTIONS = ["--internal", *NO_HOST_ADDRESS_OPTIONS, "--label", f"{OWNER_LABEL}={EGRESS_ROLE}"]
SESSION_LABEL = "agent-harness.session"
SANDBOX_LABEL = "agent-harness.sandbox"   # on each session container this module creates, with the session ID
INSTALL_LABEL = "agent-harness.install"   # with the install's identity (`install_identity`): whose container it is
CLIENT_DRAIN = 30   # seconds a cancelled exec client gets to end before its container is marked for removal
FULL_ID = re.compile(r"[0-9a-f]{64}")
# The seccomp profile every session container runs under, named in its `docker create`. It is Docker's default
# profile, unchanged; its source and hash are in harness/seccomp/pin.json.
SECCOMP_PROFILE = Path(__file__).resolve().parent / "seccomp" / "sandbox.json"
MIGRATE_COMMAND = "harness sandbox migrate-network"
CLI_MIGRATE_COMMAND = f"{MIGRATE_COMMAND} --cli-networks"
# The internal networks the compose files make with NO_HOST_ADDRESS as driver options: each CLI backend's network and
# the session sandbox proxy's own network. Each maps to its compose project, and the compose service and container
# the file puts on it, its only member besides the backend's own containers. `harness-cli-opencode-host`, the opencode
# forwarder's way to the host's llama-server, is not one of them.
CLI_NETWORKS = {
    "harness-cli-claude": ("harness-egress", "claude", "harness-egress-claude"),
    "harness-cli-codex": ("harness-egress", "codex", "harness-egress-codex"),
    "harness-cli-cursor": ("harness-egress", "cursor", "harness-egress-cursor"),
    "harness-sandbox-egress": ("harness-egress", "sandbox", "harness-egress-sandbox"),
    "harness-cli-opencode": ("harness-cli-llm", "opencode", "harness-cli-opencode-llm"),
}
# The compose file of each compose project above, from the checkout's root: `docker compose -f <file> up -d` makes a
# missing network again and puts its container on it.
CLI_COMPOSE_FILES = {"harness-egress": "ops/egress/compose.yaml", "harness-cli-llm": "ops/cli-llm/compose.yaml"}
ICC_OFF_NETWORKS = frozenset({"harness-sandbox-egress"})   # compose turns inter-container traffic off on these too
SANDBOX_PROXY_NETWORK = "harness-sandbox-egress"           # the only `sandbox.proxy_network` the checks know
_networks_checked: dict[str, str] = {}   # sandbox network name -> the full ID this process verified
_engine_checked = False                  # this process has seen a Docker Engine new enough for the gateway options
# A Docker server version: MAJOR.MINOR.PATCH, decimal without sign or leading zeros, optionally followed by a vendor
# build suffix (`+dfsg1`), which is ignored. A prerelease (`28.0.0-rc.1`) or anything else is not a version this
# accepts, so it fails closed.
ENGINE_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\+[0-9A-Za-z][0-9A-Za-z.~-]*)?")


def install_identity(data_dir: Path) -> str:
    """The install's identity on a shared Docker engine, from its data directory: two installs never share one, even
    with the same session IDs (a restored copy of the session database, say)."""
    return "i" + hashlib.sha256(str(Path(data_dir).resolve()).encode("utf-8")).hexdigest()[:24]


def owned_by(info: dict, session_id: str, install: str, workspace: str | None) -> bool:
    """True if the inspected container is a sandbox container of `session_id` made by the install `install`: it
    carries that install's label or, made before containers carried one, has a bind mount of `workspace` (the
    session's resolved workspace, None if the install does not know the session) at /workspace."""
    labels = (info.get("Config") or {}).get("Labels") or {}
    if session_id not in (labels.get(SANDBOX_LABEL), labels.get(SESSION_LABEL)):
        return False
    if INSTALL_LABEL in labels:
        return labels[INSTALL_LABEL] == install
    mounts = info.get("Mounts")
    return bool(workspace) and isinstance(mounts, list) and any(
        isinstance(m, dict) and m.get("Type") == "bind" and m.get("Destination") == "/workspace"
        and m.get("Source") == workspace for m in mounts)


def install_owner(install: str, workspace_of: Callable[[str], str | None]) -> Callable[[dict], bool]:
    """`owned_by` for a container of any session: `workspace_of(session id)` is that session's resolved workspace, or
    None if the install does not know it."""
    def owns(info: dict) -> bool:
        labels = (info.get("Config") or {}).get("Labels") or {}
        sid = labels.get(SANDBOX_LABEL) or labels.get(SESSION_LABEL) or ""
        if not sid:
            return False
        return owned_by(info, sid, install, None if INSTALL_LABEL in labels else workspace_of(sid))
    return owns


def network_option_error(net: str, detail: str) -> SandboxUnavailable:
    return SandboxUnavailable(
        f"could not create sandbox network {net} with {' and '.join(NO_HOST_ADDRESS)} (needs Docker Engine 28.0 or "
        f"newer): {detail.strip()[:300]}")


def _diagnostic(text: str) -> list[str]:
    """Docker's diagnostic lines, without the empty JSON list `inspect` prints beside an error."""
    return [line.strip() for line in text.strip().splitlines() if line.strip() and line.strip() != "[]"]


def network_not_found(text: str, net: str) -> bool:
    """True only for Docker's own answer that the network `net` (as named in the request) does not exist, alone."""
    return _diagnostic(text) in ([f"Error response from daemon: network {net} not found"],
                                 [f"Error: No such network: {net}"])


async def _running_session_containers(session_id: str, install: str) -> list[str]:
    """Full IDs of the running (or paused, or restarting) containers labelled for `session_id`: its sandbox
    containers and its provider CLI containers. One that carries another install's label is left out. Raises
    SandboxUnavailable when Docker can't be asked. Tests replace `running_session_containers`; this is the query
    itself."""
    code, out, err = await run_cmd(["docker", "ps", "--no-trunc", "--filter", f"label={SESSION_LABEL}={session_id}",
                                    "--filter", "status=running", "--filter", "status=paused",
                                    "--filter", "status=restarting",
                                    "--format", f'{{{{.ID}}}} {{{{.Label "{INSTALL_LABEL}"}}}}'], timeout=30)
    if code != 0:
        raise SandboxUnavailable(f"docker is not reachable: {(err or out).strip()[:300]}")
    running: list[str] = []
    for line in out.splitlines():
        cid, _, owner = line.strip().partition(" ")
        if not cid:
            continue
        if not FULL_ID.fullmatch(cid):
            raise SandboxUnavailable("could not read the list of session containers")
        if owner.strip() and owner.strip() != install:
            continue
        running.append(cid)
    return running


running_session_containers = _running_session_containers


def container_not_found(text: str, container: str) -> bool:
    """True only for Docker's own answer that the container `container` does not exist, alone."""
    return _diagnostic(text) in ([f"Error response from daemon: No such container: {container}"],
                                 [f"Error: No such container: {container}"])


def parse_engine_version(text: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) of a Docker server version (`ENGINE_VERSION`), or None if it is not one."""
    match = ENGINE_VERSION.fullmatch(text.strip())
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def engine_problem(text: str) -> str | None:
    """Why a `docker version --format {{.Server.Version}}` answer is not a supported engine, or None if it is."""
    version = parse_engine_version(text)
    if version is None:
        return f"could not read the Docker Engine version from {text.strip()[:80]!r}"
    if version < MIN_ENGINE:
        return f"Docker Engine {text.strip()} is too old"
    return None


async def ensure_engine() -> None:
    """Fail closed unless the Docker server is Engine 28.0 or newer, the first release that applies the gateway
    options. An unavailable or unreadable version fails too. Checked once per process."""
    global _engine_checked
    if _engine_checked:
        return
    code, out, err = await run_cmd(["docker", "version", "--format", "{{.Server.Version}}"], timeout=30)
    problem = engine_problem(out) if code == 0 else f"could not read the Docker Engine version: {(err or out).strip()[:300]}"
    if problem:
        raise SandboxUnavailable(f"{problem}: the sandbox networks need 28.0 or newer for {' and '.join(NO_HOST_ADDRESS)}")
    _engine_checked = True


# How a network command's record is closed (`Sandbox._close_window`): the log is read up to BARRIER_READS times,
# BARRIER_WAIT seconds apart, until the closing request's line shows; past that the record says it is partial.
BARRIER_READS = 10
BARRIER_WAIT = 0.2


_ENGINE_TIME = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)$")


def engine_time_ns(text: str) -> int | None:
    """An engine time stamp (`Created`: RFC 3339 with up to nine fraction digits and a `Z` or an offset) as
    nanoseconds since the epoch, or None when it is not one."""
    match = _ENGINE_TIME.match(text.strip())
    if match is None:
        return None
    seconds = calendar.timegm(time.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S"))
    zone = match.group(3)
    if zone != "Z":
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        seconds -= (1 if zone[0] == "+" else -1) * (hours * 3600 + minutes * 60)
    return seconds * 10**9 + int((match.group(2) or "").ljust(9, "0"))


async def inspect_network(net: str) -> dict | None:
    """`docker network inspect` of `net` (a name or an ID): its JSON object, or None if it does not exist. Any other
    failure raises SandboxUnavailable."""
    code, out, err = await run_cmd(["docker", "network", "inspect", net], timeout=30)
    if code != 0:
        if network_not_found(f"{out}\n{err}", net):
            return None
        raise SandboxUnavailable(f"could not inspect network {net}: {(err or out).strip()[:300]}")
    info = one_network(out)
    if info is None:
        raise SandboxUnavailable(f"could not read the inspection of network {net}")
    return info


def one_network(out: str) -> dict | None:
    """The JSON object of a `docker network inspect` answer that shows exactly one network, or None."""
    try:
        found = json.loads(out)
    except ValueError:
        return None
    if not isinstance(found, list) or len(found) != 1 or not isinstance(found[0], dict) or \
            not FULL_ID.fullmatch(str(found[0].get("Id", ""))):
        return None
    return found[0]


def isolation_problems(info: dict, *, icc_off: bool = False) -> list[str]:
    """What keeps an inspected network from giving its containers no address on the Docker host: empty when it is a
    bridge, internal, carries both gateway options (and, with `icc_off`, ICC off) and has no gateway address."""
    problems = []
    options = info.get("Options") or {}
    if info.get("Driver") != "bridge":
        problems.append(f"driver {info.get('Driver')!r}, not bridge")
    if info.get("Internal") is not True:
        problems.append("not internal")
    for opt in NO_HOST_ADDRESS + ((ICC_OFF,) if icc_off else ()):
        key, value = opt.split("=", 1)
        if options.get(key) != value:
            problems.append(f"lacks {opt}")
    gateways = [c.get("Gateway") for c in ((info.get("IPAM") or {}).get("Config") or []) if c.get("Gateway")]
    if gateways:
        problems.append(f"has a gateway address ({', '.join(gateways)})")
    return problems


def network_problems(info: dict, role: str) -> list[str]:
    """What keeps an inspected network from being a sandbox network of `role`: empty when it is a bridge, internal,
    carries both gateway options (and, for the session network, ICC off), has no gateway address, and carries the
    harness ownership label for `role`."""
    problems = isolation_problems(info, icc_off=role == SANDBOX_ROLE)
    if (info.get("Labels") or {}).get(OWNER_LABEL) != role:
        problems.append(f"lacks the label {OWNER_LABEL}={role}")
    return problems


def cli_network_problems(net: str, info: dict) -> list[str]:
    """`isolation_problems` of the inspected CLI network `net`, with ICC off where the compose file turns it off."""
    return isolation_problems(info, icc_off=net in ICC_OFF_NETWORKS)


def docker_sync(args: list[str], timeout: float = 30) -> tuple[int, str, str]:
    """`docker <args>` from synchronous code: (exit code, stdout, stderr). A docker that can't run answers 1."""
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return result.returncode, result.stdout or "", result.stderr or ""


def unknown_network(setting: str, net: str, known) -> str | None:
    """Why the network `net` that the setting `setting` names can't be used, or None when it is one of `known`: the
    CLI network check and `CLI_MIGRATE_COMMAND` know the compose files' network names only, and nothing checks or
    migrates another."""
    if net in known:
        return None
    return (f"{setting} is {net!r}, which is not a network the CLI network check and `{CLI_MIGRATE_COMMAND}` know "
            f"({', '.join(sorted(known))}): set {setting} back to one of them")


def proxy_network_problem(cfg: SandboxConfig) -> str | None:
    """Why network commands can't run with this `sandbox.proxy_network`, or None (`unknown_network`)."""
    return unknown_network("sandbox.proxy_network", cfg.proxy_network, {SANDBOX_PROXY_NETWORK})


def cli_network_problem(net: str, setting: str = "") -> str | None:
    """Why no CLI backend container may run on the network `net`, or None when one may: `net` is one of
    `CLI_NETWORKS` (`unknown_network`; `setting` names the setting it came from), the Docker Engine is 28.0 or newer,
    and the network is internal with both gateway options and no gateway address (`cli_network_problems`). A network
    that is missing, or whose inspection fails or can't be read, is refused too. Synchronous (it runs `docker`
    itself), so the backends' threads and their async starts (through a thread) share it."""
    global _engine_checked
    unknown = unknown_network(setting or "the backend's network setting", net, CLI_NETWORKS)
    if unknown:
        return unknown
    if not _engine_checked:
        code, out, err = docker_sync(["version", "--format", "{{.Server.Version}}"])
        problem = engine_problem(out) if code == 0 else \
            f"could not read the Docker Engine version: {(err or out).strip()[:300]}"
        if problem:
            return f"{problem}: the CLI backend networks need 28.0 or newer for {' and '.join(NO_HOST_ADDRESS)}"
        _engine_checked = True
    code, out, err = docker_sync(["network", "inspect", net])
    if code != 0:
        if network_not_found(f"{out}\n{err}", net):
            return f"network {net} does not exist"
        return f"could not inspect network {net}: {(err or out).strip()[:300]}"
    info = one_network(out)
    if info is None:
        return f"could not read the inspection of network {net}"
    problems = cli_network_problems(net, info)
    if problems:
        return (f"network {net} is not isolated ({'; '.join(problems)}): it must be internal with "
                f"{' and '.join(NO_HOST_ADDRESS)} (Docker Engine 28.0 or newer). Stop the daemon and run: "
                f"{CLI_MIGRATE_COMMAND}")
    return None


async def verify_network(net: str, role: str) -> dict:
    """Inspect `net` and raise SandboxUnavailable naming the gateway options unless it is a sandbox network of `role`
    (`network_problems`). Returns the inspection."""
    info = await inspect_network(net)
    if info is None:
        raise SandboxUnavailable(f"sandbox network {net} is missing after it was created")
    problems = network_problems(info, role)
    if problems:
        raise SandboxUnavailable(f"sandbox network {net} is not isolated ({'; '.join(problems)}): it must be internal "
                                 f"with {' and '.join(NO_HOST_ADDRESS)} (Docker Engine 28.0 or newer)")
    return info


def migrate_error(net: str, problems: list[str]) -> SandboxUnavailable:
    return SandboxUnavailable(
        f"sandbox network {net} was created without {' and '.join(NO_HOST_ADDRESS)} ({'; '.join(problems)}), so no "
        f"command runs on it. Stop the daemon and run: {MIGRATE_COMMAND} (docs/INSTALL.md, Sandbox network commands)")


async def ensure_networks(cfg: SandboxConfig) -> str:
    """Create the sandbox network (and the proxies' `egress_network`) if missing, verify it and return its full ID.
    The engine must be 28.0 or newer, every create is inspected, and a network that is not a verified sandbox network
    fails the call with SandboxUnavailable: nothing creates it without the gateway options, and an existing one
    without them is left for `harness sandbox migrate-network`."""
    await ensure_engine()
    code, out, err = await run_cmd(["docker", "network", "ls", "--format", "{{.Name}}"], timeout=30)
    if code != 0:
        raise SandboxUnavailable(f"docker is not reachable: {(err or out).strip()[:300]}")
    existing = set(out.split())
    if cfg.network not in existing:
        code, out, err = await run_cmd(["docker", "network", "create", *SANDBOX_NETWORK_OPTIONS, cfg.network],
                                       timeout=30)
        if code != 0 and "already exists" not in err:  # one made at the same moment by another start is checked below
            raise network_option_error(cfg.network, err or out)
    info = await inspect_network(cfg.network)
    if info is None:
        raise SandboxUnavailable(f"sandbox network {cfg.network} is missing after it was created")
    problems = network_problems(info, SANDBOX_ROLE)
    if problems:
        raise migrate_error(cfg.network, problems)
    _networks_checked[cfg.network] = info["Id"]
    if cfg.egress_network not in existing:
        await run_cmd(["docker", "network", "create", "-o", ICC_OFF, cfg.egress_network], timeout=30)
    return info["Id"]


async def verified_network_id(cfg: SandboxConfig) -> str:
    """The full ID of the verified sandbox network: `ensure_networks` the first time this process uses `cfg.network`.
    It is only the network's ID: a container's own attachments are checked against it on every use."""
    return _networks_checked.get(cfg.network) or await ensure_networks(cfg)


async def inspect_container(ref: str) -> dict | None:
    """`docker container inspect` of `ref` (a full ID, or a name only to find an ID): its JSON object, or None if
    Docker answers exactly that it does not exist. Any other failure raises SandboxUnavailable."""
    code, out, err = await run_cmd(["docker", "container", "inspect", ref], timeout=30)
    if code != 0:
        if container_not_found(f"{out}\n{err}", ref):
            return None
        raise SandboxUnavailable(f"could not inspect container {ref}: {(err or out).strip()[:300]}")
    try:
        found = json.loads(out)
    except ValueError:
        found = None
    if not isinstance(found, list) or len(found) != 1 or not isinstance(found[0], dict) or \
            not FULL_ID.fullmatch(str(found[0].get("Id", ""))) or (FULL_ID.fullmatch(ref) and found[0]["Id"] != ref):
        raise SandboxUnavailable(f"could not read the inspection of container {ref}")
    return found[0]


def attachments(info: dict) -> dict[str, str] | None:
    """An inspected container's networks as {name: network ID} (the ID is empty for a container that never started),
    or None if they can't be read."""
    try:
        found = (info.get("NetworkSettings") or {}).get("Networks")
        if not isinstance(found, dict):
            return None
        return {str(name): str((net or {}).get("NetworkID") or "") for name, net in found.items()}
    except (TypeError, AttributeError):
        return None


def proxy_container(cfg: SandboxConfig) -> str:
    """The sandbox egress proxy's container: the host name in `sandbox.proxy`."""
    return urlsplit(cfg.proxy).hostname or cfg.proxy


def egress_network(cfg: SandboxConfig, session_id: str) -> str:
    """The session's own network to the proxy. Only that session's container and the proxy ever join it, so two
    sessions with network commands running at once share no network. Each network command creates it again, so
    every command's network has an ID of its own."""
    return f"{cfg.proxy_network}-{session_id}"


async def _drop_network(net_id: str, members: list[str]) -> None:
    """Take `members` (container IDs) off the network `net_id` and remove it, checked by what Docker shows
    afterwards: the network with that ID is gone. Raises PlacementError otherwise."""
    for member in members:
        await run_cmd(["docker", "network", "disconnect", "-f", net_id, member], timeout=30)
    code, out, err = await run_cmd(["docker", "network", "rm", net_id], timeout=30)
    if await inspect_network(net_id) is not None:
        raise PlacementError(f"could not remove network {net_id}: {(err or out).strip()[:300] or 'it is still there'}")


async def remove_egress_network(cfg: SandboxConfig, session_id: str, owns: Callable[[dict], bool]) -> bool:
    """Drop the session's proxy network left by an earlier command, if any. It is found by name once and then handled
    by its ID; only a network labelled as this session's proxy network is removed, with every container on it taken
    off first. Checked: it is gone afterwards. Another install on the same engine can hold a network of that name, so
    it is removed only if every member but the proxy is this install's (`owns(inspection)`); otherwise it is left
    alone, logged, and False returned. True when there is no such network any more."""
    net = egress_network(cfg, session_id)
    info = await inspect_network(net)
    if info is None:
        return True
    if (info.get("Labels") or {}).get("agent-harness.egress") != session_id:
        raise SandboxUnavailable(f"network {net} is not this session's proxy network, so it was left alone")
    members = info.get("Containers") or {}
    foreign = []
    for member in sorted(members):
        if (members[member] or {}).get("Name") == proxy_container(cfg):
            continue
        found = await inspect_container(member)
        if found is not None and not owns(found):
            foreign.append(str(found.get("Name") or member).lstrip("/"))
    if foreign:
        log.info("proxy network %s holds containers that are not this install's (%s), so it was left alone", net,
                 ", ".join(foreign))
        return False
    await _drop_network(info["Id"], sorted(members))
    return True


class Sandbox:
    """One session's sandbox container. Each container has a name used once (`harness-<session>-<random>`) and is
    handled by its full ID from its creation on: every start, exec, stop, kill and rm names that ID, and each network
    connect and disconnect names network and container IDs. A call that outlives its container can then only reach
    that container, or fail. A container is created stopped, asking for the verified sandbox network's ID, and started
    once; before the start only the image's own idle command runs, and nothing is exec'd in it until Docker shows it
    running on exactly that network. A container is never started a second time or reused by another process: a
    stopped one, one an earlier process made, and any doubt about where one sits remove it, and the next command
    creates a new one under a new name. Only containers of this install (`install`) are ever removed: another install
    on the same engine may have sessions with the same IDs."""

    def __init__(self, session_id: str, workspace: Path, cfg: SandboxConfig, *, project: str = "", setup: str = "",
                 known: bool = False, on_event=None, user_id: str = OWNER_USER_ID,
                 disk_limits: Callable[[], Awaitable[DiskLimits | None]] | None = None, install: str = ""):
        self.session_id = session_id
        self.project = project      # names the per-project pip/npm cache volumes (#429)
        self.user_id = user_id      # with the project, so principals never share a writable cache (#529)
        self.setup = setup.strip()  # run (with network) each time a container is created
        self.known = known          # the session has run tools before, so a "created" container is a recreation
        self.on_event = on_event    # on_event(type, data): session events from here (setup result, disk limit)
        self.disk_limits = disk_limits  # async () -> DiskLimits or None: each command's disk watchdog limits (#525)
        self.workspace = workspace.resolve()
        self.install = install or install_identity(self.workspace.parent)   # the daemon passes its data directory's
        self.cfg = cfg
        self.legacy_name = f"harness-{session_id}"   # the one name containers had before they were named per creation
        self.name = ""              # the current container's name, never given to another container
        self.container_id = ""      # the current container's full ID; every Docker call after its creation uses it
        self.stop_failed = False    # the last `docker stop` of the current container failed: it may still be running
        self._found = False         # this process has looked for containers an earlier one left
        self._sweep = False         # the stop looks for leftovers: this object tried a creation, or the run is recovered
        self._sweep_running = False  # the stop also removes what `running_session_containers` finds (`mark_left_running`)
        self._retire = False        # the current container must be removed before anything else uses it
        self._attempts: list[tuple[str, asyncio.Event]] = []   # creations not settled: (name, the client has ended)
        self._clients: list[tuple[asyncio.Future, asyncio.Event]] = []   # exec clients and their 'gone' events
        self._lock = asyncio.Lock()
        self._idle_timer: asyncio.Task | None = None

    # -- identity ------------------------------------------------------------------------------------------------

    async def _discard(self, cid: str | None = None) -> None:
        """Remove the container `cid` (the current one by default) by its ID, ending everything running in it (its
        durable state lives on its mounts); fail unless it is gone."""
        cid = cid or self.container_id
        if not cid:
            return
        code, out, err = await run_cmd(["docker", "rm", "-f", cid], timeout=60)
        if code != 0 and not container_not_found(f"{out}\n{err}", cid):
            if cid == self.container_id:
                self._retire = True     # still removed before anything else uses the sandbox
            await run_cmd(["docker", "kill", cid], timeout=30)   # what runs in it ends even while it stays
            raise SandboxUnavailable(f"could not remove sandbox container {cid[:12]}: {(err or out).strip()[:300]}")
        if cid == self.container_id:
            self.container_id, self.name, self._retire = "", "", False
            self.stop_failed = False

    async def _inspect_held(self, cid: str, ref: str = "") -> dict | None:
        """`inspect_container` of `ref` (default: `cid`, a container this object made) while `cid` is in use
        (`_while_held`)."""
        return await self._while_held(cid, inspect_container(ref or cid))

    async def _while_held(self, cid: str, read: Awaitable):
        """Await the inspection `read` made while container `cid` is in use. If it fails in any way, `cid` is removed
        by its ID (or stays marked for removal) and the call fails; a cancel marks it and goes on at once."""
        try:
            return await read
        except BaseException as e:
            if cid and cid == self.container_id:
                self._retire = True
            if cid and isinstance(e, Exception):
                try:
                    await self._discard(cid)
                except Exception as d:
                    log.warning("sandbox %s: %s", self.legacy_name, d)
            raise

    def _owned(self, info: dict) -> bool:
        """True if the inspected container is a sandbox container of this session made by this install: it carries
        this install's label or, made before containers carried one, mounts this session's workspace."""
        return owned_by(info, self.session_id, self.install, str(self.workspace))

    async def _left_behind(self) -> list[str]:
        """Full IDs of this session's sandbox containers on the engine that this install owns (`_owned`), including
        one named the old way. Each candidate is inspected; one of another install is left alone. Nothing is removed
        here, so a failure only fails the call."""
        code, out, err = await run_cmd(["docker", "ps", "-a", "--no-trunc", "--filter",
                                        f"label={SANDBOX_LABEL}={self.session_id}", "--format", "{{.ID}}"], timeout=30)
        if code != 0:
            raise SandboxUnavailable(f"docker is not reachable: {(err or out).strip()[:300]}")
        found = out.split()
        if any(not FULL_ID.fullmatch(cid) for cid in found):
            raise SandboxUnavailable("could not read the list of sandbox containers")
        owned: list[str] = []
        for ref in [*found, self.legacy_name]:
            info = await inspect_container(ref)
            if info is not None and self._owned(info) and info["Id"] not in owned:
                owned.append(info["Id"])
            elif info is not None and info["Id"] not in owned:
                log.info("sandbox %s: container %s is not this install's, so it was left alone", self.legacy_name,
                         info["Id"][:12])
        return owned

    async def _settle_attempts(self) -> None:
        """Settle each creation whose result this object did not read (a cancel, a failed or unreadable answer): the
        container Docker may have made under that attempt's name is removed by its full ID, if this install owns it.
        While an attempt's `docker create` client is not seen to end, nothing new is created."""
        for name, ended in list(self._attempts):
            if not ended.is_set():
                raise SandboxUnavailable(f"the creation of sandbox container {name} has not ended yet, so no new "
                                         "container is made")
            info = await inspect_container(name)
            if info is not None and self._owned(info):
                await self._discard(info["Id"])
            self._attempts.remove((name, ended))

    async def _settle(self) -> None:
        """Before anything uses the container: remove one marked for removal, and one an exec client may still reach
        (a cancelled client that was not seen to end). The first time in this process, also remove every container of
        this session that this object did not make, and the proxy network an earlier command left: what an earlier
        process knew about its containers (one marked for removal, a client not seen to end) is gone with it, so
        none of them is ever used again. A creation not settled (`_settle_attempts`) is settled first."""
        if any(not (task.done() and gone.is_set()) for task, gone in self._clients):
            self._retire = True
        self._clients = []
        if self._retire:
            await self._discard()
        await self._settle_attempts()
        if self._found:
            return
        for cid in await self._left_behind():
            if cid != self.container_id:
                await self._discard(cid)
        await remove_egress_network(self.cfg, self.session_id, self._owned)
        self._found = True

    def _placed(self, info: dict, expected: dict[str, str], *, created: bool = False) -> bool:
        """True if the inspected container is this session's current one, made for the verified sandbox network's ID,
        and Docker shows it on exactly `expected` ({network name: full ID}). A container that never started
        (`created`) shows no network ID yet: Docker assigns it at the start. It is then held to the network it asked
        for, the verified network's ID; once started, an empty network ID fails."""
        found = attachments(info)
        labels = (info.get("Config") or {}).get("Labels") or {}
        if info.get("Id") != self.container_id or found is None or set(found) != set(expected) or \
                labels.get(SANDBOX_LABEL) != self.session_id or labels.get(INSTALL_LABEL) != self.install or \
                (info.get("HostConfig") or {}).get("NetworkMode") != expected[self.cfg.network]:
            return False
        return all(found[name] == net_id or (created and name == self.cfg.network and found[name] == "")
                   for name, net_id in expected.items())

    async def _admit(self, egress: tuple[str, str] | None = None) -> str:
        """The admission check before every exec: Docker must show the current container running on exactly the
        verified sandbox network, by full ID, plus `egress` (name, full ID) for a network command, and on nothing else.
        Returns the container ID the exec must name. Otherwise the container is removed, which ends whatever runs in
        it, and PlacementError refuses the command."""
        expected = {self.cfg.network: await verified_network_id(self.cfg)}
        if egress is not None:
            expected[egress[0]] = egress[1]
        cid = self.container_id
        info = await self._inspect_held(cid) if cid else None
        if info is not None and (info.get("State") or {}).get("Status") == "running" and self._placed(info, expected):
            return cid
        await self._discard(cid)
        raise PlacementError(f"sandbox container {cid[:12] or self.name or '(none)'} was not running on exactly "
                             f"{', '.join(expected)}, so it was removed and the command did not run; the next command "
                             "creates it again")

    async def _start(self, cid: str, net_id: str) -> None:
        """Start the new container `cid` by its ID and check where Docker put it. Before the start it must ask for
        exactly the verified network's ID, and that network must still hold its name (Docker joins a container that
        never ran to its network by name). The start runs only the image's own idle command (`--init` and
        `sleep infinity`, under the image's entrypoint if it has one); after it, Docker must show the container
        running on exactly the verified network's ID. Until that check passes, nothing is exec'd in it, and the
        container is marked: any mismatch, empty network ID, unreadable answer or cancel removes it by its ID (killing
        it if it can't be removed) and fails the call."""
        expected = {self.cfg.network: net_id}
        self._retire = True
        try:
            info = await inspect_container(cid)
            if info is None or (info.get("State") or {}).get("Status") != "created" or \
                    not self._placed(info, expected, created=True) or info.get("Name") != f"/{self.name}":
                raise PlacementError(f"sandbox container {cid[:12]} did not ask for exactly {self.cfg.network} "
                                     "before its start")
            current = await inspect_network(self.cfg.network)
            if current is None or current.get("Id") != net_id or network_problems(current, SANDBOX_ROLE):
                _networks_checked.pop(self.cfg.network, None)
                raise PlacementError(f"sandbox network {self.cfg.network} changed before the container started")
            code, out, err = await run_cmd(["docker", "start", cid], timeout=60)
            if code != 0:
                raise SandboxUnavailable(f"could not start sandbox container {self.name}: {(err or out).strip()[:300]}")
            info = await inspect_container(cid)
            if info is None or (info.get("State") or {}).get("Status") != "running" or not self._placed(info, expected):
                _networks_checked.pop(self.cfg.network, None)   # checked again before the next container
                raise PlacementError(f"sandbox container {cid[:12]} was not running on exactly {self.cfg.network} "
                                     "after its start, so it was removed and nothing ran in it")
        except BaseException:   # a cancel too: a container that was not checked is never used
            try:
                await self._discard(cid)
            except SandboxUnavailable as e:
                log.warning("sandbox %s: %s", self.legacy_name, e)
            raise
        self._retire = False

    async def ensure_running(self) -> str:
        """Create the container, or keep the running one this object made. Returns 'running' or 'created'. A
        container is used only while Docker shows it running on exactly the verified sandbox network; a stopped,
        missing or misplaced one is removed by its ID and a new one created, fresh from the image. Nothing starts a
        container a second time."""
        await self._settle()
        net_id = await verified_network_id(self.cfg)
        cid = self.container_id
        if cid:
            info = await self._inspect_held(cid)
            if info is not None and (info.get("State") or {}).get("Status") == "running" and \
                    self._placed(info, {self.cfg.network: net_id}):
                return "running"
            await self._discard(cid)
        self.container_id, self.name = "", ""
        await self._create(await ensure_networks(self.cfg))
        return "created"

    async def _create(self, net_id: str) -> None:
        """Create a stopped container under a new name on the verified network's full ID, then start and check it.
        The attempt is kept by that name until its ID is read: a cancel, a failure or an answer that can't be read
        leaves it for `_settle_attempts`, which runs before anything else uses the sandbox."""
        name = f"{self.legacy_name}-{secrets.token_hex(6)}"
        ended = asyncio.Event()
        self._attempts.append((name, ended))
        self._sweep = True      # whatever happens to this attempt, a container may now exist that the stop must find
        self._found = False     # until this attempt is settled, the next call also looks for what it left
        code, out, err = await run_cmd(["docker", "create", *self.create_options(name, net_id)], timeout=120,
                                       drain=CLIENT_DRAIN, finished=ended, late=True)
        cid = out.strip().splitlines()[-1].strip() if code == 0 and out.strip() else ""
        if code != 0 or not FULL_ID.fullmatch(cid):
            try:
                await self._settle_attempts()
            except Exception as e:
                log.warning("sandbox %s: %s", self.legacy_name, e)
            raise SandboxUnavailable(f"could not create sandbox container: {(err or out).strip()[:500]}")
        self._attempts.remove((name, ended))
        self.container_id, self.name, self._found = cid, name, True
        await self._start(cid, net_id)

    def create_options(self, name: str, net_id: str) -> list[str]:
        """What follows `docker create` for this session's container, named `name`, on the network `net_id`."""
        return [
            "--init",  # --init: `sleep` would ignore SIGTERM and slow every stop
            "--name", name,
            "--label", f"{SESSION_LABEL}={self.session_id}",
            "--label", f"{SANDBOX_LABEL}={self.session_id}",
            "--label", f"{INSTALL_LABEL}={self.install}",
            "--label", f"agent-harness.cache={self._cache_key()}",
            "--network", net_id,
            "--memory", self.cfg.memory,
            "--cpus", str(self.cfg.cpus),
            "--pids-limit", str(self.cfg.pids),
            "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={SECCOMP_PROFILE}",
            "--cap-drop", "NET_RAW", "--cap-drop", "MKNOD", "--cap-drop", "AUDIT_WRITE",
            "--mount", f"type=bind,source={self.workspace},target=/workspace",
            *self._cache_mounts(),
            "-w", "/workspace",
            self.cfg.image, "sleep", "infinity",
        ]

    def _cache_key(self) -> str:
        """Whose caches the container mounts: 'owner', or 'u' and a hash of the user id."""
        if self.user_id == OWNER_USER_ID:
            return "owner"
        return "u" + hashlib.sha256(self.user_id.encode("utf-8")).hexdigest()[:16]

    def _cache_mounts(self) -> list[str]:
        """Named per-project volumes for the pip and npm caches, so a recreated container reinstalls from cache."""
        if not self.project:
            return []
        # Member project slugs can equal the owner's, so a non-owner volume name carries a hash of the user id. It goes
        # before the cache name ('pip'/'npm' for the owner, 'u<hash>' for others), so no project name can make two
        # principals' names collide. The owner's names stay as they were, keeping existing caches.
        prefix = "" if self.user_id == OWNER_USER_ID else f"{self._cache_key()}-"
        out: list[str] = []
        for name, target in (("pip", "/root/.cache/pip"), ("npm", "/root/.npm")):
            out += ["--mount", f"type=volume,source={self.cfg.cache_volume_prefix}-{prefix}{name}-{self.project},target={target}"]
        return out

    def _proxy_env(self) -> list[str]:
        """`docker exec` options that send one command through the egress proxy; set for that exec only."""
        return [arg for var in PROXY_VARIABLES for arg in ("-e", f"{var}={self.cfg.proxy}")]

    # -- the way out ---------------------------------------------------------------------------------------------

    async def _attach_egress(self, made: list) -> tuple[str, str]:
        """Give the current container the session's way out for one command and return its network (name, full ID).
        It is never `egress_network`: that one reaches the host, the LAN and the tailnet. The network is created new,
        verified, and joined by the proxy and the container by their IDs; `made` receives (network ID, proxy ID) as
        soon as the network exists, so the caller's detach removes it whatever fails after. A failed inspection of the
        proxy or of the new network removes the session container too (`_while_held`)."""
        cid = self.container_id
        if not cid:
            raise PlacementError("there is no sandbox container to attach")
        proxy = proxy_container(self.cfg)
        info = await self._inspect_held(cid, proxy)
        if info is None or (info.get("State") or {}).get("Running") is not True:
            raise ProxyNotRunning(
                f"network commands go out only through the sandbox egress proxy, and its container {proxy} is not "
                f"running. Start it from the agent-harness checkout with: {PROXY_START}")
        proxy_id = info["Id"]
        unknown = proxy_network_problem(self.cfg)
        if unknown:
            raise SandboxUnavailable(f"the network command did not run: {unknown}")
        await ensure_engine()
        net = egress_network(self.cfg, self.session_id)
        create = ["docker", "network", "create", *EGRESS_NETWORK_OPTIONS,
                  "--label", f"agent-harness.egress={self.session_id}", net]
        code, out, err = await run_cmd(create, timeout=30)
        if code != 0 and "already exists" in err:  # left by a run that ended without its detach
            if not await remove_egress_network(self.cfg, self.session_id, self._owned):
                raise SandboxUnavailable(f"network {net} holds containers that are not this install's, so it was "
                                         "left alone and the network command did not run")
            code, out, err = await run_cmd(create, timeout=30)
        if code != 0:
            raise network_option_error(net, err or out)
        egress_id = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not FULL_ID.fullmatch(egress_id):
            raise SandboxUnavailable(f"could not read the ID of the new network {net}")
        made.append((egress_id, proxy_id))
        if (await self._while_held(cid, verify_network(egress_id, EGRESS_ROLE))).get("Name") != net:
            raise SandboxUnavailable(f"network {egress_id[:12]} is not {net}")
        for member in (proxy_id, cid):   # a new network has no members, so any error is a failure
            code, out, err = await run_cmd(["docker", "network", "connect", egress_id, member], timeout=30)
            if code != 0:
                raise SandboxUnavailable(f"could not enable network: {(err or out).strip()[:300]}")
        # What Docker reports, not what the connects said: the proxy on this network, and the session container on
        # exactly its sandbox network and this one (checked by the exec's own admission).
        proxy_networks = attachments(await self._inspect_held(cid, proxy_id) or {})
        if proxy_networks is None or proxy_networks.get(net) != egress_id:
            raise SandboxUnavailable(f"could not enable network: the proxy {proxy} is not on {net}")
        return net, egress_id

    async def _detach_egress(self, made: list, cid: str) -> None:
        """Take container `cid` and the proxy off the networks in `made` and remove them, by ID, checked by what Docker
        shows afterwards. Bound to `cid` and those network IDs, so a late detach never touches a newer container or
        network. If `cid` is still the current container and Docker does not confirm it is back on exactly the sandbox
        network, it is removed and PlacementError raised."""
        problem = None
        for egress_id, proxy_id in made:
            try:
                await _drop_network(egress_id, [cid, proxy_id])
            except Exception as e:
                problem = e
        if not cid or cid != self.container_id:
            if problem is not None:
                raise PlacementError(str(problem))
            return
        try:
            info = await inspect_container(cid)
            if problem is not None or info is None or \
                    not self._placed(info, {self.cfg.network: await verified_network_id(self.cfg)}):
                raise PlacementError(f"could not take {cid[:12]} off its proxy network"
                                     + (f": {problem}" if problem else ""))
        except PlacementError:
            await self._discard(cid)
            raise
        except Exception as e:  # any failed inspection: the container is removed by its ID
            await self._discard(cid)
            raise PlacementError(str(e)) from e

    async def _with_egress(self, run: Callable[[tuple[str, str]], Awaitable]):
        """Run `run(egress)` with the way out attached, then detach whatever was attached, shielded from a cancel."""
        made: list = []
        cid = self.container_id
        try:
            egress = await self._attach_egress(made)
            return await run(egress)
        finally:
            await asyncio.shield(self._detach_egress(made, cid))

    async def _run_setup(self) -> str:
        """Run the project's setup command in a fresh container. Returns 'ok' or a failure description, and reports
        it as a `sandbox_setup` session event. Only the command's own failure, the disk watchdog and a stopped proxy
        are setup results; any other SandboxUnavailable (where the container sits, the proxy network, a removal) removes
        the container, so the next call creates it and runs setup again, and is raised."""
        try:
            code, out, err = await self._with_egress(
                lambda egress: self._run_in(self._proxy_env(), self.setup, SETUP_TIMEOUT, egress))
            detail = "" if code == 0 else f"exit {code}: {(err or out).strip()[-500:]}"
        except (ProxyNotRunning, DiskLimitExceeded) as e:
            code, detail = 1, str(e)
        except SandboxUnavailable:
            await self._discard()
            raise
        if self.on_event:
            self.on_event("sandbox_setup", {"command": self.setup, "ok": code == 0, "detail": detail})
        return "ok" if code == 0 else f"failed ({detail})"

    # -- commands ------------------------------------------------------------------------------------------------

    async def _client(self, args: list[str], timeout: float) -> tuple[int, str, str]:
        """run_cmd for a `docker exec` client, tracked until Docker's client is seen to end: one a cancel leaves
        running past the drain marks the container for removal before the next command (`_settle`)."""
        finished = asyncio.Event()
        task = asyncio.ensure_future(run_cmd(args, timeout=timeout, drain=CLIENT_DRAIN, finished=finished))
        self._clients.append((task, finished))
        return await task

    async def _run_in(self, env: list[str], command: str, timeout: int,
                      egress: tuple[str, str] | None = None) -> tuple[int, str, str]:
        """Run one command in the container under the disk watchdog, right after the admission check (with `egress`
        for a network command), naming the admitted container's ID. `timeout` inside the container stops the command;
        the host timeout is a backstop."""
        cid = await self._admit(egress)
        return await self._watched(
            ["docker", "exec", *env, "-w", "/workspace", cid, "timeout", "-k", "5", str(timeout), "sh", "-c",
             command], timeout=timeout + 30, cid=cid)

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def arm_idle_stop(self) -> None:
        """(Re)start the idle timer; a no-op unless sandbox.idle_stop_seconds is set. Needs a running loop."""
        self._cancel_idle_timer()
        if self.cfg.idle_stop_seconds > 0:
            self._idle_timer = asyncio.get_running_loop().create_task(self._idle_stop_after())

    async def _idle_stop_after(self) -> None:
        await asyncio.sleep(self.cfg.idle_stop_seconds)
        self._idle_timer = None
        await self.stop_if_idle()

    async def stop_if_idle(self) -> bool:
        """Stop the container unless a command holds the lock (or idle stopping is off). Used when the session waits
        on an approval or the GPU guard, and by the idle timer. The next command removes the stopped container and
        creates a new one."""
        if self.cfg.idle_stop_seconds <= 0 or self._lock.locked():
            return False
        async with self._lock:
            cid = self.container_id
            info = await self._inspect_held(cid) if cid else None
            if info is None or (info.get("State") or {}).get("Status") != "running":
                return False
            self._cancel_idle_timer()
            await self.stop(idle=True)
            return True

    async def exec(self, command: str, timeout: int = 120, network: bool = False) -> tuple[int, str]:
        self._cancel_idle_timer()
        try:
            return await self._exec(command, timeout, network)
        finally:
            self.arm_idle_stop()

    async def _exec(self, command: str, timeout: int, network: bool) -> tuple[int, str]:
        notice = ""
        async with self._lock:
            started = await self.ensure_running()
            setup_result = await self._run_setup() if started == "created" and self.setup else None
            if started == "created" and self.known:
                notice = ("[sandbox environment recreated: /workspace and your checkpoints are intact, but packages "
                          "installed outside /workspace and processes you started earlier (servers, watchers) are gone. "
                          + (f"The project setup command was re-run: {setup_result}."
                             if setup_result else "No project setup command is configured, so reinstall what you need.")
                          + "]\n")
            self.known = True
            env = self._proxy_env() if network else []
            # Admitted again here, after any setup: an offline command runs only on exactly the sandbox network.
            if network:
                code, out, err = await self._with_egress(lambda egress: self._run_network(env, command, timeout, egress))
            else:
                code, out, err = await self._run_in(env, command, timeout)
        output = notice + out + (("\n" + err) if err else "")
        if code == 124:
            output += f"\n[command timed out after {timeout}s]"
        return code, output

    async def _run_network(self, env: list[str], command: str, timeout: int,
                           egress: tuple[str, str]) -> tuple[int, str, str]:
        """Run a network command; when its caller holds a ConnectionLog (`CONNECTIONS`), fill it with what the egress
        proxy logged for this container while the command ran, read before its proxy network is taken down. A command
        that raises (a disk limit, a cancel) leaves the record unread."""
        record = CONNECTIONS.get()
        if record is None:
            return await self._run_in(env, command, timeout, egress)
        result = await self._run_in(env, command, timeout, egress)
        await self._read_connections(record, *egress)
        return result

    async def _read_connections(self, record: ConnectionLog, net: str, net_id: str) -> None:
        """Add the proxy's log lines whose source is this container's address on `net` (ID `net_id`), from when the
        engine created that network, by the engine's own clock: the daemon's clock can be ahead of or behind it, and
        no other container held that address on a network of this engine since then. The window closes at the line
        of a request made after the command ended (`_close_window`); the log is read again, a bounded number of
        times, until that line shows, and the record is partial if it never does. A failure is noted in `record`;
        it never changes the command's own result."""
        try:
            info = await inspect_container(self.container_id) if self.container_id else None
            settings = (((info or {}).get("NetworkSettings") or {}).get("Networks") or {}).get(net) or {}
            sources = [a for a in (settings.get("IPAddress"), settings.get("GlobalIPv6Address")) if a]
            if not sources:
                record.error = "the session container has no address on its proxy network"
                return
            since_ns = engine_time_ns(str((await inspect_network(net_id) or {}).get("Created") or ""))
            if since_ns is None:
                record.error = "could not read when the command's proxy network was created"
                return
            seconds, nanos = divmod(since_ns, 10**9)
            port = await self._close_window()
            closed = None
            for attempt in range(BARRIER_READS):
                code, out, _err = await run_cmd(["docker", "logs", "--since", f"{seconds}.{nanos:09d}",
                                                 proxy_container(self.cfg)], timeout=30)
                if code != 0:
                    record.error = "could not read the egress proxy log"
                    return
                if unattributed(out):
                    record.error = "the egress proxy logs no source address; rebuild its image to record connections"
                    return
                closed = before_closing(out, port) if port is not None else None
                if closed is not None or port is None or attempt == BARRIER_READS - 1:
                    break
                await asyncio.sleep(BARRIER_WAIT)
            for source in sources:
                record.add(proxy_connections(out if closed is None else closed, str(source)))
            if closed is None:
                record.partial = True
                record.error = ("the egress proxy log could not be confirmed complete: the command's last requests "
                                "may be missing")
            else:
                record.recorded = True
        except Exception as e:   # noqa: BLE001 - the record is best effort; the command already ran
            log.warning("could not read the egress proxy log for %s: %s", self.session_id, e)
            record.error = "could not read the egress proxy log"

    async def _close_window(self) -> int | None:
        """Make one request from inside the egress proxy's own container after the command ended: a CONNECT from and
        to `CLOSING_SOURCE` on a random port, which the proxy refuses and logs. The proxy writes that line only once
        every request it accepted earlier has its line (`harness.egress_proxy`), and writes its log in order, so once
        that line shows in the engine's log, every request the command made before it ended is there too. Its port, or
        None when the request could not be made or was not answered in time (the record is then partial)."""
        listen = urlsplit(self.cfg.proxy).port or 8888
        port = listen
        while port == listen:
            port = 1024 + secrets.randbelow(65536 - 1024)
        try:
            code, _out, _err = await run_cmd(closing_request(proxy_container(self.cfg), port, listen), timeout=30)
        except Exception as e:   # noqa: BLE001 - the record says it is partial instead
            log.warning("could not close the egress proxy log window for %s: %s", self.session_id, e)
            return None
        return port if code == 0 else None

    async def _watched(self, args: list[str], timeout: float, cid: str) -> tuple[int, str, str]:
        """The exec client under the disk watchdog (#525). Once the command passes a limit, or the watchdog itself
        fails, the container `cid` is removed, which ends the command and anything it left running in the background,
        and DiskLimitExceeded is raised."""
        limits = await self.disk_limits() if self.disk_limits is not None else None
        if limits is None:
            return await self._client(args, timeout)
        watch = DiskWatch(self.workspace, limits)
        await asyncio.to_thread(watch.start)
        command = asyncio.ensure_future(self._client(args, timeout))
        watcher = asyncio.ensure_future(watch.run())
        try:
            await asyncio.wait({command, watcher}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            command.cancel()    # the client is tracked: one that outlives its drain gets the container removed
            raise
        finally:
            watcher.cancel()
        try:    # a limit passed as the command ended still counts: it may have left a writer behind
            reason = watcher.result() if watcher.done() else await watch.final()
        except Exception as e:  # fail closed: a command nothing watches could fill the drive
            reason = f"the disk watchdog failed ({type(e).__name__}: {e})"
        if not reason:
            return command.result()
        # End the docker exec client (waiting up to its drain), then remove the container by its ID: a client still
        # alive can only reach that container, which is gone, and the next command creates a new one.
        command.cancel()
        await asyncio.wait({command})
        stopped, detail = await self._halt(cid)
        if self.on_event:
            self.on_event("sandbox_disk_limit", {"reason": reason, "stopped": stopped})
        if not stopped:
            raise DiskLimitExceeded(
                f"the command had to be stopped because {reason}, but the sandbox could not be stopped "
                f"({detail}), so it may still be running.")
        raise DiskLimitExceeded(
            f"the command was stopped because {reason}. The sandbox was reset, so background processes "
            "are gone; /workspace keeps what was written. Delete build artifacts or other large files before "
            "running it again.")

    async def _halt(self, cid: str) -> tuple[bool, str]:
        """Stop everything running in the container `cid`: (stopped, why not). It is removed by ID (its durable state
        lives on its mounts) and the next command creates a new one. A kill is the fallback when the removal fails;
        the killed container is marked for removal, so nothing ever starts it again, and the next command removes it
        before anything else (or fails)."""
        code, out, err = await run_cmd(["docker", "rm", "-f", cid], timeout=60)
        if code == 0 or container_not_found(f"{out}\n{err}", cid):
            if cid == self.container_id:
                self.container_id, self.name, self._retire = "", "", False
            return True, ""
        if cid == self.container_id:
            self._retire = True
        detail = ((err or out).strip()[-300:] or f"docker rm exit {code}") + "; "
        code, out, err = await run_cmd(["docker", "kill", cid], timeout=30)
        if code == 0:
            return True, ""
        try:
            info = await inspect_container(cid)
        except Exception:
            info = {}
        if info is None or (info.get("State") or {}).get("Status") in ("exited", "dead", "created"):
            return True, ""
        return False, detail + ((err or out).strip()[-300:] or f"docker kill exit {code}")

    def mark_recovered(self) -> None:
        """The run this sandbox serves was recovered after a daemon restart or crash: an earlier process may have left
        a container of the session running, so the next stop without a current container looks for it (#1118)."""
        self._sweep = True

    def mark_left_running(self) -> None:
        """Merge or Push found a container of this session still running that this process does not hold, for example
        after a failed stop and a daemon restart: the next stop removes it, and every other container that check
        finds, even when that run never touched the sandbox."""
        self.mark_recovered()
        self._sweep_running = True

    async def _remove_left_running(self) -> None:
        """Remove by full ID each container of the session that `running_session_containers` finds, except the
        current one."""
        for cid in await running_session_containers(self.session_id, self.install):
            if cid != self.container_id:
                await self._discard(cid)
        self._sweep_running = False

    async def stop(self, *, idle: bool = False) -> None:
        """Stop the current container by its ID (the idle stop and the end of a run). It is never started again: the
        next command removes it and creates a new one. With no current container, this install's containers of the
        session are found and removed by their full IDs instead, but only when the session could have left one: the
        run is recovered (`mark_recovered`, a new object after a daemon restart), or this object tried to create one
        that it no longer holds. So the end of a recovered run leaves nothing running, a failure there is logged, and
        a run that never touched the sandbox makes no Docker call (#1122), unless Merge or Push found a container of
        the session still running (`mark_left_running`): then the end of the next run removes it too. An `idle` stop
        never does, since the run's provider CLI and MCP containers may still be running."""
        self._cancel_idle_timer()
        if self.container_id:
            code, _, err = await run_cmd(["docker", "stop", "-t", "2", self.container_id], timeout=60)
            self.stop_failed = code != 0
            if self.stop_failed:
                log.warning("sandbox %s: docker stop failed (exit %s): %s", self.name or self.legacy_name, code,
                            err.strip()[-300:])
            if self._sweep_running and not idle:
                try:
                    await self._remove_left_running()
                except SandboxUnavailable as e:
                    log.warning("sandbox %s: could not remove a container left running: %s", self.legacy_name, e)
            return
        if not self._sweep:
            return
        try:
            for cid in await self._left_behind():
                await self._discard(cid)
            if self._sweep_running and not idle:
                await self._remove_left_running()
        except SandboxUnavailable as e:
            log.warning("sandbox %s: could not remove what an earlier process left: %s", self.legacy_name, e)
            return
        if not self.container_id and not self._attempts:    # nothing new began while the sweep ran
            self._sweep = False

    async def restart(self) -> None:
        """After a command the daemon lost track of (a recovered run): remove every container of this session by ID,
        ending that command and anything it left running, and its proxy network. Nothing starts a container again
        in place: the next command creates a new one, with the project setup and the recreation notice."""
        async with self._lock:
            await self._remove_all()

    async def _remove_all(self) -> None:
        self._found = False
        ids = [self.container_id] if self.container_id else []
        try:
            ids += [cid for cid in await self._left_behind() if cid not in ids]
        finally:
            for cid in ids:
                await self._discard(cid)
        self.container_id, self.name, self._retire, self._clients = "", "", False, []
        await remove_egress_network(self.cfg, self.session_id, self._owned)
        await self._settle_attempts()   # last: one not settled yet fails the call, after everything else is gone

    async def remove(self) -> None:
        """Remove the session's containers and its proxy network for good. A failure is logged, not raised: no command
        runs in a removed session's container, and the next creation checks everything again."""
        try:
            await self._remove_all()
        except SandboxUnavailable as e:
            log.warning("sandbox %s: removal not confirmed: %s", self.legacy_name, e)


NO_DOCKER = ("the shell sandbox is off in fake model mode: this test instance shares the Docker engine with the real "
             "harness, so it never creates containers (docs/ui-testing.md)")


def _no_docker() -> Exception:
    from .fileops import ToolError
    return ToolError(NO_DOCKER)


class NoDockerSandbox(Sandbox):
    """Fake model mode's sandbox (#588). The Docker engine, with its networks, cache volumes and session containers, is
    shared with the real harness, so a test instance never touches it: a shell command is a tool error, and stopping
    or removing the container is a no-op. The file tools don't use the sandbox and work as usual."""

    async def ensure_running(self) -> str:
        raise _no_docker()

    async def exec(self, command: str, timeout: int = 120, network: bool = False) -> tuple[int, str]:
        raise _no_docker()

    async def stop_if_idle(self) -> bool:
        return False

    def arm_idle_stop(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def restart(self) -> None:
        pass

    async def remove(self) -> None:
        pass
