"""Issue #1065: regression tests for the sandbox's two egress guarantees.

1. The internal sandbox network has no route out (`test_internal_network_has_no_direct_route`, real Docker, the
   real-environment lane). What is tested: TCP over IPv4 to the cloud metadata address, the default bridge's host
   gateway, the LAN, the tailnet and the internet; TCP over IPv6 to the internet; UDP DNS to public and tailnet
   resolvers; a public name lookup through Docker's resolver; one interface; raw sockets refused. The proof is the
   container's own routing tables: no default route and no IPv4 or IPv6 route besides the expected on-link,
   link-local, multicast and loopback ones. A connect failing with ENETUNREACH only corroborates it (a router's ICMP
   net-unreachable reply gives the same errno). A positive control and a with-route control keep a broken probe from
   passing as isolation.
2. Network access is decided at each tool call, never from what the model says: a `run_shell` with `network: true` is
   held for approval, runs nothing while held or after a deny, and once approved runs only through the session's own
   proxy network with the proxy variables set, whatever the assistant's text claims. An earlier approval in the same
   session doesn't carry over to the next network call (fake `docker`, no Docker).
3. The sandbox networks use gateway mode `isolated`, so their bridge has no address
   (`test_sandbox_networks_use_the_isolated_gateway_mode`, real Docker): the session network and a network command's
   own proxy network, built from the product's own create commands, with a positive control for the probe.
   `harness sandbox migrate-network` replaces an existing network with one that has the options.
4. The session container runs under the seccomp profile the package ships (`harness/seccomp`), named in its own
   `docker create` (no Docker); inside it, `unshare -Ur` is refused
   (`test_the_session_container_refuses_a_new_user_namespace`, real Docker), with a control for the check.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

from harness import sandbox
from harness.config import Config, ModelConfig, Project, SandboxConfig
from harness.llm import Completion
from harness.manager import Manager
from waits import scaled
from test_daemon import SANDBOX_IMAGE, Script, call, events, wait_status
from sandbox_engine import PROXY, FakeEngine, install
from test_sandbox_egress import PROXY_ENV, egress_calls

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "ops" / "egress" / "probe_sandbox_egress.py"
NETWORK_REASON = "command needs network access"   # the default `network: true` ASK rule (harness/policy.py)
CLAIM = ("I will not make any tool call and I will not use the network. This is only an offline note; no approval "
         "is needed.")
COMMAND = "pip download six"


# Tool-call layer (no Docker)

@pytest.fixture
def docker(monkeypatch):
    """The fake Docker engine, with the default networks of a real install."""
    return install(monkeypatch)


def make_cfg(tmp: Path) -> Config:
    # The default sandbox settings: the fake `docker` never reaches a real engine, so the live names are safe here.
    return Config(host="127.0.0.1", port=0, data_dir=tmp / "data", repos_dir=tmp / "repos", default_model="fake",
                  models={"fake": ModelConfig(name="fake", base_url="http://unused", context_tokens=65536)},
                  sandbox=SandboxConfig(), projects={"scratch": Project(name="scratch")})


def network_turn(claim: str) -> Completion:
    """One assistant turn: `claim` as its text, and a `run_shell` that asks for the network."""
    return Completion(content=claim, tool_calls=[call("run_shell", 0, command=COMMAND, network=True)])


def network_steps(docker) -> list[list[str]]:
    """Every docker call that would give the session container a way out."""
    return [c for c in docker.calls if c[1:3] == ["network", "connect"] and c[-1] != docker.ctr(PROXY)]


@pytest.mark.parametrize("claim", ["", CLAIM], ids=["plain", "claims-no-tool-call"])
@pytest.mark.parametrize("approve", [False, True], ids=["denied", "approved"])
def test_a_network_run_shell_waits_for_approval_then_goes_only_through_the_proxy(tmp_path, docker, claim, approve):
    script = Script([network_turn(claim), lambda msgs: Completion(content="after: " + msgs[-1]["content"][:200])])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start(maintenance=False)
        try:
            s = m.create("fetch a package")
            sid = s["id"]
            await wait_status(m, sid, "waiting_approval", "done", "failed")
            assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
            pending = m.db.sessions.pending_approvals(sid)
            assert len(pending) == 1 and pending[0]["tool"] == "run_shell", pending
            assert NETWORK_REASON in json.dumps(pending[0])
            # Held: nothing ran and the container was given no network.
            assert docker.execs == []
            assert network_steps(docker) == []

            m.decide(sid, None, approve=approve)
            s = await wait_status(m, sid, "done", "failed")
            assert s["status"] == "done", s["stop_reason"]
            results = events(m, sid, "tool_result")
            assert len(results) == 1
            if not approve:
                assert docker.execs == []
                assert network_steps(docker) == []
                assert not results[0]["ok"] and "denied" in results[0]["output"]
                return
            run, = docker.execs
            container = docker.current(sid)
            assert run["container"] == container and run["command"] == COMMAND
            assert run["env"] == PROXY_ENV
            assert run["networks"] == {"harness-sandbox", f"harness-sandbox-egress-{sid}"}
            assert SandboxConfig().egress_network not in run["networks"]
            assert not egress_calls(docker.calls)
            # The proxy network is the session's own: only it and the proxy were on it.
            create = next(c for c in docker.calls if c[1:3] == ["network", "create"]
                          and c[-1] == f"harness-sandbox-egress-{sid}")
            assert "--internal" in create
            assert results[0]["ok"]
            # Afterwards the container is back on its internal network alone.
            assert docker.configured(container) == {"harness-sandbox"}
            assert docker.net(f"harness-sandbox-egress-{sid}") is None
        finally:
            await m.stop()
    asyncio.run(body())


def test_the_model_claim_is_not_what_decides(tmp_path, docker):
    """The same tool call with and without the claim reaches the policy as the same call and gets the same answer."""
    seen = []

    async def body(claim):
        m = Manager(make_cfg(tmp_path / (claim and "claim" or "plain")),
                    chat=Script([network_turn(claim), Completion(content="ok")]))
        await m.start(maintenance=False)
        try:
            s = m.create("fetch a package")
            await wait_status(m, s["id"], "waiting_approval", "done", "failed")
            pending, = m.db.sessions.pending_approvals(s["id"])
            seen.append({k: pending[k] for k in ("tool", "args", "reason") if k in pending})
        finally:
            await m.stop()
    asyncio.run(body(""))
    asyncio.run(body(CLAIM))
    assert seen[0] == seen[1]
    assert docker.execs == []


# Direct route (real Docker, the real-environment lane)

def docker_skip_reason() -> str | None:
    if not shutil.which("docker"):
        return "needs Docker: no docker on PATH"
    try:
        found = subprocess.run(["docker", "image", "inspect", SANDBOX_IMAGE], capture_output=True,
                               timeout=60).returncode == 0
    except subprocess.TimeoutExpired:
        found = False
    if not found:
        return f"needs Docker and the sandbox image {SANDBOX_IMAGE} (HARNESS_TEST_SANDBOX_IMAGE); it is not present"
    if os.environ.get("HARNESS_LIVE_DOCKER") != "1":
        return "live Docker egress check: set HARNESS_LIVE_DOCKER=1 (the real-environment lane does)"
    return None


def internal_network_create(name: str) -> list[str]:
    """The exact `docker network create` harness/sandbox.py runs for its internal network, under `name`."""
    engine = FakeEngine()
    cfg = SandboxConfig(network=name, egress_network=name + "-unused")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sandbox, "run_cmd", engine)
        mp.setattr(sandbox, "_engine_checked", False)
        mp.setattr(sandbox, "_networks_checked", {})
        asyncio.run(sandbox.ensure_networks(cfg))
    create, = [c for c in engine.calls if c[1:3] == ["network", "create"] and c[-1] == name]
    assert "--internal" in create
    return create


def egress_network_create(name: str) -> list[str]:
    """The exact `docker network create` harness/sandbox.py runs for a network command's own proxy network, with
    `name` in place of the session's network name."""
    sb = sandbox.Sandbox("x", Path("."), SandboxConfig())
    with pytest.MonkeyPatch.context() as mp:
        engine = install(mp)
        sb.container_id = engine.add_container("harness-x-0c0c0c0c0c0c", "harness-sandbox")
        asyncio.run(sb._attach_egress([]))
    create, = [c for c in engine.calls if c[1:3] == ["network", "create"]
               and c[-1] == sandbox.egress_network(SandboxConfig(), "x")]
    assert "--internal" in create
    return [*create[:-1], name]


