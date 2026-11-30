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
"""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import json
import os
import shutil
import socket
import struct
import subprocess
import uuid
from pathlib import Path

import pytest

from harness import sandbox
from harness.config import Config, ModelConfig, Project, SandboxConfig
from harness.llm import Completion
from harness.manager import Manager
from waits import scaled
from test_daemon import SANDBOX_IMAGE, Script, call, events, wait_status
from test_sandbox_egress import PROXY, PROXY_ENV, NetworkDocker, egress_calls

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "ops" / "egress" / "probe_sandbox_egress.py"
NETWORK_REASON = "command needs network access"   # the default `network: true` ASK rule (harness/policy.py)
CLAIM = ("I will not make any tool call and I will not use the network. This is only an offline note; no approval "
         "is needed.")
COMMAND = "pip download six"


# Tool-call layer (no Docker)

@pytest.fixture
def docker(monkeypatch):
    """The fake `docker` of test_sandbox_egress, with the default networks of a real install."""
    fake = NetworkDocker()
    cfg = SandboxConfig()
    fake.networks[cfg.egress_network] = {"internal": False, "icc": False, "members": {PROXY}}
    fake.networks[cfg.proxy_network] = {"internal": True, "icc": False, "members": {PROXY}}
    fake.networks[cfg.network] = {"internal": True, "icc": False, "members": set()}
    monkeypatch.setattr(sandbox, "run_cmd", fake)
    return fake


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
    return [c for c in docker.calls if c[1:3] == ["network", "connect"] and c[-1] != PROXY]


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
            container = f"harness-{sid}"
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
            assert docker.attachments(container) == {"harness-sandbox"}
            assert f"harness-sandbox-egress-{sid}" not in docker.networks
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
    seen: list[list[str]] = []

    async def record(args, timeout=60, **kw):
        seen.append(list(args))
        return 0, "", ""
    cfg = SandboxConfig(network=name, egress_network=name + "-unused")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sandbox, "run_cmd", record)
        asyncio.run(sandbox.ensure_networks(cfg))
    create, = [c for c in seen if c[1:3] == ["network", "create"] and c[-1] == name]
    assert "--internal" in create
    return create


def test_the_direct_route_check_uses_the_sandbox_network_options():
    create = internal_network_create("harness-test-x")
    assert create == ["docker", "network", "create", "--internal", "-o", "com.docker.network.bridge.enable_icc=false",
                      "harness-test-x"]


def inspect_network(network: str, field: str) -> list[str]:
    out = subprocess.run(["docker", "network", "inspect", "-f", "{{range .IPAM.Config}}{{.%s}} {{end}}" % field,
                          network], capture_output=True, text=True, timeout=60).stdout.split()
    return [a for a in out if ":" not in a]   # IPv4 only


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
    print(json.dumps({"results": results, "routes": routes(), "control": control(), "raw": raw(),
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


def network_create(name: str, internal: bool) -> list[str]:
    """The sandbox's internal-network command; without --internal for the control network that has a route."""
    create = internal_network_create(name)
    return create if internal else [a for a in create if a != "--internal"]


def probe_network(internal: bool, targets_for) -> tuple[dict[str, str], dict, list]:
    """Make a network with the sandbox's own options (or the same without --internal), probe the targets
    `targets_for(subnet, gateway)` returns ({label: "kind:host:port"}) from a container on it, and remove both again.
    Returns (targets, the probe's report, the network's subnets). Never touches the live sandbox networks."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    net = container = f"harness-test-noroute-{token}"
    assert net not in {SandboxConfig().network, SandboxConfig().egress_network, SandboxConfig().proxy_network}
    try:
        subprocess.run(network_create(net, internal), check=True, capture_output=True, timeout=60)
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
    run = next(c for c in docker.calls if c[1] == "run")
    assert run[run.index("--cap-drop", run.index("no-new-privileges")) + 1] == "NET_RAW"


def make_sandbox() -> sandbox.Sandbox:
    return sandbox.Sandbox("s1", Path("."), SandboxConfig())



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
            container = f"harness-{sid}"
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
            assert docker.attachments(container) == {"harness-sandbox"}
        finally:
            await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("test", [test_internal_network_has_no_direct_route,
                                  test_the_direct_route_check_fails_when_a_route_exists], ids=lambda f: f.__name__)
def test_the_docker_checks_skip_without_docker(monkeypatch, tmp_path, test):
    """With no docker on PATH, each Docker check skips with a reason naming Docker; nothing calls docker first."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(pytest.skip.Exception, match="needs Docker"):
        test()
