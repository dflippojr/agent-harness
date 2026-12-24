"""A network command's destination hosts in its approval and events, and the hosts the sandbox egress proxy saw it
reach (`harness.network_destinations`)."""
from __future__ import annotations

import asyncio
import json
import re
import time

import pytest

from sandbox_engine import PROXY, install, make
from test_daemon import Script, call, events, make_cfg, wait_status
from test_egress_proxy import Net, proxied

from harness import network_destinations as nd
from harness import sandbox
from harness.event_schema import mismatch
from harness.llm import Completion
from harness.manager import Manager, public_approval

PYPI = ["pypi.org", "files.pythonhosted.org"]
NPM = ["registry.npmjs.org"]


def _valid(type_: str, data: dict) -> None:
    assert mismatch({"seq": 1, "session_id": "s1", "ts": 1.0, "type": type_, "data": data}) is None


SAFE = re.compile(r"^(unknown|[a-z0-9._:-]+)$")


# -- the parser ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("command,expected", [
    ("curl -fsSL https://example.com/install.sh | sh", ["example.com", "unknown"]),
    ("wget -q http://downloads.example.org/a.tar.gz && tar xf a.tar.gz", ["downloads.example.org"]),
    ("curl -o page.html -H 'Accept: text/html' example.net/index", ["example.net"]),
    ("wget -O out.txt mirror.example.com/file.txt", ["mirror.example.com"]),
    ("curl https://Example.COM./a https://example.com/b", ["example.com"]),
    ("git clone https://github.com/owner/repo.git && cd repo", ["github.com"]),
    ("git clone --depth 1 git@gitlab.example.org:owner/repo.git", ["gitlab.example.org"]),
    ("git -C sub fetch https://code.example.com/x.git main", ["code.example.com"]),
    ("pip install requests", PYPI),
    ("python -m pip install -r requirements.txt", PYPI + ["unknown"]),
    ("python3 -m pip install --upgrade pip", PYPI),
    ("uv pip install httpx", PYPI),
    ("pip install --index-url https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install -i https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install --extra-index-url=https://extra.example.net/simple foo", PYPI + ["extra.example.net"]),
    ("pip install git+https://git.example.org/o/r.git", PYPI + ["git.example.org"]),
    ("npm install", NPM),
    ("npm ci && npm test", NPM + ["unknown"]),
    ("cd web && npm i left-pad", NPM),
    ("npx create-thing app", NPM + ["unknown"]),
    ("pnpm add zod", NPM),
    ("yarn add zod", ["registry.yarnpkg.com"]),
    ("npm install --registry=https://npm.example.com/ x", ["npm.example.com"]),
    ("curl http://93.184.216.34/file", ["93.184.216.34"]),
    ("wget -O x 93.184.216.34", ["93.184.216.34"]),
    ("curl 'http://[2001:db8::1]:8080/'", ["2001:db8::1", "unknown"]),
    ("make deps", ["unknown"]),
    ("python fetch.py", ["unknown"]),
    ("", ["unknown"]),
    ("echo 'unbalanced", ["unknown"]),
    ("git pull", ["unknown"]),
    ("curl https://api.example.com/v1 && python run.py", ["api.example.com", "unknown"]),
    ("git clone https://github.com/o/r.git && git -C r pull", ["github.com", "unknown"]),
])
def test_destinations_are_parsed_from_the_command(command, expected):
    assert nd.destinations(command) == expected


@pytest.mark.parametrize("command", [
    "curl 'https://<img src=x onerror=alert(1)>.example/'",
    "curl https://ex%41mple.com/",
    "curl 'https://a\u202eb.example/'",
    "wget '<b>bold</b>'",
    "git clone 'git@<i>x</i>:o/r.git'",
])
def test_a_crafted_host_never_reaches_the_list(command):
    found = nd.destinations(command)
    assert found and all(SAFE.match(host) for host in found), found
    assert not any(c in "".join(found) for c in "<>\"'&%/ \u202e")


def test_the_list_is_capped_and_then_says_unknown():
    command = " ".join(f"https://h{i}.example.com/" for i in range(nd.MAX_DESTINATIONS + 5))
    found = nd.destinations(f"curl {command}")
    assert len(found) == nd.MAX_DESTINATIONS + 1
    assert found[:2] == ["h0.example.com", "h1.example.com"] and found[-1] == "unknown"


@pytest.mark.parametrize("name,args,expected", [
    ("run_shell", {"command": "pip install x", "network": True}, PYPI),
    ("run_shell", {"command": "pip install x", "network": "true"}, PYPI),
    ("exec_command", {"command": "curl https://a.example/", "network": True}, ["a.example"]),
    ("Bash", {"command": "make", "network": True}, ["unknown"]),
    ("mcp__harness__run_shell", {"command": "npm ci", "network": True}, NPM),
    ("run_shell", {"command": "pip install x"}, None),
    ("run_shell", {"command": "pip install x", "network": False}, None),
    ("run_shell", {"command": "pip install x", "network": "false"}, PYPI),   # as truthy as the policy reads it
    ("read_file", {"path": "x", "network": True}, None),
])
def test_only_a_network_shell_call_has_destinations(name, args, expected):
    assert nd.for_call(name, args) == expected


# -- the proxy log -------------------------------------------------------------------------------------------------

def test_the_proxy_logs_the_source_address_of_each_request():
    net = Net({"pkg.example": [["8.8.8.8"]]})
    _, logs = asyncio.run(proxied(net, b"CONNECT pkg.example:443 HTTP/1.1\r\n\r\n", then=b"x"))
    assert logs[0].split(" ")[1:] == ["127.0.0.1", "pkg.example", "443", "allow", "8.8.8.8"]
    _, logs = asyncio.run(proxied(Net({}), b"CONNECT host.docker.internal:443 HTTP/1.1\r\n\r\n"))
    assert logs[0].split(" ")[1:4] == ["127.0.0.1", "host.docker.internal", "443"]


LOG = "\n".join([
    "2026-12-15T10:00:00Z 10.9.0.2 pypi.org 443 allow 151.101.0.223",
    "2026-12-15T10:00:00Z 10.9.0.3 other.example 443 allow 1.1.1.1",          # another session's container
    "2026-12-15T10:00:01Z 10.9.0.2 pypi.org 443 allow 151.101.64.223",
    "2026-12-15T10:00:01Z 10.9.0.2 pypi.org 443 allow 151.101.64.223",
    "2026-12-15T10:00:02Z 10.9.0.2 metadata.example 443 deny (169.254.169.254 is not a public address)",
    "2026-12-15T10:00:02Z 10.9.0.2 plain.example 80 allow 93.184.216.34",
    "2026-12-15T10:00:03Z 10.9.0.2 nowhere.example 443 fail (could not resolve)",
    "2026-12-15T10:00:03Z 10.9.0.2 - - deny (invalid host)",
    "2026-12-15T10:00:04Z pypi.org 443 allow 151.101.0.223",                     # a line without a source
    "sandbox egress proxy on 0.0.0.0:8888; CONNECT 443, HTTP 80; public addresses only, 0 extra denied ranges",
    "2026-12-15T10:00:05Z 10.9.0.2 <script>.example 443 allow 1.2.3.4",
])