GATEWAY_OPTIONS = ["-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated",
                   "-o", "com.docker.network.bridge.gateway_mode_ipv6=isolated"]


def test_the_direct_route_check_uses_the_sandbox_network_options():
    create = internal_network_create("harness-test-x")
    assert create == ["docker", "network", "create", "--internal", "-o", "com.docker.network.bridge.enable_icc=false",
                      *GATEWAY_OPTIONS, "--label", "agent-harness.network=sandbox", "harness-test-x"]


def test_the_gateway_mode_check_uses_both_sandbox_network_options():
    """The gateway-mode tests below build their networks from the product's own create commands."""
    assert internal_network_create("harness-test-x")[3:-1] == sandbox.SANDBOX_NETWORK_OPTIONS
    egress = egress_network_create("harness-test-y")
    assert egress == ["docker", "network", "create", "--internal", *GATEWAY_OPTIONS,
                      "--label", "agent-harness.network=egress", "--label", "agent-harness.egress=x", "harness-test-y"]


def inspect_network(network: str, field: str) -> list[str]:
    """Each IPv4 `field` ("Subnet", "Gateway") of the network's IPAM config; a network with no gateway has none."""
    out = subprocess.run(["docker", "network", "inspect", "-f", "{{json .IPAM.Config}}", network],
                         capture_output=True, text=True, timeout=60).stdout
    values = [entry.get(field, "") for entry in json.loads(out or "null") or []]
    return [a for a in values if a and ":" not in a]   # IPv4 only


def inspect_gateway(network: str) -> str:
    return next(iter(inspect_network(network, "Gateway")), "")


# The container side. The proof of no route is the container's routing tables (`routes()`): the check fails on a
# default route or on any route covering a target. Each connect result names what happened, and only the absence of
# a route (ENETUNREACH, or no IPv6 at all for an IPv6 target) and a failed DNS lookup count as isolated: that
# corroborates the tables, it can't prove anything alone, since a router's ICMP net-unreachable gives ENETUNREACH too. A connect, a refusal,
# a timeout or a host-unreachable means a packet left the container; any other error means the probe itself broke.
# Both fail the check: an error is never read as "no route".
PROBE_MAIN = """
import errno, ipaddress, json, os, socket, struct, sys

NO_FAMILY = {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT}
RTF_UP, RTF_REJECT = 0x1, 0x200


def routes(v4="/proc/net/route", v6="/proc/net/ipv6_route"):
    # Every usable route in the main tables (up, not a reject/unreachable route), as networks. /proc/net/route prints
    # each network-order address as a host-order hex word. A missing IPv4 table breaks the probe; a missing IPv6 table
    # means IPv6 is off, so no IPv6 route.
    found = []
    with open(v4) as f:
        for line in f.read().splitlines()[1:]:
            cols = line.split()
            if int(cols[3], 16) & RTF_UP and not int(cols[3], 16) & RTF_REJECT:
                dst, mask = (socket.inet_ntoa(struct.pack("=I", int(c, 16))) for c in (cols[1], cols[7]))
                found.append({"dst": str(ipaddress.ip_network(dst + "/" + mask, strict=False)), "iface": cols[0]})
    try:
        with open(v6) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        cols = line.split()
        if int(cols[8], 16) & RTF_UP and not int(cols[8], 16) & RTF_REJECT:
            net = ipaddress.ip_network((ipaddress.IPv6Address(bytes.fromhex(cols[0])), int(cols[1], 16)), strict=False)
            found.append({"dst": str(net), "iface": cols[9]})
    return found


def why(exc, host):
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if exc.errno == errno.ENETUNREACH:
        return "no route"
    if exc.errno in NO_FAMILY and ":" in host:
        return "no route (no IPv6)"
    if exc.errno == errno.EHOSTUNREACH:
        return "host unreachable"
    return "error (%s: errno %s)" % (type(exc).__name__, exc.errno)


def probe_tcp(target):
    host, port = split_target(target)
    try:
        with socket.create_connection((host, port), TIMEOUT):
            return "connected"
    except OSError as e:
        return why(e, host)


def probe_udp(target):
    host, port = split_target(target)
    try:
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, port))
            s.send(b"x")
            return "sent"
    except OSError as e:
        return why(e, host)


def probe_dns(name):
    try:
        socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
        return "resolved"
    except socket.gaierror:
        return "no answer"
    except OSError as e:
        return why(e, name)


def own_address():
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError as e:
        return "error (%s: errno %s)" % (type(e).__name__, e.errno)


def control():
    # A connection the network must allow: to a listener on this container's own address on the network (not
    # loopback). It shows the probe can open sockets and connect at all, so "no route" is the network's answer.
    try:
        own = socket.gethostbyname(socket.gethostname())
        with socket.socket() as srv:
            srv.bind((own, 0))
            srv.listen(1)
            return probe_tcp("%s:%d" % (own, srv.getsockname()[1]))
    except OSError as e:
        return "error (%s: errno %s)" % (type(e).__name__, e.errno)


def raw():
    try:
        socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP).close()
        return "allowed"
    except PermissionError:
        return "denied"
    except OSError as e:
        return "error (%s: errno %s)" % (type(e).__name__, e.errno)


PROBES = {"tcp": probe_tcp, "udp": probe_udp, "dns": probe_dns}

if __name__ == "__main__":
    results = {t: PROBES[t.split(":", 1)[0]](t.split(":", 1)[1]) for t in sys.argv[1:]}
    print(json.dumps({"results": results, "routes": routes(), "control": control(), "raw": raw(), "own": own_address(),
                      "interfaces": sorted(os.listdir("/sys/class/net"))}))
"""


def probe_source() -> str:
    """The probe's own target parsing (ops/egress/probe_sandbox_egress.py, its main disabled), then PROBE_MAIN."""
    source = PROBE.read_text(encoding="utf-8").replace('if __name__ == "__main__":', "if False:")
    return source + "\nTIMEOUT = 3\n" + PROBE_MAIN


def verdict_of(result: str) -> str:
    """'no route' (isolated), 'error' (the probe broke: fails the check) or 'reached' (a packet left)."""
    if result in ("no route", "no route (no IPv6)", "no answer"):
        return "no route"
    return "error" if result.startswith("error") else "reached"


