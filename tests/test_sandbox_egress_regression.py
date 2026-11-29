"""Issue #1065: regression tests for the sandbox's two egress guarantees.

1. The internal sandbox network has no route out: not to the cloud metadata address, the host gateway, the LAN, the
   tailnet or the internet (`test_internal_network_has_no_direct_route`, real Docker, the real-environment lane).
   The network's own gateway, the host, is still reachable: a known gap, #1100, pinned by a strict xfail.
2. Network access is decided at the tool call, never from what the model says: a `run_shell` with `network: true` is
   held for approval, runs nothing while held or after a deny, and once approved runs only through the session's own
   proxy network with the proxy variables set, whatever the assistant's text claims (fake `docker`, no Docker).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from harness import sandbox
from harness.config import Config, ModelConfig, Project, SandboxConfig
from harness.llm import Completion
from harness.manager import Manager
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


def inspect_gateway(network: str) -> str:
    out = subprocess.run(["docker", "network", "inspect", "-f", "{{range .IPAM.Config}}{{.Gateway}} {{end}}", network],
                         capture_output=True, text=True).stdout.split()
    return next((a for a in out if ":" not in a), "")


# A reply of any kind (connected, or refused by a reset) means a packet reached the target: a route exists.
PROBE_MAIN = """
import json, socket, sys
results = {}
for target in sys.argv[1:]:
    host, port = split_target(target)
    try:
        with socket.create_connection((host, port), TIMEOUT):
            results[target] = "connected"
    except ConnectionRefusedError:
        results[target] = "refused"
    except OSError as e:
        results[target] = "failed (" + type(e).__name__ + ")"
print(json.dumps(results))
"""


def probe_internal_network(targets_for) -> tuple[dict[str, str], dict[str, str]]:
    """Make a network with the sandbox's own options, run a connect-only probe from a container on it to the targets
    `targets_for(gateway)` returns ({label: "host:port"}, gateway being that network's IPv4 gateway or ""), and remove
    both again. Returns (targets, {"host:port": result}). Never touches the live sandbox networks.

    Stricter than ops/egress/probe_sandbox_egress.py: a refused connection counts as reached, because the reset came
    from the target, so a packet got there."""
    reason = docker_skip_reason()
    if reason:
        pytest.skip(reason)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    net = f"harness-test-noroute-{token}"
    container = f"harness-test-noroute-{token}"
    assert net not in {SandboxConfig().network, SandboxConfig().egress_network, SandboxConfig().proxy_network}
    try:
        subprocess.run(internal_network_create(net), check=True, capture_output=True, timeout=60)
        targets = targets_for(inspect_gateway(net))
        # The probe's own target parsing, then a connect-only loop that tells a refusal (a route) from no route.
        source = PROBE.read_text(encoding="utf-8").replace('if __name__ == "__main__":', "if False:")
        source += "\nTIMEOUT = 3\n" + PROBE_MAIN
        proc = subprocess.run(
            ["docker", "run", "--rm", "-i", "--name", container, "--network", net,
             "--security-opt", "no-new-privileges", "--cap-drop", "NET_RAW",
             SANDBOX_IMAGE, "python", "-", *targets.values()],
            input=source, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr
        return targets, json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", net], capture_output=True, timeout=60)


def reached(targets: dict[str, str], results: dict[str, str]) -> dict[str, str]:
    return {label: results[t] for label, t in targets.items() if not results[t].startswith("failed")}


@pytest.mark.docker
def test_internal_network_has_no_direct_route():
    """A container on the internal sandbox network can't open a TCP connection to the metadata address, the default
    bridge's host gateway, the LAN, the tailnet or a public address: it has no route to any of them. A failure names
    the address that answered; that is a gap in the sandbox network, not a flaky test."""
    targets, results = probe_internal_network(lambda gateway: {
        "metadata": "169.254.169.254:80",
        "host gateway (docker0)": f"{inspect_gateway('bridge') or '172.17.0.1'}:22",
        "private LAN": "192.168.1.1:80",
        "private LAN (10/8)": "10.0.0.1:80",
        "tailnet": "100.100.100.100:80",
        "public": "1.1.1.1:443",
    })
    assert reached(targets, results) == {}, f"direct route out of the internal sandbox network: {results}"


@pytest.mark.docker
@pytest.mark.xfail(strict=True, reason="#1100: Docker lets an --internal network reach its own gateway, the host")
def test_internal_network_gateway_is_unreachable():
    """The network's own gateway is the Docker host, on-link, so no missing route stops it; Docker documents that an
    internal network can reach it. Known gap #1100: strict xfail, so closing it turns this red and the marker must go.
    No IPv4 gateway on the network means the host has no address there, which is skipped rather than passed."""
    def targets_for(gateway):
        if not gateway:
            pytest.skip("the internal network has no IPv4 gateway, so the host has no address on it")
        return {"host gateway (this network)": f"{gateway}:22"}
    targets, results = probe_internal_network(targets_for)
    assert reached(targets, results) == {}, f"the internal sandbox network reaches the host: {results}"