# What a proxy that logs source addresses writes: LOG without its one line from an older proxy.
ATTRIBUTED = "\n".join(line for line in LOG.splitlines() if " 10.9.0." in line)


def test_proxy_log_lines_of_one_source_become_connection_records():
    records = nd.proxy_connections(LOG, "10.9.0.2")
    assert records == [
        {"host": "pypi.org", "port": 443, "outcome": "allowed", "detail": "151.101.0.223", "count": 1},
        {"host": "pypi.org", "port": 443, "outcome": "allowed", "detail": "151.101.64.223", "count": 2},
        {"host": "metadata.example", "port": 443, "outcome": "refused",
         "detail": "169.254.169.254 is not a public address", "count": 1},
        {"host": "plain.example", "port": 80, "outcome": "allowed", "detail": "93.184.216.34", "count": 1},
        {"host": "nowhere.example", "port": 443, "outcome": "failed", "detail": "could not resolve", "count": 1},
        {"host": "-", "port": None, "outcome": "refused", "detail": "invalid host", "count": 1},
        {"host": "-", "port": 443, "outcome": "allowed", "detail": "1.2.3.4", "count": 1},
    ]
    assert nd.proxy_connections(LOG, "10.9.0.9") == []


def test_connection_records_are_capped():
    log = "\n".join(f"t 10.9.0.2 h{i}.example 443 allow 1.1.1.1" for i in range(nd.MAX_CONNECTIONS + 3))
    record = nd.ConnectionLog()
    record.add(nd.proxy_connections(log, "10.9.0.2"))
    assert len(record.connections) == nd.MAX_CONNECTIONS and record.truncated


# -- the sandbox reads the proxy log of one network command --------------------------------------------------------

def _with_address(docker, address: str):
    """The fake engine shows the session container's address on its proxy network, and answers `docker logs`."""
    plain = docker.container_json

    def container_json(cid):
        info = plain(cid)
        for name, net in info["NetworkSettings"]["Networks"].items():
            if name.startswith("harness-sandbox-egress-"):
                net["IPAddress"] = address
        return info
    docker.container_json = container_json


def test_a_network_command_records_the_proxy_lines_of_its_own_container(monkeypatch):
    docker = install(monkeypatch)
    _with_address(docker, "10.9.0.2")
    _EngineLog(docker, "pip download six", ATTRIBUTED.splitlines())
    record = _record()
    assert record.recorded and not record.error
    assert [(c["host"], c["outcome"]) for c in record.connections][:3] == [
        ("pypi.org", "allowed"), ("pypi.org", "allowed"), ("metadata.example", "refused")]
    (logs,) = [c for c in docker.calls if c[1] == "logs"]
    assert logs[-1] == PROXY and logs[2] == "--since" and re.fullmatch(r"\d+\.\d{9}", logs[3])
    # The log is read while the command's proxy network still exists: before it is taken down.
    assert docker.calls.index(logs) < max(i for i, c in enumerate(docker.calls) if c[1:3] == ["network", "rm"])


class _EngineLog:
    """The proxy's log as the fake engine keeps it: each line stamped by the engine's clock when the proxy writes it,
    and `docker logs --since` answering the lines stamped from then on. The session command `command` writes `lines`;
    a request made from inside the proxy container writes its refusal line. Lines written from the session command's
    last line on are shown only from read `late_from` (counting from 1): the engine copies them late."""

    def __init__(self, docker, command: str, lines: list[str], before: tuple[str, ...] = (), late: int = 0,
                 late_from: int = 1, proxy_answers: bool = True):
        self.docker, self.command, self.lines = docker, command, lines
        self.entries = [(docker.clock() - 5 * 10**9, line, False) for line in before]
        self.late, self.late_from, self.proxy_answers = late, late_from, proxy_answers
        self.reads = 0
        self.late_seen = False
        docker.exec_result = self.exec
        docker.hook = self.hook

    def exec(self, args):
        if args[args.index("-w") + 2] == PROXY:
            if not self.proxy_answers:
                return 1, "", "OCI runtime exec failed"
            port = args[-2]
            self.entries.append((self.docker.clock(), f"2026-12-15T10:00:09Z 127.0.0.1 127.0.0.1 {port} deny "
                                 f"(port {port} is not allowed for CONNECT (allowed: 443))", self.late_seen))
        elif args[-1] == self.command:
            for i, line in enumerate(self.lines):
                self.late_seen = self.late_seen or i >= len(self.lines) - self.late
                self.entries.append((self.docker.clock(), line, self.late_seen))
        return 0, "ok", ""

    def hook(self, args):
        if args[1] != "logs":
            return None
        self.reads += 1
        seconds, _, nanos = args[args.index("--since") + 1].partition(".")
        since = int(seconds) * 10**9 + int(nanos.ljust(9, "0"))
        shown = [line for ns, line, late in self.entries if ns >= since and (not late or self.reads >= self.late_from)]
        return 0, "".join(line + "\n" for line in shown), ""


def _record(command: str = "pip download six") -> nd.ConnectionLog:
    record = nd.ConnectionLog()

    async def run():
        token = nd.CONNECTIONS.set(record)
        try:
            return await make().exec(command, network=True)
        finally:
            nd.CONNECTIONS.reset(token)
    assert asyncio.run(run())[0] == 0
    return record


@pytest.mark.parametrize("offset_seconds", [-3600, 3600], ids=["engine-behind", "engine-ahead"])
def test_the_record_window_starts_on_the_engines_clock(monkeypatch, offset_seconds):
    """The window opens when the engine created the command's proxy network, by the engine's clock: an engine clock
    behind the daemon's loses none of the command's lines, and one ahead takes in no line from before the network."""
    docker = install(monkeypatch)
    docker.clock = lambda: time.time_ns() + offset_seconds * 10**9
    _with_address(docker, "10.9.0.2")
    earlier = "2026-12-15T09:59:00Z 10.9.0.2 earlier.example 443 allow 1.1.1.1"   # an earlier network, same address
    _EngineLog(docker, "pip download six", ATTRIBUTED.splitlines(), before=(earlier,))
    record = _record()
    hosts = [c["host"] for c in record.connections]
    assert record.recorded and "pypi.org" in hosts and "metadata.example" in hosts, record
    assert "earlier.example" not in hosts


LATE = "2026-12-15T10:00:05Z 10.9.0.2 late.example 443 deny (169.254.169.254 is not a public address)"


def test_a_line_the_engine_shows_late_is_still_recorded(monkeypatch):
    """The command's last request is refused and it exits; the engine copies that line to its log a moment later.
    The window is closed only once a request made after the command, from inside the proxy, shows in the log."""
    monkeypatch.setattr(sandbox, "BARRIER_WAIT", 0, raising=False)
    docker = install(monkeypatch)
    _with_address(docker, "10.9.0.2")
    log = _EngineLog(docker, "pip download six", [*ATTRIBUTED.splitlines(), LATE], late=1, late_from=3)
    record = _record()
    assert ("late.example", "refused") in [(c["host"], c["outcome"]) for c in record.connections]
    assert record.recorded and not getattr(record, "partial", True) and not record.error, record
    assert log.reads == 3
    assert not [c for c in record.connections if c["host"] == "127.0.0.1"]   # the closing request is not the command's