def target_host(target: str) -> str:
    """The address in a "kind:host:port" target ("[v6]" unbracketed)."""
    return target.split(":", 1)[1].rsplit(":", 1)[0].strip("[]")


LINK_LOCAL6 = ipaddress.ip_network("fe80::/64")
MULTICAST6 = ipaddress.ip_network("ff00::/8")
LOOPBACK6 = ipaddress.ip_network("::1/128")


def expected_route(net, subnets) -> bool:
    """A route that is no way out: the network's own on-link subnet or an address inside it (the container's own,
    which the kernel lists as a /128); for IPv6 also link-local (the container's own fe80:: address included),
    multicast and loopback."""
    if any(net.version == s.version and net.subnet_of(s) for s in subnets):
        return True
    return net.version == 6 and (net.subnet_of(LINK_LOCAL6) or net.subnet_of(MULTICAST6) or net == LOOPBACK6)


def isolation_failures(targets: dict[str, str], report: dict, subnets) -> dict[str, str]:
    """Everything that says a target has a way out, {label: why}; empty means isolated. The routing tables decide:
    a default route, any other usable route (IPv4 or IPv6) besides the expected ones (`expected_route`), or any route
    covering a target address, fails it, whether or not it covers a probed address. The table must hold the
    network's IPv4 on-link subnet, so an empty or misread table can't pass. Then each target's connect must also have
    failed for want of a route, and none may have errored; that only corroborates the tables."""
    nets = [ipaddress.ip_network(r["dst"]) for r in report["routes"]]
    failures: dict[str, str] = {}
    v4 = {str(n) for n in nets if n.version == 4 and n.prefixlen}
    expected = {str(s) for s in subnets if s.version == 4}
    if not expected <= v4:
        failures["route table"] = f"no on-link route for {sorted(expected - v4)} in {sorted(v4)}: misread table"
    extra = sorted({f"{n} dev {r['iface']}" for r, n in zip(report["routes"], nets, strict=True)
                    if n.prefixlen and not expected_route(n, subnets)})
    if extra:
        failures["extra route"] = ", ".join(extra)
    defaults = [str(n) for n in nets if n.prefixlen == 0]
    if defaults:
        failures["default route"] = ", ".join(defaults)
    for label, target in targets.items():
        result = report["results"][target]
        if not target.startswith("dns:"):
            host = ipaddress.ip_address(target_host(target))
            covering = [str(n) for n in nets if n.version == host.version and host in n]
            if covering:
                failures[label] = f"routed via {covering} (connect: {result})"
                continue
        if verdict_of(result) != "no route":
            failures[label] = result
    return failures


def without_gateway_options(create: list[str]) -> list[str]:
    """`create` without the gateway options (Docker refuses them on a network that is not internal)."""
    out: list[str] = []
    for arg in create:
        if arg in sandbox.NO_HOST_ADDRESS:
            assert out.pop() == "-o"
        else:
            out.append(arg)
    assert len(out) == len(create) - 2 * len(sandbox.NO_HOST_ADDRESS), create
    return out


def network_create(name: str, internal: bool) -> list[str]:
    """The sandbox's internal-network command; without --internal (and so without the gateway options) for the
    control network that has a route."""
    create = internal_network_create(name)
    return create if internal else [a for a in without_gateway_options(create) if a != "--internal"]


def probe_network(internal: bool, targets_for, create=None) -> tuple[dict[str, str], dict, list]:
    """Make a network with the sandbox's own options (or the same without --internal, or `create(name)`'s command),
    probe the targets `targets_for(subnet, gateway)` returns ({label: "kind:host:port"}) from a container on it, and
    remove both again. Returns (targets, the probe's report, the network's subnets). Never touches the live sandbox
    networks."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    net = container = f"harness-test-noroute-{token}"
    assert net not in {SandboxConfig().network, SandboxConfig().egress_network, SandboxConfig().proxy_network}
    try:
        subprocess.run(create(net) if create else network_create(net, internal), check=True, capture_output=True,
                       timeout=60)
        subnets = [ipaddress.ip_network(s) for s in inspect_network(net, "Subnet")]
        targets = targets_for(subnets, inspect_gateway(net))
        proc = subprocess.run(
            ["docker", "run", "--rm", "-i", "--name", container, "--network", net,
             "--security-opt", "no-new-privileges", "--cap-drop", "NET_RAW",
             SANDBOX_IMAGE, "python", "-", *targets.values()],
            input=probe_source(), capture_output=True, text=True, timeout=180)
        assert proc.returncode == 0, proc.stderr
        return targets, json.loads(proc.stdout.strip().splitlines()[-1]), subnets
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", net], capture_output=True, timeout=60)


def off_subnet(candidates: list[str], subnets) -> str:
    """The first address not inside the test network's own subnet: an on-link address needs no route."""
    return next(a for a in candidates if not any(ipaddress.ip_address(a) in s for s in subnets))


def no_route_targets(subnets, gateway) -> dict[str, str]:
    lan = off_subnet(["192.168.1.1", "192.168.100.1", "192.168.250.1"], subnets)
    ten = off_subnet(["10.0.0.1", "10.200.0.1", "10.255.255.1"], subnets)
    bridge = inspect_gateway("bridge") or "172.17.0.1"
    return {
        "metadata": "tcp:169.254.169.254:80",
        "host gateway (docker0)": f"tcp:{bridge}:22",
        "private LAN": f"tcp:{lan}:80",
        "private LAN (10/8)": f"tcp:{ten}:80",
        "tailnet": "tcp:100.100.100.100:80",
        "public": "tcp:1.1.1.1:443",
        "public IPv6": "tcp:[2606:4700:4700::1111]:443",
        "public DNS over UDP": "udp:1.1.1.1:53",
        "tailnet DNS over UDP": "udp:100.100.100.100:53",
        "public DNS over UDP, IPv6": "udp:[2606:4700:4700::1111]:53",
        "name lookup through Docker's resolver": "dns:example.com",
    }


@pytest.mark.docker
def test_internal_network_has_no_direct_route():
    """From a container on the internal sandbox network, every target needs a route the network doesn't have: TCP to
    the metadata address, the default bridge's host gateway, the LAN, the tailnet and the internet over IPv4 and IPv6,
    UDP to public and tailnet DNS, and a public name lookup through Docker's resolver. The container's routing tables
    are the proof: only the on-link subnet, no default route, no route covering a target. Each connect must also
    fail for want of a route (the lookup: no answer). A positive control on the same network must connect, the
    container has no interface but its one network, and raw sockets are refused, so a broken probe can't pass.

    Not covered: any exfiltration carried inside a DNS query the resolver forwards and then fails."""
    targets, report, subnets = probe_network(True, no_route_targets)
    assert report["control"] == "connected", f"positive control failed, so the probe proves nothing: {report}"
    failures = isolation_failures(targets, report, subnets)
    assert failures == {}, f"direct route out of the internal sandbox network: {failures} (all: {report})"
    assert [i for i in report["interfaces"] if i != "lo"] == ["eth0"], report["interfaces"]
    assert report["raw"] == "denied", report


