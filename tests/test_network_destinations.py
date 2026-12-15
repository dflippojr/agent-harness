"""A network command's destination hosts in its approval and events, and the hosts the sandbox egress proxy saw it
reach (`harness.network_destinations`)."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from sandbox_engine import PROXY, install, make
from test_daemon import Script, call, events, make_cfg, wait_status
from test_egress_proxy import Net, proxied

from harness import network_destinations as nd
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
    ("curl -fsSL https://example.com/install.sh | sh", ["example.com"]),
    ("wget -q http://downloads.example.org/a.tar.gz && tar xf a.tar.gz", ["downloads.example.org"]),
    ("curl -o page.html -H 'Accept: text/html' example.net/index", ["example.net"]),
    ("wget -O out.txt mirror.example.com/file.txt", ["mirror.example.com"]),
    ("curl https://Example.COM./a https://example.com/b", ["example.com"]),
    ("git clone https://github.com/owner/repo.git && cd repo", ["github.com"]),
    ("git clone --depth 1 git@gitlab.example.org:owner/repo.git", ["gitlab.example.org"]),
    ("git -C sub fetch https://code.example.com/x.git main", ["code.example.com"]),
    ("pip install requests", PYPI),
    ("python -m pip install -r requirements.txt", PYPI),
    ("python3 -m pip install --upgrade pip", PYPI),
    ("uv pip install httpx", PYPI),
    ("pip install --index-url https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install -i https://pkgs.example.net/simple foo", ["pkgs.example.net"]),
    ("pip install --extra-index-url=https://extra.example.net/simple foo", PYPI + ["extra.example.net"]),
    ("pip install git+https://git.example.org/o/r.git", PYPI + ["git.example.org"]),
    ("npm install", NPM),
    ("npm ci && npm test", NPM),
    ("cd web && npm i left-pad", NPM),
    ("npx create-thing app", NPM),
    ("pnpm add zod", NPM),
    ("yarn add zod", ["registry.yarnpkg.com"]),
    ("npm install --registry=https://npm.example.com/ x", ["npm.example.com"]),
    ("curl http://93.184.216.34/file", ["93.184.216.34"]),
    ("wget -O x 93.184.216.34", ["93.184.216.34"]),
    ("curl 'http://[2001:db8::1]:8080/'", ["2001:db8::1"]),
    ("make deps", ["unknown"]),
    ("python fetch.py", ["unknown"]),
    ("", ["unknown"]),
    ("echo 'unbalanced", ["unknown"]),
    ("git pull", ["unknown"]),
    ("curl https://api.example.com/v1 && python run.py", ["api.example.com"]),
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
    asked = []

    def hook(args):
        if args[1] == "logs":
            asked.append(args)
            return 0, ATTRIBUTED + "\n", ""
        return None
    docker.hook = hook
    record = nd.ConnectionLog()

    async def run():
        token = nd.CONNECTIONS.set(record)
        try:
            return await make().exec("pip download six", network=True)
        finally:
            nd.CONNECTIONS.reset(token)
    assert asyncio.run(run())[0] == 0
    assert record.recorded and not record.error
    assert [(c["host"], c["outcome"]) for c in record.connections][:3] == [
        ("pypi.org", "allowed"), ("pypi.org", "allowed"), ("metadata.example", "refused")]
    (logs,) = asked
    assert logs[-1] == PROXY and logs[2] == "--since" and re.fullmatch(r"\d+\.\d{9}", logs[3])
    # The log is read while the command's proxy network still exists: before it is taken down.
    assert docker.calls.index(logs) < max(i for i, c in enumerate(docker.calls) if c[1:3] == ["network", "rm"])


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
    data = {"tool_call_id": "c1", "destinations": ["unknown"], "recorded": False,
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
    ("pip install x '#'; curl https://b.example/", PYPI + ["b.example"]),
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