@pytest.mark.parametrize("proxy_answers", [True, False], ids=["never-shown", "proxy-unreachable"])
def test_a_window_that_is_not_seen_closed_is_recorded_as_partial(monkeypatch, proxy_answers):
    monkeypatch.setattr(sandbox, "BARRIER_WAIT", 0, raising=False)
    docker = install(monkeypatch)
    _with_address(docker, "10.9.0.2")
    log = _EngineLog(docker, "pip download six", [*ATTRIBUTED.splitlines(), LATE], late=1, late_from=10**6,
                     proxy_answers=proxy_answers)
    record = _record()
    assert not record.recorded and getattr(record, "partial", None) is True, record
    assert "complete" in record.error
    assert "pypi.org" in [c["host"] for c in record.connections]           # what was read is kept
    assert 1 <= log.reads <= getattr(sandbox, "BARRIER_READS", 1)          # a bounded wait
    event = record.event("c1", ["unknown"])
    assert event["recorded"] is False and event["partial"] is True
    _valid("network_connections", event)


def test_the_closing_request_is_refused_and_logged_by_the_real_proxy():
    """The request the sandbox makes inside the proxy's container, run here against the proxy's own code: it is
    refused without any upstream connection, and its line is the one the record waits for."""
    import subprocess
    import sys

    from test_egress_proxy import COMMITTED, ep

    async def run():
        logs: list[str] = []
        proxy = ep.EgressProxy(COMMITTED, log=logs.append)
        server = await proxy.serve("127.0.0.1", 0)
        listen = server.sockets[0].getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", nd.CLOSING_REQUEST, "40123", str(listen),
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        _, err = await asyncio.wait_for(process.communicate(), 30)
        server.close()
        await server.wait_closed()
        return process.returncode, err, logs
    code, err, logs = asyncio.run(run())
    assert code == 0, err
    (line,) = logs
    assert line.split(" ", 4)[1:4] == ["127.0.0.1", "127.0.0.1", "40123"] and " deny (" in line
    assert nd.before_closing("\n".join([*ATTRIBUTED.splitlines(), line, LATE]), 40123) == ATTRIBUTED
    assert nd.before_closing(ATTRIBUTED, 40123) is None and nd.before_closing(line, 40124) is None


@pytest.mark.parametrize("text,expected", [
    ("2026-12-15T10:00:00.123456789Z", 1797328800123456789),
    ("2026-12-15T11:00:00.123456789+01:00", 1797328800123456789),
    ("2026-12-15T04:30:00.5-05:30", 1797328800500000000),
    ("2026-12-15T10:00:00Z", 1797328800000000000),
    ("2026-12-15 10:00:00", None),
    ("", None),
])
def test_an_engine_time_stamp_is_read_to_the_nanosecond(text, expected):
    assert sandbox.engine_time_ns(text) == expected


def test_an_unreadable_proxy_log_is_reported_and_the_command_result_stands(monkeypatch):
    docker = install(monkeypatch)
    _with_address(docker, "10.9.0.2")
    docker.hook = lambda args: (1, "", "Error response from daemon: boom") if args[1] == "logs" else None
    record = nd.ConnectionLog()

    async def run():
        token = nd.CONNECTIONS.set(record)
        try:
            return await make().exec("pip download six", network=True)
        finally:
            nd.CONNECTIONS.reset(token)
    assert asyncio.run(run()) == (0, "ok")
    assert not record.recorded and record.error == "could not read the egress proxy log"


def test_without_a_collector_a_network_command_reads_no_proxy_log(monkeypatch):
    docker = install(monkeypatch)
    assert asyncio.run(make().exec("pip download six", network=True))[0] == 0
    assert not any(c[1] == "logs" for c in docker.calls)


# -- approvals and session events ----------------------------------------------------------------------------------

class _NetBox:
    """A sandbox that runs every command and reports one allowed and one refused connection for a network one."""

    def __init__(self):
        self.commands = []

    async def exec(self, command, timeout=120, network=False):
        self.commands.append((command, network))
        record = nd.CONNECTIONS.get()
        if network and record is not None:
            record.add(nd.proxy_connections(LOG, "10.9.0.2"))
            record.recorded = True
        return 0, "installed\n"

    async def stop(self, *a, **kw):
        pass

    def __getattr__(self, name):
        async def nothing(*a, **kw):
            return None
        return nothing


def _session(tmp_path, command: str, network: bool = True):
    cfg = make_cfg(tmp_path)
    m = Manager(cfg, chat=Script([Completion(tool_calls=[call("run_shell", 0, command=command, network=network)]),
                                  Completion(content="done")]))
    box = _NetBox()
    m.runner.sandbox = lambda s: box
    return m, box


def test_a_network_command_carries_its_destinations_through_approval_and_run(tmp_path):
    async def body():
        m, box = _session(tmp_path, "pip install requests && curl -s https://api.example.com/v1")
        await m.start()
        sid = m.create("install it")["id"]
        await wait_status(m, sid, "waiting_approval")
        want = PYPI + ["api.example.com"]
        (requested,) = events(m, sid, "approval_requested")
        assert requested["destinations"] == want
        _valid("approval_requested", requested)
        (approval,) = m.db.sessions.pending_approvals(sid)
        assert approval["destinations"] == want
        assert public_approval(approval)["destinations"] == want
        assert [public_approval(a)["destinations"] for a in m.db.sessions.approvals(sid)] == [want]
        (tool_call,) = events(m, sid, "tool_call")
        assert tool_call["destinations"] == want
        m.decide(sid, None, approve=True)
        (decided,) = events(m, sid, "approval_decided")
        assert decided["destinations"] == want
        _valid("approval_decided", decided)
        await wait_status(m, sid, "done")
        assert box.commands and box.commands[0][1] is True
        (result,) = events(m, sid, "tool_result")
        assert result["destinations"] == want
        (connections,) = events(m, sid, "network_connections")
        _valid("network_connections", connections)
        assert connections["tool_call_id"] == "c0-run_shell"
        assert connections["destinations"] == want and connections["recorded"] is True
        refused = [c for c in connections["connections"] if c["outcome"] == "refused" and c["host"] != "-"]
        assert refused == [{"host": "metadata.example", "port": 443, "outcome": "refused",
                            "detail": "169.254.169.254 is not a public address", "count": 1}]
        assert {"host": "plain.example", "port": 80, "outcome": "allowed", "detail": "93.184.216.34",
                "count": 1} in connections["connections"]
        await m.stop()
    asyncio.run(body())


def test_the_approvals_endpoint_returns_the_destinations(tmp_path):
    from test_api import make_client, wait_for
    steps = [Completion(tool_calls=[call("run_shell", 0, command="npm ci", network=True)]), Completion(content="done")]
    client, m, _ = make_client(tmp_path, steps)
    m.runner.sandbox = lambda s: _NetBox()
    with client:
        sid = client.post("/sessions", json={"prompt": "install"}).json()["id"]
        wait_for(lambda: m.db.sessions.pending_approvals(sid))
        assert [a["destinations"] for a in client.get(f"/sessions/{sid}/approvals").json()] == [NPM]
        assert [a["destinations"] for a in client.get(f"/sessions/{sid}/approvals?all=1").json()] == [NPM]