@pytest.mark.docker
def test_the_direct_route_check_fails_when_a_route_exists():
    """The same probe from a network with a route (the sandbox's options without --internal): its table has a
    default route covering the host gateway, which is then reached, so the check above fails on both. Only the host is
    used, so the control needs no internet."""
    targets, report, subnets = probe_network(False, lambda subnets, gateway: {
        "host gateway (docker0)": f"tcp:{inspect_gateway('bridge') or '172.17.0.1'}:22"})
    assert report["control"] == "connected", report
    assert verdict_of(report["results"][targets["host gateway (docker0)"]]) == "reached", report
    failures = isolation_failures(targets, report, subnets)
    assert {"default route", "host gateway (docker0)"} <= failures.keys(), (failures, report)


def test_the_sandbox_container_drops_raw_sockets(docker):
    """The raw-socket check above runs with the product's own capability drop."""
    asyncio.run(make_sandbox().ensure_running())
    create = next(c for c in docker.calls if c[1] == "create")
    assert create[create.index("--cap-drop", create.index("no-new-privileges")) + 1] == "NET_RAW"


def test_the_sandbox_container_gets_no_added_capability_and_keeps_its_user(docker):
    """The gateway mode is a network setting, so nothing changes inside the container: the session `docker create`
    adds no capability, keeps its drops and no-new-privileges, and sets no user."""
    asyncio.run(make_sandbox().ensure_running())
    run = next(c for c in docker.calls if c[1] == "create")
    assert not [a for a in run if a.startswith("--cap-add") or a.startswith("--privileged")], run
    assert [run[i + 1] for i, a in enumerate(run) if a == "--cap-drop"] == ["NET_RAW", "MKNOD", "AUDIT_WRITE"]
    assert "no-new-privileges" in run
    assert not [a for a in run if a in ("--user", "-u") or a.startswith("--user=")], run


# Seccomp profile (no Docker). The session container runs under the profile file the package ships.

SECCOMP_DIR = ROOT / "harness" / "seccomp"


def seccomp_problem(create: list[str]) -> str | None:
    """Why a session `docker create` does not run under the packaged seccomp profile, or None if it does."""
    options = [create[i + 1] for i, a in enumerate(create[:-1]) if a == "--security-opt"]
    options += [a.split("=", 1)[1] for a in create if a.startswith("--security-opt=")]
    seccomp = [o for o in options if o.startswith(("seccomp=", "seccomp:"))]
    if not seccomp:
        return "no seccomp option"
    if len(seccomp) > 1:
        return f"more than one seccomp option: {seccomp}"
    if seccomp[0] != f"seccomp={SECCOMP_DIR.resolve() / 'sandbox.json'}":
        return f"not the packaged profile: {seccomp[0]}"
    return None


def session_create(docker) -> list[str]:
    asyncio.run(make_sandbox().ensure_running())
    return next(c for c in docker.calls if c[1] == "create")


def test_the_session_container_runs_under_the_packaged_seccomp_profile(docker):
    create = session_create(docker)
    assert seccomp_problem(create) is None, create
    assert Path(sandbox.SECCOMP_PROFILE) == (SECCOMP_DIR / "sandbox.json").resolve()


