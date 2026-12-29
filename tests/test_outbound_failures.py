"""Every outbound integration reports an upstream failure honestly (#733).

Each tests/outbound_registry.py entry runs against a local stub that refuses the connection, never answers, answers
4xx or 5xx, or answers 200 with a malformed or truncated body. In each case the caller must report the failure (no
`ok/sent/success: true`, the right status on the API), give up after a bounded number of attempts, and keep the
secret it sent out of the error it returns, the log, its printed output and the database.

test_every_outbound_call_site_is_registered keeps the registry complete: a new client in harness/, harness_modules/
or sdk/ fails it until the new site has an entry here.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import secrets
import socket
import threading
import time

import outbound_stub
import pytest
from outbound_registry import REGISTRY, Ctx, Outbound, Outcome
from outbound_scan import scan
from waits import LOOKS_NO_MORE, scaled

HOST_MARGIN_SECONDS = 20  # what a loaded host may add on top of the stub's own waits before a call counts as hung

LATE_SECONDS = 16  # a call that returns after 16 s: past the old per-case bound of 15 s, inside the bound now (#1217)

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


@pytest.fixture
def stub():
    # One stub per case. A shared one counted the previous case's connection against the next when its answer thread
    # ran after reset(): daemon_available connects and closes without waiting, so a loaded CI runner saw 2 hits.
    server = outbound_stub.Stub()
    yield server
    server.close()


def hang_bound(entry) -> float:
    """How long a call may run without returning before it counts as hung (#1217).

    The stub never holds a connection longer than HOLD once it has the request, and a client waits at most CONNECT_CAP
    to connect, so one attempt waits at most HOLD + CONNECT_CAP. A call may make `entry.attempts` attempts.
    HOST_MARGIN_SECONDS is what a loaded host may add on top, also between a connection and its request (the stub's
    REQUEST_WAIT). A call still running past this is not waiting on the stub.
    """
    return entry.attempts * (outbound_stub.HOLD + outbound_stub.CONNECT_CAP) + HOST_MARGIN_SECONDS


def _run(entry, ctx: Ctx, hang_seconds: float | None = None) -> Outcome:
    """Call the entry in a thread, so a call that never returns fails this test instead of hanging the suite.

    The verdict is the call's own return, whatever the host's speed: a call that returns is judged by what it returned.
    Only a call with no return within `hang_seconds` (default: hang_bound) fails as hung.
    """
    box: dict = {}
    returned = threading.Event()

    def call():
        try:
            value = entry.invoke(ctx)
            box["outcome"] = Outcome(value=asyncio.run(value) if inspect.iscoroutine(value) else value)
        except BaseException as e:  # noqa: BLE001 - SystemExit and CancelledError are outcomes here too
            box["outcome"] = Outcome(error=e)
        finally:
            returned.set()

    bound = hang_bound(entry) if hang_seconds is None else hang_seconds
    worker = threading.Thread(target=call, name=f"outbound-{entry.site}", daemon=True)
    worker.start()
    assert returned.wait(bound), f"{entry.site} never returned ({ctx.mode}): no return within {bound:g} s"
    return box["outcome"]


@pytest.mark.parametrize("mode", outbound_stub.MODES)
@pytest.mark.parametrize("entry", REGISTRY, ids=[e.site for e in REGISTRY])
def test_outbound_failure_is_reported(entry, mode, stub, tmp_path, monkeypatch, caplog, capsys, request):
    if mode in entry.xfail:  # strict: once the linked fix lands the case passes, and that fails until the mark goes
        request.applymarker(pytest.mark.xfail(strict=True, reason=entry.xfail[mode]))
    if entry.site == "harness/telemetry.py::_span_processor":
        pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    caplog.set_level(logging.INFO)
    stub.reset(mode)
    rerouted = outbound_stub.redirect(monkeypatch, stub)
    secret = f"sk-outbound-{secrets.token_hex(12)}"
    ctx = Ctx(mode=mode, stub=stub, tmp=tmp_path, monkeypatch=monkeypatch, secret=secret, caplog=caplog,
              port=outbound_stub.closed_port() if mode == "refuse" else stub.port)

    outcome = _run(entry, ctx)
    printed = capsys.readouterr()

    if isinstance(outcome.error, AssertionError):
        raise outcome.error
    if mode not in entry.ok:
        assert entry.reported(outcome), f"{entry.what} did not report the {mode} failure: {outcome.text()[:600]}"
    attempts = max(rerouted.count, stub.hits)
    assert attempts <= entry.attempts, f"{entry.what} tried {attempts} times ({mode}); the bound is {entry.attempts}"
    assert bool(rerouted.unbounded) <= bool(entry.unbounded), f"no read timeout on {rerouted.unbounded}"
    if entry.secret and mode != "refuse":
        assert stub.received(secret), "the call never sent its secret, so the leak checks below prove nothing"
    shown = {"the returned value or error": outcome.text(), "the log": caplog.text,
             "the printed output": printed.out + printed.err,
             **{f"stored text {i}": store() for i, store in enumerate(ctx.stores)}}
    for value in [secret, *ctx.secrets]:
        for where, text in shown.items():
            assert value not in text, f"{entry.what} leaked a secret into {where} ({mode})"


def _stand_in_ctx(tmp_path, monkeypatch) -> Ctx:
    return Ctx(mode="timeout", stub=None, tmp=tmp_path, monkeypatch=monkeypatch, secret="unused", port=0)


def test_a_call_that_returns_late_is_not_a_failure(tmp_path, monkeypatch):
    """The verdict on a call that returns comes from what it returned, not from how long the host took (#1217)."""
    def late(_ctx):
        time.sleep(LATE_SECONDS)
        return "reported"

    entry = Outbound(site="stand-in/late", what="a call that returns late", invoke=late)
    assert hang_bound(entry) > LATE_SECONDS, "the stand-in would be judged hung, so this case proves nothing"
    assert _run(entry, _stand_in_ctx(tmp_path, monkeypatch)).value == "reported"


def test_a_call_that_never_returns_fails_its_case(tmp_path, monkeypatch):
    """A call that never returns fails its case at the hang bound instead of hanging the suite (#1217)."""
    release = threading.Event()
    entry = Outbound(site="stand-in/hung", what="a call that never returns", invoke=lambda _ctx: release.wait())
    try:
        with pytest.raises(AssertionError, match="never returned"):
            _run(entry, _stand_in_ctx(tmp_path, monkeypatch), hang_seconds=0.5)
    finally:
        release.set()


HEAD = b"POST /v1/x HTTP/1.1\r\nHost: stub\r\nContent-Length: 11\r\n"


@pytest.mark.parametrize("first, late", [
    (b"", HEAD + b"Authorization: late-secret\r\n\r\nhello world"),
    (HEAD, b"Authorization: late-secret\r\n\r\nhello world"),
    (HEAD + b"\r\n", b"late-secret"),
], ids=["the request", "the rest of its head", "its body"])
def test_the_stub_waits_for_a_request_that_comes_late(stub, first, late):
    """On a busy computer a client can take longer than 0.3 s from its connection to its request (#1161)."""
    # An answer that came too early closes the connection. What counts is what the stub has read.
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", stub.port), scaled(10)) as client:
        client.sendall(first)
        time.sleep(0.5)
        client.sendall(late)
        client.recv(4096)
    assert stub.received("late-secret")


def test_the_stub_soon_answers_a_client_that_sends_no_http(stub, monkeypatch):
    monkeypatch.setattr(outbound_stub, "REQUEST_WAIT", LOOKS_NO_MORE)
    with socket.create_connection(("127.0.0.1", stub.port), scaled(10)) as client:
        client.sendall(b"a-nonce\tand more\n")
        assert client.recv(4096)
    assert stub.received("a-nonce")


def test_the_stub_counts_a_connection_before_its_request(stub, monkeypatch):
    """So a call that connects more often than it may is found, also when it sends nothing."""
    monkeypatch.setattr(outbound_stub, "REQUEST_WAIT", LOOKS_NO_MORE)
    with socket.create_connection(("127.0.0.1", stub.port), scaled(10)):
        end = time.monotonic() + scaled(10)
        while not stub.hits and time.monotonic() < end:
            time.sleep(0.01)
        assert stub.hits == 1


def test_every_outbound_call_site_is_registered():
    """The registry and the scan of the source name the same call sites, so their counts are equal."""
    found = scan()
    registered = [entry.site for entry in REGISTRY]
    assert len(registered) == len(set(registered)), "a site is registered twice"
    missing = sorted(set(found) - set(registered))
    stale = sorted(set(registered) - set(found))
    assert not missing, ("outbound call sites without failure-path coverage; add each to tests/outbound_registry.py:"
                         + "".join(f"\n  {site} (line {', '.join(map(str, found[site]))})" for site in missing))
    assert not stale, "registered sites the scan no longer finds (renamed or removed?): " + ", ".join(stale)
    assert len(registered) == len(found)
    print(f"outbound call sites: {len(found)} found by the scan, {len(registered)} registered")


def test_the_scan_finds_each_kind_of_client(tmp_path):
    """The scan recognises aliased imports and every client family, and names nested scopes."""
    package = tmp_path / "harness"
    package.mkdir()
    (package / "clients.py").write_text(
        "import httpx as h\nimport urllib.request\nfrom socket import create_connection\n"
        "from requests import Session\nimport asyncio\n\n"
        "def a():\n    return h.get('x')\n\n"
        "class B:\n    async def c(self):\n        async with h.AsyncClient() as client:\n            pass\n"
        "    def d(self):\n        def inner():\n            urllib.request.urlopen('x')\n        return inner\n\n"
        "def e():\n    create_connection(('h', 1))\n    Session()\n\n"
        "async def f():\n    await asyncio.open_connection('h', 1)\n\n"
        "def not_network(client: h.Client):\n    return client.get('x')\n", encoding="utf-8")
    for other in ("harness_modules", "sdk"):
        (tmp_path / other).mkdir()
    assert sorted(scan(tmp_path)) == ["harness/clients.py::B.c", "harness/clients.py::B.d.inner",
                                      "harness/clients.py::a", "harness/clients.py::e", "harness/clients.py::f"]