def test_an_undeterminable_network_command_says_unknown(tmp_path):
    async def body():
        m, _ = _session(tmp_path, "make deps")
        await m.start()
        sid = m.create("build")["id"]
        await wait_status(m, sid, "waiting_approval")
        assert events(m, sid, "approval_requested")[0]["destinations"] == ["unknown"]
        assert m.db.sessions.pending_approvals(sid)[0]["destinations"] == ["unknown"]
        m.decide(sid, None, approve=False)
        await wait_status(m, sid, "done")
        await m.stop()
    asyncio.run(body())


def test_an_expired_network_approval_is_decided_with_its_destinations(tmp_path):
    async def body():
        m, _ = _session(tmp_path, "npm ci")
        await m.start()
        sid = m.create("install")["id"]
        await wait_status(m, sid, "waiting_approval")
        (approval,) = m.db.sessions.pending_approvals(sid)
        assert await m.runner._decide_expired(approval)
        decided = [e for e in events(m, sid, "approval_decided") if e.get("expired")]
        assert decided and decided[0]["destinations"] == NPM
        _valid("approval_decided", decided[0])
        await m.stop()
    asyncio.run(body())


def test_a_decided_approval_carries_the_list_its_request_showed(tmp_path, monkeypatch):
    """The list shown when the approval was asked for stays the list of record, even when the daemon would now read
    the command differently (an upgrade between the request and the decision)."""
    async def body():
        m, _ = _session(tmp_path, "npm i left-pad")
        await m.start()
        sid = m.create("install")["id"]
        await wait_status(m, sid, "waiting_approval")
        assert events(m, sid, "approval_requested")[0]["destinations"] == NPM
        monkeypatch.setattr(nd, "destinations", lambda command: ["changed.example"])
        assert m.db.sessions.pending_approvals(sid)[0]["destinations"] == NPM
        assert [public_approval(a)["destinations"] for a in m.db.sessions.approvals(sid)] == [NPM]
        m.decide(sid, None, approve=False)
        (decided,) = events(m, sid, "approval_decided")
        assert decided["status"] == "denied" and decided["destinations"] == NPM
        assert m.db.sessions.approvals(sid)[0]["destinations"] == NPM
        await wait_status(m, sid, "done")
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("approve", [True, False], ids=["approved", "denied"])
def test_an_approval_of_any_other_call_has_no_destinations(tmp_path, approve):
    cfg = make_cfg(tmp_path, rules=[{"tool": "read_file", "action": "ask", "reason": "test"}])

    async def body():
        m = Manager(cfg, chat=Script([Completion(tool_calls=[call("read_file", 0, path="a.txt")]),
                                      Completion(content="done")]))
        await m.start()
        sid = m.create("read", project="guarded")["id"]
        await wait_status(m, sid, "waiting_approval")
        assert "destinations" not in events(m, sid, "approval_requested")[0]
        assert "destinations" not in m.db.sessions.pending_approvals(sid)[0]
        m.decide(sid, None, approve=approve)
        (decided,) = events(m, sid, "approval_decided")
        assert "destinations" not in decided
        _valid("approval_decided", decided)
        assert "destinations" not in public_approval(m.db.sessions.approvals(sid)[0])
        await wait_status(m, sid, "done")
        await m.stop()
    asyncio.run(body())


def test_a_hosted_backends_network_shell_call_carries_its_destinations(tmp_path):
    """A hosted CLI backend's shell call with network access, asked through the harness policy: its tool call, its
    approval and the approval's request event carry the same list."""
    from test_split_mode import FakeCli, _failed_session, _split_manager

    async def body():
        m = _split_manager(tmp_path)
        sid = await _failed_session(m)
        s, cli = m.db.sessions.get_session(sid), FakeCli()
        args = {"command": "npm i left-pad", "network": True}
        approval = await m.runner._ask_cli_policy(s, cli, "r1", {}, "mcp__harness__run_shell", args, "toolu-1")
        assert approval is not None and approval["status"] == "pending" and cli.answers == []
        assert approval["destinations"] == NPM
        assert [e["destinations"] for e in events(m, sid, "tool_call") if e["id"] == "toolu-1"] == [NPM]
        (requested,) = events(m, sid, "approval_requested")
        assert requested["destinations"] == NPM
        _valid("approval_requested", requested)
        assert m.db.sessions.get_approval(approval["id"])["destinations"] == NPM
        await m.runner._stop_cli(sid)
        await m.stop()
    asyncio.run(body())


def test_an_approval_without_its_request_event_reads_the_command_again(tmp_path):
    async def body():
        m, _ = _session(tmp_path, "pytest -q", network=False)
        await m.start()
        sid = m.create("test")["id"]
        await wait_status(m, sid, "done")
        m.db.sessions.insert_approval({"id": "a-old", "session_id": sid, "tool_call_id": "c9", "tool": "run_shell",
                                       "args": {"command": "pnpm add zod", "network": True}, "reason": "network"})
        assert m.db.sessions.get_approval("a-old")["destinations"] == NPM
        await m.stop()
    asyncio.run(body())


def test_an_offline_command_has_no_destinations_or_connection_record(tmp_path):
    async def body():
        m, box = _session(tmp_path, "pytest -q", network=False)
        await m.start()
        sid = m.create("test")["id"]
        await wait_status(m, sid, "done")
        assert box.commands == [("pytest -q", False)]
        assert "destinations" not in events(m, sid, "tool_call")[0]
        assert "destinations" not in events(m, sid, "tool_result")[0]
        assert events(m, sid, "network_connections") == []
        await m.stop()
    asyncio.run(body())


def test_the_new_fields_are_plain_json_strings():
    data = {"tool_call_id": "c1", "destinations": ["unknown"], "recorded": False, "partial": False,
            "error": "the sandbox did not report its connections", "connections": [], "truncated": False}
    _valid("network_connections", data)
    assert json.loads(json.dumps(data)) == data


# -- hosts the text names but the list can't show, and the separators a shell reads -----------------------------

@pytest.mark.parametrize("command,expected", [
    ('curl https://a.example/ "https://$H/x"', ["a.example", "unknown"]),
    ("curl https://a.example/x#y https://b.example/", ["a.example", "b.example"]),
    ("pip install x\nnpm ci", PYPI + NPM),
    ("pip install x\ngit pull", PYPI + ["unknown"]),
    ("curl https://a.example/ > out.html", ["a.example"]),
    ("curl 'https://a.example\\@b.example/'", ["unknown"]),
    ("curl 'https://u@a.example@b.example/'", ["unknown"]),
    ("curl https://a.example/  # fetch the page", ["a.example"]),
])
def test_a_host_the_text_names_but_cannot_show_says_unknown(command, expected):
    assert nd.destinations(command) == expected


@pytest.mark.parametrize("command,expected", [
    ("pip install x '#'; curl https://b.example/", PYPI + ["b.example", "unknown"]),
    ("PIP_INDEX_URL=https://pkgs.example.net/simple pip install foo", ["pkgs.example.net"]),
    ("npm_config_registry=https://npm.example.com/ npm ci", ["npm.example.com"]),
    ('curl https://a.example/ && pip install -i "$IDX" foo', ["a.example", "unknown"]),
    ('npm install --registry "$REG"', ["unknown"]),
])
def test_an_index_override_or_a_quoted_hash_is_not_lost(command, expected):
    assert nd.destinations(command) == expected