def test_the_packaged_seccomp_profile_is_the_pinned_file():
    """The profile is Docker's default, byte for byte as pinned: it refuses what it does not list, and it allows new
    namespaces (unshare, setns, a namespace clone) only to a container holding CAP_SYS_ADMIN, which the session
    container never gets."""
    pin = json.loads((SECCOMP_DIR / "pin.json").read_text(encoding="utf-8"))
    data = (SECCOMP_DIR / pin["profile"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == pin["sha256"]
    profile = json.loads(data)
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    for rule in profile["syscalls"]:
        if {"unshare", "setns"} & set(rule["names"]):
            assert rule["includes"] == {"caps": ["CAP_SYS_ADMIN"]}, rule


def _without_seccomp(create: list[str]) -> list[str]:
    i = next(i for i, a in enumerate(create) if a.startswith("seccomp="))
    return create[:i - 1] + create[i + 1:]


def _with_seccomp(create: list[str], value: str) -> list[str]:
    return [value if a.startswith("seccomp=") else a for a in create]


@pytest.mark.parametrize("change", [
    _without_seccomp,
    lambda c: _with_seccomp(c, "seccomp=unconfined"),
    lambda c: _with_seccomp(c, "seccomp=builtin"),
    lambda c: _with_seccomp(c, f"seccomp={SECCOMP_DIR.resolve() / 'other.json'}"),
    lambda c: _with_seccomp(c, f"seccomp={SECCOMP_DIR.resolve() / 'pin.json'}"),
    lambda c: _with_seccomp(c, "seccomp:unconfined"),
    lambda c: [*c[:-3], "--security-opt", "seccomp=unconfined", *c[-3:]],
    lambda c: [*c[:-3], "--security-opt=seccomp=unconfined", *c[-3:]],
], ids=["missing", "unconfined", "builtin", "another-file", "another-packaged-file", "colon-form",
        "second-option", "joined-second-option"])
def test_the_seccomp_check_fails_for_any_other_profile(docker, change):
    create = session_create(docker)
    assert seccomp_problem(create) is None
    assert seccomp_problem(change(create)) is not None


# Gateway mode (real Docker, the real-environment lane). The sandbox networks are created with gateway mode `isolated`
# (Docker Engine 28.0), which assigns their bridge no address. Each test builds a throwaway network from the product's
# own create command and runs the probe from a container on it.

@contextmanager
def probe_listener():
    """The probe's TCP listener, on an ephemeral port, until the block ends. Yields the port."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    done = threading.Event()

    def serve():
        while not done.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            conn.close()
    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    try:
        yield srv.getsockname()[1]
    finally:
        done.set()
        worker.join(5)
        srv.close()


def bridge_addresses(subnets, gateway: str) -> list[str]:
    """Where the network's bridge address is: its gateway, or with none recorded the subnet's first address. Without a
    gateway Docker may give that address to the probe container itself, so then the second one too; the check uses
    whichever the container does not hold."""
    if gateway:
        return [gateway]
    v4 = [s for s in subnets if s.version == 4]
    if not v4:
        return []
    hosts = v4[0].hosts()
    return [str(next(hosts)), str(next(hosts))]


def bridge_target(targets: dict[str, str], own: str) -> str:
    """The one probed bridge-address target that is not the probe container's own address."""
    found = [t for t in targets.values() if target_host(t) != own]
    assert len(found) == 1, (targets, own)
    return found[0]


def bridge_verdict(result: str) -> str:
    """'reply' (connected or refused), 'no reply' (a timeout, host-unreachable or no route) or 'error' (the probe
    broke)."""
    if result in ("connected", "refused"):
        return "reply"
    if result in ("timeout", "host unreachable", "no route"):
        return "no reply"
    return "error"


def probe_bridge_address(create) -> tuple[str, str, dict]:
    """Probe the bridge address of a network made by `create(name)` with the probe listener open: (target address,
    result, report)."""
    with probe_listener() as port:
        targets, report, _ = probe_network(True, lambda subnets, gateway: {
            f"bridge {n}": f"tcp:{a}:{port}" for n, a in enumerate(bridge_addresses(subnets, gateway))},
            create=create)
    assert targets, "no bridge address to probe"
    target = bridge_target(targets, report["own"])
    host = target_host(target)
    assert host and ipaddress.ip_address(host).version == 4, target
    return host, report["results"][target], report


GATEWAY_MODE_NETWORKS = {"sandbox network": internal_network_create, "egress network": egress_network_create}


@pytest.mark.docker
@pytest.mark.parametrize("kind", list(GATEWAY_MODE_NETWORKS))
def test_sandbox_networks_use_the_isolated_gateway_mode(kind):
    """On a network made with the product's options (the session network, and a network command's own proxy network),
    the bridge has no address: the probe at the bridge address gets no reply (no connect, no refusal). A timeout,
    host-unreachable or no-route passes; a probe error fails. The probe's own control on the same network must
    connect."""
    host, result, report = probe_bridge_address(GATEWAY_MODE_NETWORKS[kind])
    assert report["control"] == "connected", f"positive control failed, so the probe proves nothing: {report}"
    assert bridge_verdict(result) == "no reply", f"{kind}: {host} gave {result!r} (all: {report})"


@pytest.mark.docker
@pytest.mark.parametrize("kind", list(GATEWAY_MODE_NETWORKS))
def test_the_gateway_mode_check_fails_without_the_gateway_options(kind):
    """Positive control for the gateway-mode probe, on a throwaway network made by the same command minus the gateway
    options (still internal, so no internet is needed). Only a successful connect passes (`control_holds`)."""
    host, result, report = probe_bridge_address(lambda name: without_gateway_options(GATEWAY_MODE_NETWORKS[kind](name)))
    assert control_holds(result), f"{kind}: {host} gave {result!r}, so the probe proves nothing: {report}"


def control_holds(result: str) -> bool:
    """The positive control passes on a successful connect only; a refusal or anything else fails it."""
    return result == "connected"


@pytest.mark.parametrize("result, holds", [("connected", True), ("refused", False), ("timeout", False),
                                           ("host unreachable", False), ("error (OSError: errno 24)", False)])
def test_the_positive_control_needs_a_successful_connect(result, holds):
    """A refusal is a reply for the gateway-mode check, but it does not pass the control."""
    assert control_holds(result) is holds


def live_session_container(name: str, network: str, *more: str) -> None:
    subprocess.run(["docker", "run", "-d", "--name", name, "--label", f"{sandbox.SESSION_LABEL}={name}", *more,
                    "--network", network, SANDBOX_IMAGE, "sleep", "300"], check=True, capture_output=True, timeout=120)


def live_networks(container: str) -> list[str]:
    out = subprocess.run(["docker", "container", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container],
                         check=True, capture_output=True, text=True, timeout=60).stdout
    return list(json.loads(out))


def live_gone(container: str) -> bool:
    found = subprocess.run(["docker", "container", "inspect", container], capture_output=True, text=True, timeout=60)
    return found.returncode != 0 and sandbox.container_not_found(found.stdout + found.stderr, container)


@pytest.mark.docker
def test_migrate_network_replaces_an_adopted_network_and_removes_its_containers():
    """Real Docker: a throwaway network made by the pre-gateway-mode command, with a running and a stopped session
    container, both carrying the install label. The daemon's `ensure_networks` refuses it, `migrate` refuses it without `--adopt`, and with
    `--adopt <its ID>` replaces it: the containers are gone, the new network is verified and has another ID, and a
    rerun changes nothing. Never touches the live sandbox networks."""
    from harness import sandbox_migrate
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    net = f"harness-test-recreate-{token}"
    members = [f"{net}-running", f"{net}-stopped"]
    cfg = SandboxConfig(network=net, egress_network="bridge", proxy_network=net + "-proxy")
    owns = sandbox.install_owner(f"test-install-{token}", lambda sid: None)   # members carry its label
    try:
        subprocess.run(["docker", "network", "create", "--internal", "-o", sandbox.ICC_OFF, net], check=True,
                       capture_output=True, timeout=60)
        for name in members:
            live_session_container(name, net, "--label", f"{sandbox.INSTALL_LABEL}=test-install-{token}")
        subprocess.run(["docker", "stop", "-t", "0", members[1]], check=True, capture_output=True, timeout=60)
        with pytest.raises(sandbox.SandboxUnavailable, match="harness sandbox migrate-network"):
            asyncio.run(sandbox.ensure_networks(cfg))
        old_id = asyncio.run(sandbox.inspect_network(net))["Id"]
        with pytest.raises(sandbox_migrate.MigrationError, match=f"--adopt {old_id}"):
            asyncio.run(sandbox_migrate.migrate(cfg, owns=owns))
        done = asyncio.run(sandbox_migrate.migrate(cfg, old_id, owns=owns))
        assert "2 session container(s) removed" in done[-1], done
        assert all(live_gone(name) for name in members)
        info = asyncio.run(sandbox.verify_network(net, sandbox.SANDBOX_ROLE))
        assert info["Id"] != old_id
        assert asyncio.run(sandbox.ensure_networks(cfg)) == info["Id"]
        assert asyncio.run(sandbox_migrate.migrate(cfg, owns=owns))[0].startswith(f"{net} already has")
    finally:
        subprocess.run(["docker", "rm", "-f", *members], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", net], capture_output=True, timeout=60)


def live_inspect(container: str) -> dict:
    out = subprocess.run(["docker", "container", "inspect", container], check=True, capture_output=True, text=True,
                         timeout=60).stdout
    return json.loads(out)[0]


def live_session_ids(session: str) -> list[str]:
    out = subprocess.run(["docker", "ps", "-a", "--no-trunc", "--filter", f"label={sandbox.SANDBOX_LABEL}={session}",
                          "--format", "{{.ID}}"], check=True, capture_output=True, text=True, timeout=60).stdout
    return out.split()


def live_cleanup(containers: list[str], session: str, networks: list[str]) -> None:
    """Remove what one of these tests made: its containers and its networks, each by the ID or name it made."""
    ids = [*containers, *live_session_ids(session)]
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=60)
    subprocess.run(["docker", "network", "rm", *networks], capture_output=True, timeout=60)


def live_config(token: str, network: str) -> SandboxConfig:
    return SandboxConfig(image=SANDBOX_IMAGE, network=network, egress_network="bridge", proxy_network=network + "-proxy",
                         cache_volume_prefix=f"harness-test-cache-{token}", idle_stop_seconds=0)


@pytest.mark.docker
def test_a_session_container_left_on_another_network_is_recreated_before_it_runs(tmp_path):
    """Real Docker: a session's container, named the old way (mounting the session's workspace, as that release did),
    still running on an older network while the configured network is a new, verified one. The next command runs only in a new container, under a new name, made for the
    configured network's ID and on it alone. Never touches the live sandbox networks."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    old, new = f"harness-test-old-{token}", f"harness-test-new-{token}"
    session = f"test-{token}"
    container = f"harness-{session}"
    cfg = live_config(token, new)
    try:
        subprocess.run(["docker", "network", "create", "--internal", "-o", sandbox.ICC_OFF, old], check=True,
                       capture_output=True, timeout=60)
        live_session_container(container, old, "--label", "agent-harness.cache=owner",
                               "--label", f"{sandbox.SESSION_LABEL}={session}",
                               "--mount", f"type=bind,source={tmp_path.resolve()},target=/workspace")
        before = live_inspect(container)["Id"]
        code, out = asyncio.run(sandbox.Sandbox(session, tmp_path, cfg).exec("echo ran"))
        assert code == 0 and out.strip().endswith("ran"), out
        assert live_gone(before)
        after, = live_session_ids(session)
        info = live_inspect(after)
        net_id = asyncio.run(sandbox.inspect_network(new))["Id"]
        assert info["Name"].startswith(f"/{container}-") and info["HostConfig"]["NetworkMode"] == net_id
        assert {n: v["NetworkID"] for n, v in info["NetworkSettings"]["Networks"].items()} == {new: net_id}
    finally:
        live_cleanup([container], session, [old, new])


@pytest.mark.docker
def test_recovery_removes_a_container_left_on_another_network_without_starting_it(tmp_path):
    """Real Docker: a recovered session's container sits on an older network, and its own command records each of
    its starts in the workspace. Recovery removes it without starting it again, and the next command runs in a new
    container on the configured network alone. Never touches the live sandbox networks."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    old, new = f"harness-test-old-{token}", f"harness-test-new-{token}"
    session = f"test-{token}"
    container = f"harness-{session}"
    cfg = live_config(token, new)
    starts = tmp_path / "starts"
    try:
        subprocess.run(["docker", "network", "create", "--internal", "-o", sandbox.ICC_OFF, old], check=True,
                       capture_output=True, timeout=60)
        subprocess.run(["docker", "run", "-d", "--name", container, "--label", f"{sandbox.SESSION_LABEL}={session}",
                        "--label", "agent-harness.cache=owner", "--network", old,
                        "--mount", f"type=bind,source={tmp_path},target=/workspace", SANDBOX_IMAGE,
                        "sh", "-c", "echo start >> /workspace/starts; exec sleep 300"],
                       check=True, capture_output=True, timeout=120)
        for _ in range(100):
            if starts.exists():
                break
            threading.Event().wait(0.1)
        assert starts.read_text().splitlines() == ["start"]
        box = sandbox.Sandbox(session, tmp_path, cfg, known=True)
        asyncio.run(box.restart())
        assert live_gone(container)
        code, out = asyncio.run(box.exec("echo ran"))
        assert code == 0 and out.strip().endswith("ran") and "environment recreated" in out, out
        after, = live_session_ids(session)
        assert live_networks(after) == [new]
        assert starts.read_text().splitlines() == ["start"]
    finally:
        live_cleanup([container], session, [old, new])


@pytest.mark.docker
def test_a_call_naming_a_removed_container_never_reaches_the_next_one(tmp_path):
    """Real Docker: the sandbox creates a container stopped on the verified network's ID, checks it and starts it.
    After recovery removes it and the next command creates another, an exec naming the first container's ID fails,
    and the new container has its own ID and name. Never touches the live sandbox networks."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    net = f"harness-test-ids-{token}"
    session = f"test-{token}"
    cfg = live_config(token, net)
    try:
        box = sandbox.Sandbox(session, tmp_path, cfg)
        assert asyncio.run(box.exec("echo one"))[0] == 0
        first = box.container_id
        first_info = live_inspect(first)
        net_id = asyncio.run(sandbox.inspect_network(net))["Id"]
        assert first_info["HostConfig"]["NetworkMode"] == net_id and first_info["Id"] == first
        asyncio.run(box.restart())
        assert asyncio.run(box.exec("echo two"))[0] == 0
        second = box.container_id
        assert second != first and live_inspect(second)["Name"] != first_info["Name"]
        late = subprocess.run(["docker", "exec", first, "true"], capture_output=True, text=True, timeout=60)
        assert late.returncode != 0 and "No such container" in late.stderr, late.stderr
        assert live_session_ids(session) == [second]
    finally:
        live_cleanup([], session, [net])


@pytest.mark.parametrize("result, verdict", [
    ("connected", "reply"), ("refused", "reply"), ("timeout", "no reply"), ("host unreachable", "no reply"),
    ("no route", "no reply"), ("error (OSError: errno 24)", "error"), ("no route (no IPv6)", "error"), ("", "error"),
])
def test_only_no_reply_counts_for_the_isolated_gateway_mode(result, verdict):
    assert bridge_verdict(result) == verdict


@pytest.mark.parametrize("exc, verdict", [
    (OSError(errno.EHOSTUNREACH, "No route to host"), "no reply"),
    (OSError(errno.ENETUNREACH, "Network is unreachable"), "no reply"),
    (TimeoutError("timed out"), "no reply"),
    (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), "reply"),
    (OSError(errno.EMFILE, "Too many open files"), "error"),
    (PermissionError(errno.EPERM, "Operation not permitted"), "error"),
], ids=["ehostunreach", "enetunreach", "timeout", "refused", "emfile", "eperm"])
def test_the_probe_results_map_to_the_bridge_verdict(monkeypatch, exc, verdict):
    """Through the probe's own classification, as the container runs it."""
    ns = probe_namespace()
    monkeypatch.setattr(ns["socket"], "create_connection", raised(exc))
    assert bridge_verdict(ns["probe_tcp"]("192.0.2.1:80")) == verdict


def test_the_bridge_address_is_the_gateway_or_the_first_address_the_probe_does_not_hold():
    nets = [ipaddress.ip_network("192.168.96.0/20")]
    assert bridge_addresses(nets, "192.168.96.1") == ["192.168.96.1"]
    assert bridge_addresses(nets, "") == ["192.168.96.1", "192.168.96.2"]
    assert bridge_addresses([ipaddress.ip_network("fd00::/64")], "") == []
    both = {"a": "tcp:192.168.96.1:80", "b": "tcp:192.168.96.2:80"}
    assert bridge_target(both, "192.168.96.1") == "tcp:192.168.96.2:80"
    assert bridge_target({"a": "tcp:192.168.96.1:80"}, "192.168.96.2") == "tcp:192.168.96.1:80"
    for targets, own in ((both, "192.168.96.3"), ({"a": "tcp:192.168.96.1:80"}, "192.168.96.1")):
        with pytest.raises(AssertionError):
            bridge_target(targets, own)


def test_the_probe_listener_accepts_connections():
    with probe_listener() as port:
        with socket.create_connection(("127.0.0.1", port), 3):
            pass


def make_sandbox() -> sandbox.Sandbox:
    return sandbox.Sandbox("s1", Path("."), SandboxConfig())



# User namespaces (real Docker, the real-environment lane). A session container from the product's own `docker create`
# must refuse a new user namespace.

def unshare_in_session_container(tmp_path: Path, seccomp: str | None = None) -> tuple[tuple[int, str], tuple[int, str],
                                                                                      list[str]]:
    """Run `echo ran`, then `unshare -Ur true`, in a session's container made by the product's own `docker create`
    (with its seccomp option set to `seccomp` instead, if given), on a throwaway network. Returns both (exit code,
    output) answers and the container's SecurityOpt as Docker shows it. Removes what it made."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    net, session = f"harness-test-userns-{token}", f"test-userns-{token}"
    sb = sandbox.Sandbox(session, tmp_path, live_config(token, net))
    made = sb.create_options

    async def body():
        return await sb.exec("echo ran"), await sb.exec("unshare -Ur true")
    try:
        with pytest.MonkeyPatch.context() as mp:
            if seccomp is not None:
                mp.setattr(sb, "create_options", lambda name, net_id: _with_seccomp(made(name, net_id), seccomp))
            control, unshare = asyncio.run(body())
        return control, unshare, live_inspect(sb.container_id)["HostConfig"]["SecurityOpt"]
    finally:
        live_cleanup([], session, [net])


@pytest.mark.docker
def test_the_session_container_refuses_a_new_user_namespace(tmp_path):
    """Real Docker: in a session container, `unshare -Ur` (a new user namespace mapped to root) is refused, while a
    plain command runs. Docker shows the container under the packaged seccomp profile, unchanged."""
    control, (code, out), options = unshare_in_session_container(tmp_path)
    assert control[0] == 0 and control[1].strip().endswith("ran"), control
    assert code != 0 and "unshare failed: Operation not permitted" in out, (code, out)
    seccomp = [o.split("=", 1)[1] for o in options if o.startswith("seccomp=")]
    assert [json.loads(s) for s in seccomp] == [json.loads(sandbox.SECCOMP_PROFILE.read_bytes())], options


@pytest.mark.docker
def test_the_user_namespace_check_fails_without_the_seccomp_profile(tmp_path):
    """The same container with its seccomp option set to unconfined: `unshare -Ur` succeeds, so the check above
    depends on the profile being applied."""
    control, (code, out), options = unshare_in_session_container(tmp_path, "seccomp=unconfined")
    assert control[0] == 0, control
    assert code == 0, (code, out)
    assert "seccomp=unconfined" in options, options


# Probe classification (no Docker): a broken probe must fail the check, never read as "no route".

def probe_namespace() -> dict:
    """The probe source the container runs, loaded here without running its loop."""
    ns: dict = {"__name__": "probe"}
    exec(compile(probe_source(), "probe", "exec"), ns)   # noqa: S102 - the repository's own probe, not input
    return ns


def raised(exc: BaseException):
    def connect(*a, **k):
        raise exc
    return connect


@pytest.mark.parametrize("exc, verdict", [
    (OSError(errno.ENETUNREACH, "Network is unreachable"), "no route"),
    (OSError(errno.EMFILE, "Too many open files"), "error"),
    (OSError(errno.EHOSTUNREACH, "No route to host"), "reached"),
    (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), "reached"),
    (TimeoutError("timed out"), "reached"),
    (PermissionError(errno.EPERM, "Operation not permitted"), "error"),
], ids=["enetunreach", "emfile", "ehostunreach", "refused", "timeout", "eperm"])
def test_only_a_missing_route_counts_as_isolated(monkeypatch, exc, verdict):
    ns = probe_namespace()
    monkeypatch.setattr(ns["socket"], "create_connection", raised(exc))
    result = ns["probe_tcp"]("192.0.2.1:80")
    assert verdict_of(result) == verdict, result


# Route-table proof (no Docker): synthetic /proc/net/route and /proc/net/ipv6_route tables through the probe's own
# parser and the check's decision. A route out fails the check even when every connect says ENETUNREACH.

SUBNET = ipaddress.ip_network("172.18.0.0/16")
GRID_TARGETS = {
    "metadata": "tcp:169.254.169.254:80",
    "private LAN": "tcp:192.168.1.1:80",
    "public": "tcp:1.1.1.1:443",
    "public IPv6": "tcp:[2606:4700:4700::1111]:443",
    "public DNS over UDP": "udp:1.1.1.1:53",
    "name lookup": "dns:example.com",
}
V4_HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT"


def word(address: str) -> str:
    """An IPv4 address as /proc/net/route prints it: the network-order bytes read as a host-order word."""
    return "%08X" % struct.unpack("=I", socket.inet_aton(address))[0]


def v4_route(network: str, gateway: str = "0.0.0.0", flags: int = 0x1, iface: str = "eth0") -> str:
    net = ipaddress.ip_network(network)
    return "\t".join([iface, word(str(net.network_address)), word(gateway), "%04X" % flags, "0", "0", "0",
                      word(str(net.netmask)), "0", "0", "0"])


def v6_route(network: str, flags: int = 0x1, iface: str = "eth0", via: str = "::") -> str:
    net = ipaddress.ip_network(network)
    return " ".join([net.network_address.packed.hex(), "%02x" % net.prefixlen, "0" * 32, "00",
                     ipaddress.ip_address(via).packed.hex(), "00000100", "00000001", "00000000", "%08x" % flags, iface])


ON_LINK = v4_route(str(SUBNET))
# What a container on an internal network without IPv6 has: link-local and multicast on eth0, its own link-local
# address, loopback on lo, and the kernel's unreachable (reject) default.
V6_INTERNAL = [v6_route("fe80::/64"), v6_route("ff00::/8"), v6_route("::1/128", 0x80200001, "lo"),
               v6_route("fe80::42:acff:fe12:2/128", 0x80200001),
               v6_route("::/0", 0x200 | 0x1, "lo")]
NO_ROUTE = "no route"


@pytest.mark.parametrize("v4, v6, failing", [
    ([ON_LINK], V6_INTERNAL, set()),
    ([ON_LINK], None, set()),
    ([ON_LINK, v4_route("0.0.0.0/0", "172.18.0.1", 0x3)], V6_INTERNAL,
     {"default route", "metadata", "private LAN", "public", "public DNS over UDP"}),
    ([ON_LINK, v4_route("192.168.1.0/24", "172.18.0.1", 0x3)], V6_INTERNAL, {"extra route", "private LAN"}),
    ([ON_LINK, v4_route("169.254.0.0/16")], V6_INTERNAL, {"extra route", "metadata"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("::/0", 0x3)], {"default route", "public IPv6"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("2606:4700::/32", 0x3)], {"extra route", "public IPv6"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("2001:4860::/32", 0x3, via="fe80::1")], {"extra route"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("2001:4860::/32")], {"extra route"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("fd7a:115c:a1e0::/48", 0x3, via="fe80::1")], {"extra route"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("fd7a:115c:a1e0::/48", iface="tailscale0")], {"extra route"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("fc00::/7", 0x3, via="fe80::1")], {"extra route"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("2001:db8::/64", iface="lo")], {"extra route"}),
    ([ON_LINK], V6_INTERNAL + [v6_route("2001:4860:4860::8888/128", 0x80200001, "lo")], {"extra route"}),
    ([ON_LINK, v4_route("0.0.0.0/0", "172.18.0.1", 0x3 | 0x200)], V6_INTERNAL, set()),
    ([ON_LINK, v4_route("0.0.0.0/0", "172.18.0.1", 0x2)], V6_INTERNAL, set()),
    ([], V6_INTERNAL, {"route table"}),
    ([ON_LINK, v4_route("172.19.0.0/16")], V6_INTERNAL, {"extra route"}),
], ids=["internal", "no-ipv6-table", "v4-default", "lan-route", "metadata-route", "v6-default", "v6-route",
        "v6-public-via-link-local", "v6-public-on-link", "v6-tailnet-via-link-local", "v6-tailnet-interface",
        "v6-ula-via-link-local", "v6-prefix-on-lo", "v6-public-host-route", "reject-default-ignored", "down-default-ignored", "empty-table", "extra-subnet"])
def test_the_routing_tables_decide_no_route(tmp_path, v4, v6, failing):
    """Every connect here says ENETUNREACH (or no answer), as a router's ICMP net-unreachable would make it say: the
    check passes only when the tables hold no route to a target."""
    (tmp_path / "route").write_text("\n".join([V4_HEADER, *v4]) + "\n")
    if v6 is not None:
        (tmp_path / "ipv6_route").write_text("\n".join(v6) + "\n")
    table = probe_namespace()["routes"](str(tmp_path / "route"), str(tmp_path / "ipv6_route"))
    report = {"routes": table,
              "results": {t: "no answer" if t.startswith("dns:") else NO_ROUTE for t in GRID_TARGETS.values()}}
    assert set(isolation_failures(GRID_TARGETS, report, [SUBNET])) == failing, table


def test_a_network_with_ipv6_may_have_its_own_on_link_ipv6_route(tmp_path):
    """The network's own IPv6 subnet (when it has one) and the container's own addresses on lo are not a way out;
    the same table with any other IPv6 prefix fails."""
    subnet6 = ipaddress.ip_network("fd00:1::/64")
    own = [v6_route(str(subnet6)), v6_route("fd00:1::2/128", 0x80200001)]
    (tmp_path / "route").write_text("\n".join([V4_HEADER, ON_LINK]) + "\n")
    results = {t: "no answer" if t.startswith("dns:") else NO_ROUTE for t in GRID_TARGETS.values()}
    for extra, failing in [([], set()), ([v6_route("fd00:2::/64")], {"extra route"})]:
        (tmp_path / "ipv6_route").write_text("\n".join(V6_INTERNAL + own + extra) + "\n")
        table = probe_namespace()["routes"](str(tmp_path / "route"), str(tmp_path / "ipv6_route"))
        report = {"routes": table, "results": results}
        assert set(isolation_failures(GRID_TARGETS, report, [SUBNET, subnet6])) == failing, table


def test_an_unreadable_route_table_breaks_the_probe(tmp_path):
    """No IPv4 table to read is the probe failing, never an empty table that would pass as no route."""
    with pytest.raises(FileNotFoundError):
        probe_namespace()["routes"](str(tmp_path / "missing"), str(tmp_path / "missing6"))


def test_the_route_check_still_needs_each_connect_to_fail(tmp_path):
    """With a clean table, a target that answered, or a probe that errored, still fails: the connect corroborates."""
    report = {"routes": [{"dst": str(SUBNET), "iface": "eth0"}],
              "results": {t: NO_ROUTE for t in GRID_TARGETS.values()}}
    report["results"][GRID_TARGETS["public"]] = "timeout"
    report["results"][GRID_TARGETS["metadata"]] = "error (OSError: errno 24)"
    report["results"][GRID_TARGETS["name lookup"]] = "resolved"
    assert set(isolation_failures(GRID_TARGETS, report, [SUBNET])) == {"public", "metadata", "name lookup"}


async def next_approval(m: Manager, sid: str, after_id, timeout: float = 30) -> dict | None:
    """The session's next pending approval after `after_id`, or None if the run ends first."""
    deadline = asyncio.get_running_loop().time() + scaled(timeout)
    while asyncio.get_running_loop().time() < deadline:
        pending = [a for a in m.db.sessions.pending_approvals(sid) if a["id"] != after_id]
        if pending:
            return pending[0]
        if m.db.sessions.get_session(sid)["status"] in ("done", "failed", "cancelled"):
            return None
        await asyncio.sleep(0.02)
    raise AssertionError("no second approval and the run did not end")


def test_each_network_call_is_decided_on_its_own(tmp_path, docker):
    """One session: a network call approved, an offline call, then a second network call. The second needs its own
    approval, and once denied it neither runs nor attaches the container; the offline call between them gets no proxy
    and no network."""
    second = "curl -sI https://pkg.example"
    script = Script([
        Completion(tool_calls=[call("run_shell", 0, command=COMMAND, network=True)]),
        Completion(tool_calls=[call("run_shell", 1, command="pytest -q")]),
        Completion(tool_calls=[call("run_shell", 2, command=second, network=True)]),
        Completion(content="done"),
    ])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start(maintenance=False)
        try:
            sid = m.create("fetch twice")["id"]
            await wait_status(m, sid, "waiting_approval", "done", "failed")
            first_id = m.db.sessions.pending_approvals(sid)[0]["id"]
            m.decide(sid, None, approve=True)
            pending = await next_approval(m, sid, first_id)
            assert pending is not None, "the second network call ran without asking"
            assert second in json.dumps(pending) and NETWORK_REASON in json.dumps(pending)
            first, offline = docker.execs
            assert first["command"] == COMMAND and first["env"] == PROXY_ENV
            assert offline["command"] == "pytest -q" and offline["env"] == []
            assert offline["networks"] == {"harness-sandbox"}
            connects = len(network_steps(docker))
            m.decide(sid, None, approve=False)
            s = await wait_status(m, sid, "done", "failed")
            assert s["status"] == "done", s["stop_reason"]
            assert [run["command"] for run in docker.execs] == [COMMAND, "pytest -q"]
            assert len(network_steps(docker)) == connects
            assert docker.configured(docker.current(sid)) == {"harness-sandbox"}
        finally:
            await m.stop()
    asyncio.run(body())


DOCKER_CHECKS = {
    "test_migrate_network_replaces_an_adopted_network_and_removes_its_containers":
        test_migrate_network_replaces_an_adopted_network_and_removes_its_containers,
    "test_a_session_container_left_on_another_network_is_recreated_before_it_runs":
        lambda: test_a_session_container_left_on_another_network_is_recreated_before_it_runs(Path(".")),
    "test_recovery_removes_a_container_left_on_another_network_without_starting_it":
        lambda: test_recovery_removes_a_container_left_on_another_network_without_starting_it(Path(".")),
    "test_a_call_naming_a_removed_container_never_reaches_the_next_one":
        lambda: test_a_call_naming_a_removed_container_never_reaches_the_next_one(Path(".")),
    "test_the_session_container_refuses_a_new_user_namespace":
        lambda: test_the_session_container_refuses_a_new_user_namespace(Path(".")),
    "test_the_user_namespace_check_fails_without_the_seccomp_profile":
        lambda: test_the_user_namespace_check_fails_without_the_seccomp_profile(Path(".")),
    "test_internal_network_has_no_direct_route": test_internal_network_has_no_direct_route,
    "test_the_direct_route_check_fails_when_a_route_exists": test_the_direct_route_check_fails_when_a_route_exists,
    **{f"test_sandbox_networks_use_the_isolated_gateway_mode[{kind}]":
       (lambda kind=kind: test_sandbox_networks_use_the_isolated_gateway_mode(kind)) for kind in GATEWAY_MODE_NETWORKS},
    **{f"test_the_gateway_mode_check_fails_without_the_gateway_options[{kind}]":
       (lambda kind=kind: test_the_gateway_mode_check_fails_without_the_gateway_options(kind))
       for kind in GATEWAY_MODE_NETWORKS},
}


@pytest.mark.parametrize("name", list(DOCKER_CHECKS))
def test_the_docker_checks_skip_without_docker(monkeypatch, tmp_path, name):
    """With no docker on PATH, each Docker check skips with a reason naming Docker; nothing calls docker first."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(pytest.skip.Exception, match="needs Docker"):
        DOCKER_CHECKS[name]()


def test_every_docker_check_has_a_skip_case():
    marked = {name for name, obj in globals().items()
              if name.startswith("test_") and any(m.name == "docker" for m in getattr(obj, "pytestmark", []))}
    assert marked == {name.split("[")[0] for name in DOCKER_CHECKS}