_ROWS = [row for table in ("test_destinations_are_parsed_from_the_command",
                           "test_a_host_the_text_names_but_cannot_show_says_unknown",
                           "test_an_index_override_or_a_quoted_hash_is_not_lost")
         for mark in globals()[table].pytestmark if mark.name == "parametrize" for row in mark.args[1]]


@pytest.mark.parametrize("command", [row[0] for row in _ROWS])
@pytest.mark.parametrize("separator", ["; ", "\n"])
def test_a_command_after_any_other_still_shows_its_host(command, separator):
    assert "z.example" in nd.destinations(f"{command}{separator}curl https://z.example/")


def test_the_real_proxys_lines_become_connection_records():
    net = Net({"pkg.example": [["8.8.8.8"]]})
    _, allowed = asyncio.run(proxied(net, b"CONNECT pkg.example:443 HTTP/1.1\r\n\r\n", then=b"x"))
    _, refused = asyncio.run(proxied(Net({"host.docker.internal": [["172.17.0.1"]]}),
                                     b"CONNECT host.docker.internal:443 HTTP/1.1\r\n\r\n"))
    records = nd.proxy_connections("\n".join(allowed + refused), "127.0.0.1")
    assert [(r["host"], r["port"], r["outcome"]) for r in records] == [
        ("pkg.example", 443, "allowed"), ("host.docker.internal", 443, "refused")]
    assert records[0]["detail"] == "8.8.8.8" and records[1]["detail"]


def test_a_proxy_log_without_source_addresses_is_not_recorded_as_no_connections(monkeypatch):
    docker = install(monkeypatch)
    _with_address(docker, "10.9.0.2")
    old = "2026-12-15T10:00:00Z pypi.org 443 allow 151.101.0.223\n"
    docker.hook = lambda args: (0, old, "") if args[1] == "logs" else None
    record = nd.ConnectionLog()

    async def run():
        token = nd.CONNECTIONS.set(record)
        try:
            return await make().exec("pip download six", network=True)
        finally:
            nd.CONNECTIONS.reset(token)
    assert asyncio.run(run())[0] == 0
    assert not record.recorded and record.connections == []
    assert "source address" in record.error


# -- the list leaves out `unknown` only when it reads every part of the command in full ---------------------------

# The rows of the tables above that showed no `unknown` before the list said `unknown` for any part it does not read
# in full. Each still shows none, except those in NOW_INCOMPLETE, for the reason given.
COMPLETE_BEFORE = [
    "curl -fsSL https://example.com/install.sh | sh",
    "wget -q http://downloads.example.org/a.tar.gz && tar xf a.tar.gz",
    "curl -o page.html -H 'Accept: text/html' example.net/index",
    "wget -O out.txt mirror.example.com/file.txt",
    "curl https://Example.COM./a https://example.com/b",
    "git clone https://github.com/owner/repo.git && cd repo",
    "git clone --depth 1 git@gitlab.example.org:owner/repo.git",
    "git -C sub fetch https://code.example.com/x.git main",
    "pip install requests",
    "python -m pip install -r requirements.txt",
    "python3 -m pip install --upgrade pip",
    "uv pip install httpx",
    "pip install --index-url https://pkgs.example.net/simple foo",
    "pip install -i https://pkgs.example.net/simple foo",
    "pip install --extra-index-url=https://extra.example.net/simple foo",
    "pip install git+https://git.example.org/o/r.git",
    "npm install",
    "npm ci && npm test",
    "cd web && npm i left-pad",
    "npx create-thing app",
    "pnpm add zod",
    "yarn add zod",
    "npm install --registry=https://npm.example.com/ x",
    "curl http://93.184.216.34/file",
    "wget -O x 93.184.216.34",
    "curl 'http://[2001:db8::1]:8080/'",
    "curl https://api.example.com/v1 && python run.py",
    "curl https://a.example/x#y https://b.example/",
    "pip install x\nnpm ci",
    "curl https://a.example/ > out.html",
    "curl https://a.example/  # fetch the page",
    "pip install x '#'; curl https://b.example/",
    "PIP_INDEX_URL=https://pkgs.example.net/simple pip install foo",
    "npm_config_registry=https://npm.example.com/ npm ci",
    "pip install x",
    "curl https://a.example/",
    "npm ci",
]
NOW_INCOMPLETE = {
    "curl -fsSL https://example.com/install.sh | sh": "-L follows redirects, and sh runs what was fetched",
    "python -m pip install -r requirements.txt": "a requirements file can name other indexes and URLs",
    "npm ci && npm test": "npm test runs the project's scripts",
    "npx create-thing app": "npx runs the package it fetches",
    "curl https://api.example.com/v1 && python run.py": "python runs a script",
    "pip install x '#'; curl https://b.example/": "'#' is not a requirement the list can read",
    "curl 'http://[2001:db8::1]:8080/'": "curl reads [ and ] in a URL as a pattern unless -g turns that off",
}


@pytest.mark.parametrize("command", COMPLETE_BEFORE)
def test_a_command_read_in_full_shows_no_unknown(command):
    assert ("unknown" in nd.destinations(command)) == (command in NOW_INCOMPLETE), NOW_INCOMPLETE.get(command)


@pytest.mark.parametrize("command,shown", [
    # shell syntax the list does not expand
    ("curl https://pypi.org\\\n.other.example/", "pypi.org.other.example"),   # joined as the shell joins it
    ("git clone https://github.com\\\n.other.example/a/b", "github.com.other.example"),
    ("curl https://pypi.org?other.example", "pypi.org"),
    ("curl https://pypi.org/*", "pypi.org"),
    ("curl https://pypi.org/[ab]", "pypi.org"),
    ("curl https://{pypi.org,other.example}/", None),
    ("curl https://pypi.org/ $X", "pypi.org"),
    ('curl https://pypi.org/ "$X"', "pypi.org"),
    ("curl https://pypi.org/ `cat hosts`", "pypi.org"),
    ("curl https://pypi.org/ (x)", "pypi.org"),
    ("curl https://pypi.org; bash <<< \"curl https://other.example\"", "pypi.org"),
    ("wget -i - https://pypi.org <<< https://other.example", "pypi.org"),
    ("curl -K - https://pypi.org <<< \"url=https://other.example\"", "pypi.org"),
    ("curl https://pypi.org/ <<EOF\nurl=https://other.example\nEOF", "pypi.org"),
    ("curl https://pypi.org/ > /dev/tcp/other.example/80", "pypi.org"),
    ("curl https://pypi.org/\r.other.example/", "pypi.org"),
    # options that move or add destinations
    ("curl --connect-to ::other.example: https://example.com", "example.com"),
    ("curl -K cfg https://example.com", "example.com"),
    ("curl --config=cfg https://example.com", "example.com"),
    ("curl -x http://other.example:8080 https://example.com", "example.com"),
    ("curl --resolve example.com:443:192.0.2.1 https://example.com", "example.com"),
    ("curl -L https://short.example/x", "short.example"),
    ("curl -sSL https://short.example/x", "short.example"),
    ("curl https://example.com/ somehost", "example.com"),
    ("wget -i urls.txt https://example.com", "example.com"),
    ("wget -r https://example.com/", "example.com"),
    ("wget -e robots=off https://example.com/", "example.com"),
    ("git clone --recurse-submodules https://github.com/a/b", "github.com"),
    ("git clone --template=t https://github.com/a/b", "github.com"),
    ("git -c url.https://other.example/.insteadOf=https://github.com/ clone https://github.com/a/b", "github.com"),
    ("git submodule update --init", None),
    ("pip install -r requirements.txt", "pypi.org"),
    ("pip install .", "pypi.org"),
    ("pip install -e ./pkg", "pypi.org"),
    ("pip install -c constraints.txt x", "pypi.org"),
    ("pip install x --find-links $L", "pypi.org"),
    ("pip install x -f https://other.example/wheels/", "pypi.org"),
    ("export PIP_INDEX_URL=$X; pip install x", "pypi.org"),
    ("export PIP_INDEX_URL=https://other.example/simple; pip install x", "pypi.org"),
    ("PIP_CONFIG_FILE=p.conf pip install x", "pypi.org"),
    ("npm install github:o/r", "registry.npmjs.org"),
    ("npm exec some-tool", "registry.npmjs.org"),
    ("yarn dlx some-tool", "registry.yarnpkg.com"),
    # a program the list does not read, next to one it does
    ("curl https://pypi.org; bash -c 'curl other.example'", "pypi.org"),
    ("curl https://pypi.org/simple/ && python3 -c 'print(1)'", "pypi.org"),
    ("x=1 curl https://pypi.org; y=$(nslookup other.example)", "pypi.org"),
    ("curl https://pypi.org; echo `curl other.example`", "pypi.org"),
    ("curl https://pypi.org/ && make", "pypi.org"),
    ("./curl https://pypi.org/", "pypi.org"),
    ("HTTPS_PROXY=http://other.example:3128 curl https://pypi.org/", "pypi.org"),
    ("env -S 'curl https://other.example/' https://pypi.org/", "pypi.org"),
    ("X=1; curl https://pypi.org/", "pypi.org"),
    ("curl https://pypi.org/ | sh", "pypi.org"),
    ("tar -I 'sh -c x' -xf a.tar && curl https://pypi.org/", "pypi.org"),
    ("tar --to-command=sh -xf a.tar && curl https://pypi.org/", "pypi.org"),
    ("tar xf other.example:a.tar && curl https://pypi.org/", "pypi.org"),
    ("if true; then curl https://pypi.org/; fi", "pypi.org"),
    # git remote-helper syntax is not a host
    ('git -c protocol.ext.allow=always clone "ext::sh -c true"', None),
    ('git clone "fd::17"', None),
    ('git clone https://github.com/a/b && git clone "ext::sh -c true"', "github.com"),
    ("git clone ext::sh", None),
    # a host a URL parser reads as an IPv4 number, not as the name the text shows
    ("curl http://0x7f000001/", None),
    ("curl https://2130706433/", None),
    ("curl http://1.2.3/", None),
    ("wget 0x5d.0xb8.0xd8.0x22", None),
])
def test_a_part_the_list_does_not_read_in_full_says_unknown(command, shown):
    found = nd.destinations(command)
    assert "unknown" in found, found
    assert not {"ext", "fd", "sh"} & set(found), found
    assert found == ["unknown"] if shown is None else shown in found


@pytest.mark.parametrize("command,expected", [
    ("curl -s https://a.example/ 2>/dev/null", ["a.example"]),
    ("curl -fsS https://a.example/ -o out.json 2>&1", ["a.example"]),
    ("echo start && curl -s https://a.example/ && echo done", ["a.example"]),
    ("mkdir -p src && cd src && git clone -q https://github.com/o/r.git", ["github.com"]),
    ("curl -sS 'https://a.example/?q=1&r=2'", ["a.example"]),
    ('curl "https://a.example/a b"', ["a.example"]),
    ("curl --url https://a.example/", ["a.example"]),
    ("wget -qO- https://a.example/ > page.html", ["a.example"]),
    ("wget -nv --tries=3 https://a.example/f", ["a.example"]),
    ("pip install 'requests>=2' \"x[extra]==1.0\"", PYPI),
    ("pip install --no-cache-dir -U --user pkg", PYPI),
    ("npm i -D @types/node@20", NPM),
    ("yarn", ["registry.yarnpkg.com"]),
    ("tar -xzf a.tgz -C out && ls out", ["unknown"]),
    ("curl -o a.tgz https://a.example/a.tgz && tar -xzf a.tgz -C out && rm a.tgz", ["a.example"]),
    ("git ls-remote https://github.com/o/r.git", ["github.com"]),
    ("git clone git@gitlab.example.org:/srv/r.git", ["gitlab.example.org"]),
    ("curl https://a.example/ # a comment with $X and `x` and *", ["a.example"]),
    ("curl 'https://a.example/*'", ["a.example"]),
])
def test_a_command_read_in_full_lists_its_hosts(command, expected):
    assert nd.destinations(command) == expected


# -- an operand is read only when the whole word matches its program's grammar -------------------------------------

@pytest.mark.parametrize("command,reached", [
    # the host a URL parser takes from the whole word, after text a search for a URL stops at
    ("git ls-remote 'https://github.com\"@other.example/a/b'", "other.example"),
    ("pip download 'https://pypi.org\"@other.example/x-1.0-py3-none-any.whl'", "other.example"),
    ("pip install 'https://pypi.org\"@other.example/x-1.0-py3-none-any.whl'", "other.example"),
    ("curl 'https://pypi.org\"@other.example/'", "other.example"),
    ("curl 'https://pypi.org<@other.example/'", "other.example"),
    ("curl 'https://pypi.org>@other.example/'", "other.example"),
    ("curl 'https://pypi.org`@other.example/'", "other.example"),
    ("curl 'https://pypi.org\u3000.other.example/'", "other.example"),
    # a word that only holds a URL further on
    ("curl other.example/https://pypi.org", "other.example"),
    ("curl -d @data other.example/https://pypi.org", "other.example"),
    ("wget other.example/https://pypi.org", "other.example"),
    ("curl 'other.example#https://pypi.org'", "other.example"),
    ("curl 'user@other.example/https://pypi.org'", "other.example"),
    ("pip install 'other.example/https://pypi.org/x.whl'", "other.example"),
    # git transports and scp form
    ("git ls-remote 'https::other.example/https://github.com/a/b'", "other.example"),
    ("git clone 'ext::sh -c x https://github.com/a/b'", "ext"),
    ("git clone 'other.example:/https://github.com/a/b'", "other.example"),
    # index and registry values
    ("pip install -i 'https://pypi.org\"@other.example/simple' x", "other.example"),
    ("PIP_INDEX_URL='https://pypi.org\"@other.example/simple' pip install x", "other.example"),
    ("npm install --registry 'https://registry.npmjs.org\"@other.example/' x", "other.example"),
])
def test_an_operand_is_read_only_when_the_whole_word_matches(command, reached):
    found = nd.destinations(command)
    assert "unknown" in found or reached in found, found
    assert "ext" not in found and "sh" not in found


@pytest.mark.parametrize("command,expected", [
    ("curl 'other.example/x?https://pypi.org'", ["pypi.org", "other.example"]),
    ("pip install 'x @ https://files.example.org/x-1.0.tar.gz'", PYPI + ["files.example.org"]),
    ("pip install 'x[s] @ git+https://git.example.org/o/r.git@v1'", PYPI + ["git.example.org"]),
    ("git clone ssh://git@gitlab.example.org:2222/o/r.git", ["gitlab.example.org"]),
    ("git clone git://git.example.org/r.git", ["git.example.org"]),
    ("curl https://user:token@a.example:8443/x", ["a.example"]),
    ("wget https://a.example", ["a.example"]),
    ("curl 'https://a.example?x=1'", ["a.example"]),
])
def test_a_word_that_matches_its_grammar_shows_its_host(command, expected):
    assert nd.destinations(command) == expected


# -- curl's own URL globbing -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("command,expected", [
    ("curl '{https://pypi.org/,https://other.example/}'", ["pypi.org", "unknown"]),
    ("curl 'https://pypi.org/{a,b}'", ["pypi.org", "unknown"]),
    ("curl 'https://pypi.org/x[1-2]'", ["pypi.org", "unknown"]),
    ("curl 'http://[2001:db8::1]:8080/'", ["2001:db8::1", "unknown"]),
    ("curl -g 'https://pypi.org/{a,b}'", ["pypi.org"]),
    ("curl --globoff 'https://pypi.org/x[1-2]'", ["pypi.org"]),
    ("curl -sg 'http://[2001:db8::1]:8080/'", ["2001:db8::1"]),
    ("wget 'https://pypi.org/{a,b}'", ["pypi.org"]),
])
def test_a_curl_url_with_braces_or_brackets_is_read_only_with_globbing_off(command, expected):
    assert nd.destinations(command) == expected


# -- the shell the sandbox runs (`sh`) ------------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "curl https://pypi.org; echo &>x python3 -c 'print(1)'",
    "curl https://pypi.org &>/dev/null",
    "curl https://pypi.org &>>log",
    'curl -H "2">/dev/null other.example https://pypi.org',
    "curl -H '2'>/dev/null other.example https://pypi.org",
    "curl -H \\2>/dev/null other.example https://pypi.org",
    "curl -H \u00b2>/dev/null other.example https://pypi.org",
    "curl -H \uff12>/dev/null other.example https://pypi.org",
    "curl -H 12>/dev/null other.example https://pypi.org",
    "'PIP_INDEX_URL=https://a.example/simple' pip install x",
    "PIP_'INDEX_URL=https://a.example/simple' pip install x",
    "cd ~ && curl https://pypi.org/",
])
def test_shell_syntax_sh_reads_otherwise_says_unknown(command):
    assert "unknown" in nd.destinations(command)


@pytest.mark.parametrize("command,expected", [
    ("curl -s https://a.example/ 2>/dev/null", ["a.example"]),
    ("curl https://a.example/ >out 2>&1", ["a.example"]),
    ("curl https://a.example/x2>/dev/null", ["a.example"]),
    ("PIP_INDEX_URL='https://a.example/simple' pip install x", ["a.example"]),
    ("curl https://a.example/~user/", ["a.example"]),
])
def test_a_file_descriptor_number_or_a_quoted_value_sh_reads_alike_stays_read(command, expected):
    assert nd.destinations(command) == expected


# -- what a program runs ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "npm --omit install test",
    "npm --loglevel install exec otherpkg",
    "npm --registry https://registry.npmjs.org/ run build",
    "pip install other.tar.gz",
    "pip install other-1.0-py3-none-any.whl",
    "pip install other.zip",
    "pip install other.tgz",
    "pip install other.tar.bz2",
    "pip install other.tar.xz",
    "pip install other.tar",
])
def test_a_script_or_a_local_archive_says_unknown(command):
    assert "unknown" in nd.destinations(command)


@pytest.mark.parametrize("command,expected", [
    ("npm --loglevel warn install left-pad", NPM),
    ("npm install --omit dev", NPM),
    ("pip install tar", PYPI),
])
def test_an_option_value_or_a_name_like_an_archive_is_not_taken_for_one(command, expected):
    assert nd.destinations(command) == expected


# -- a request still being answered when the command ends ------------------------------------------------------------

def _slow_proxy(log, delay: float):
    """The real proxy, whose name lookups take `delay` seconds and which connects nowhere."""
    from test_egress_proxy import COMMITTED, ep

    async def resolve(host, port):
        await asyncio.sleep(delay)
        return ["203.0.113.7"]

    async def connect(address, port):
        raise OSError("connects nowhere")
    return ep.EgressProxy(COMMITTED, log=log, resolver=resolve, connector=connect)


def _closing(listen: int, port: int = 40123) -> int:
    import subprocess
    import sys
    return subprocess.run([sys.executable, "-I", "-c", nd.CLOSING_REQUEST, str(port), str(listen)],
                          capture_output=True, timeout=30).returncode


def test_the_closing_line_comes_after_every_request_made_before_it():
    """A request whose name is still being looked up when the command ends (its client already gone) is logged
    before the closing request's line, so the window holds it."""
    async def run():
        logs: list[str] = []
        server = await _slow_proxy(logs.append, 1.0).serve("127.0.0.1", 0)
        listen = server.sockets[0].getsockname()[1]
        _, writer = await asyncio.open_connection("127.0.0.1", listen)
        writer.write(b"CONNECT slow.example:443 HTTP/1.1\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.close()
        code = await asyncio.to_thread(_closing, listen)
        server.close()
        await server.wait_closed()
        return code, logs
    code, logs = asyncio.run(run())
    assert code == 0
    window = nd.before_closing("\n".join(logs), 40123)
    assert window is not None and "slow.example" in window, logs


def test_a_request_still_answered_when_the_command_ends_is_recorded_or_the_record_says_partial(monkeypatch):
    """Through the sandbox: the command's last request is still being looked up by the proxy when the command ends.
    The record holds it, or it does not claim to be complete."""
    import socket
    import threading

    monkeypatch.setattr(sandbox, "BARRIER_WAIT", 0.05)
    docker = install(monkeypatch)
    _with_address(docker, "127.0.0.1")
    entries: list[tuple[int, str]] = []
    loop = asyncio.new_event_loop()
    proxy = _slow_proxy(lambda line: entries.append((docker.clock(), line)), 1.0)
    server = loop.run_until_complete(proxy.serve("127.0.0.1", 0))
    listen = server.sockets[0].getsockname()[1]
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def exec_(args):
        if args[args.index("-w") + 2] == PROXY:
            return _closing(listen, int(args[-2])), "", ""
        with socket.create_connection(("127.0.0.1", listen)) as s:
            s.sendall(b"CONNECT slow.example:443 HTTP/1.1\r\n\r\n")
            time.sleep(0.1)
        return 0, "ok", ""

    def hook(args):
        if args[1] != "logs":
            return None
        seconds, _, nanos = args[args.index("--since") + 1].partition(".")
        since = int(seconds) * 10**9 + int(nanos.ljust(9, "0"))
        return 0, "".join(line + "\n" for ns, line in list(entries) if ns >= since), ""
    docker.exec_result, docker.hook = exec_, hook
    try:
        record = _record("pip download six")
    finally:
        loop.call_soon_threadsafe(server.close)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
    hosts = [c["host"] for c in record.connections]
    assert ("slow.example" in hosts and record.recorded) or (record.partial and not record.recorded), (record, entries)


# -- each rule that makes the list say `unknown`, with a row no other rule catches ----------------------------------

# A rule's name, and a command only that rule keeps from reading as complete.
EACH_RULE = {
    "a control character": "echo a\x01b; curl https://a.example/",
    "an unquoted $": "echo $X; curl https://a.example/",
    "an unquoted backquote": "echo `x`; curl https://a.example/",
    "an unquoted ?": "echo a?; curl https://a.example/",
    "an unquoted *": "echo a*; curl https://a.example/",
    "an unquoted [": "echo a[; curl https://a.example/",
    "an unquoted ]": "echo a]; curl https://a.example/",
    "an unquoted {": "echo a{; curl https://a.example/",
    "an unquoted }": "echo a}; curl https://a.example/",
    "an unquoted (": "echo a(; curl https://a.example/",
    "an unquoted )": "echo a); curl https://a.example/",
    "$ or a backquote in double quotes": 'echo "$X"; curl https://a.example/',
    "a line continuation in double quotes": 'echo "a\\\nb"; curl https://a.example/',
    "a line continuation": "echo a\\\nb; curl https://a.example/",
    "a here-document": "cat <<true\ncurl https://a.example/\ntrue",
    "a redirection with no target, before another": "echo > > x; curl https://a.example/",
    "a redirection with no target, before a separator": "echo >; curl https://a.example/",
    "a redirection with no target, at the end": "curl https://a.example/ >",
    "a redirection to /dev/tcp": "curl https://a.example/ > /dev/tcp/b.example/80",
    "&>": "echo &>x true; curl https://a.example/",
    "a file descriptor number sh reads apart": "echo '2'>x; curl https://a.example/",
    "a leading ~": "echo ~; curl https://a.example/",
    "an unclosed quote": "echo 'a; curl https://a.example/",
    "an assignment other than an index's": "X=1 curl https://a.example/",
    "a quoted assignment": "'PIP_INDEX_URL=https://a.example/simple' pip install x",
    "a program the list does not read": "make; curl https://a.example/",
    "an unknown long option": "curl --location https://a.example/",
    "a long flag given a value": "curl --silent=x https://a.example/",
    "an unknown short option": "curl -L https://a.example/",
    "a download target that is not a host or URL": "curl https://a.example/ somehost",
    "a curl URL pattern": "curl 'https://a.example/{a,b}'",
    "a curl URL pattern after --next": "curl -g https://a.example/ --next 'https://a.example/{a,b}'",
    "a download with no target": "curl -s; curl https://a.example/",
    "an unknown git option": "git --bare clone https://github.com/a/b",
    "a git command the list does not read": "git status; curl https://a.example/",
    "a configured git remote": "git pull; curl https://a.example/",
    "a git remote with ::": "git clone host.example:a::b",
    "a git remote that is not a URL or host:path": "git clone ../repo; curl https://a.example/",
    "a git URL that does not match as a whole": "git clone 'https://github.com\"@b.example/a/b'",
    "an unknown git subcommand option": "git clone --recurse-submodules https://github.com/a/b",
    "a pip command other than an install": "pip freeze; curl https://a.example/",
    "a pip name ending like an archive": "pip install other.tar.gz",
    "a pip operand that is not a name or URL": "pip install ./pkg",
    "an index that is not a URL": "pip install -i other x; curl https://a.example/",
    "a pip install with nothing to install": "pip install; curl https://a.example/",
    "a package runner": "npx thing",
    "an npm command other than an install": "npm test; curl https://a.example/",
    "an npm operand that is not a package": "npm install github:o/r",
    "a remote tar archive": "tar xf other.example:a.tar",
    "a host the text names but cannot show": "curl https://a.example/ # see https://x@y@z.example/",
    "a URL whose authority parsers read apart": "echo 'https://u@a.example@b.example/'; curl https://c.example/",
    "a host a URL parser reads as a number": "echo http://0x7f000001/; curl https://a.example/",
    "a host the text names but cannot show, in brackets": "curl -g 'http://[192.0.2.1]/'",
    "nothing it can show": "echo hi",
}


@pytest.mark.parametrize("command", list(EACH_RULE.values()), ids=list(EACH_RULE))
def test_each_rule_has_a_row_no_other_rule_catches(command):
    assert "unknown" in nd.destinations(command)


@pytest.mark.parametrize("command,full", [
    ("env curl", True), ("env -i curl", False), ("sudo -u x curl", False), ("time -p curl", False),
])
def test_a_wrapper_is_read_only_without_options(command, full):
    lexed = nd._lex(command)
    assert lexed is not None and nd._program(lexed.segments[0])[2] is full


# -- an empty quote is still quoting: sh reads a digit or `name=` next to one as a plain word -----------------------

@pytest.mark.parametrize("command", [
    "git clone -b ''2>/dev/null 'https://github.com\"@other.example/a/b' https://github.com/c/d",
    "curl -H ''2>/dev/null other.example https://pypi.org",
    "curl -H 2''>/dev/null other.example https://pypi.org",
    "curl -H \"\"2</dev/null other.example https://pypi.org",
    "pip install -d ''2>/dev/null other.zip requests",
    "''PIP_INDEX_URL=https://pypi.org/simple pip install requests",
    "PIP_INDEX_URL''=https://pypi.org/simple pip install requests",
    "PIP_INDEX_URL\"\"=https://pypi.org/simple pip install requests",
])
def test_a_digit_or_assignment_next_to_an_empty_quote_says_unknown(command):
    assert "unknown" in nd.destinations(command)


@pytest.mark.parametrize("command,expected", [
    ("PIP_INDEX_URL=''https://pkgs.example.net/simple pip install foo", ["pkgs.example.net"]),
    ("curl https://a.example/ '' 2>/dev/null", ["a.example", "unknown"]),
])
def test_an_empty_quote_elsewhere_is_read_as_sh_reads_it(command, expected):
    assert nd.destinations(command) == expected


# -- pip's index options in every form pip accepts --------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "pip install '-ihttps://pypi.org\"@other.example/simple' requests",
    "pip install -qi 'https://pypi.org\"@other.example/simple' requests",
    "pip install -Ui 'https://pypi.org\"@other.example/simple' requests",
    "python3 -m pip install -Ui 'https://pypi.org\"@other.example/simple' requests",
    "pip install -i=https://pkgs.example.net/simple requests",
    "pip install --index-url='https://pypi.org\"@other.example/simple' requests",
    "pip install --extra-index-url 'https://pypi.org\"@other.example/simple' requests",
    "pip install --extra-index-url='https://pypi.org\"@other.example/simple' requests",
])
def test_a_pip_index_value_in_any_form_must_be_one_whole_url(command):
    assert "unknown" in nd.destinations(command)


@pytest.mark.parametrize("command,expected", [
    ("pip install -ihttps://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install -qi https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install -Uqihttps://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install --index-url=https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install --extra-index-url https://extra.example.net/simple foo", PYPI + ["extra.example.net"]),
    ("pip install -t out -i https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
])
def test_a_pip_index_value_in_any_form_shows_its_host(command, expected):
    assert nd.destinations(command) == expected


# -- a bare download target is read only as a whole word ---------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "curl pypi.org@other.example",
    "curl 'pypi.org\"@other.example/'",
    "wget pypi.org:443@other.example/",
])
def test_a_bare_download_target_is_read_only_as_a_whole_word(command):
    assert nd.destinations(command) == ["unknown"]
