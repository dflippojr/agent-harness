"""uvicorn's log lines keep a request's path and status, and hold no stream ticket, sign-in answer or approval link."""

from __future__ import annotations

import http.client
import io
import logging
import re
import sys
import threading
import time

import pytest
import uvicorn

from harness import __main__ as daemon_main
from harness import log_codes
from harness.local_owner import HEADER
from harness.manager import Manager
from test_browser_pairing import ORIGIN
from test_daemon import make_cfg
from waits import scaled

LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error", "uvicorn.asgi")


@pytest.fixture
def uvicorn_loggers():
    """uvicorn sets its loggers up for the whole process: put them back for the tests after this one."""
    kept = {name: {k: list(v) if isinstance(v, list) else v for k, v in vars(logging.getLogger(name)).items()
                   if k in ("handlers", "filters", "level", "propagate")} for name in LOGGERS}
    yield
    for name, state in kept.items():
        logger = logging.getLogger(name)
        logger.setLevel(state["level"])
        logger.handlers[:], logger.filters[:], logger.propagate = state["handlers"], state["filters"], state["propagate"]


@pytest.fixture
def daemon(tmp_path, monkeypatch, uvicorn_loggers):
    """`python -m harness` as its main() starts it, on a free port: its Manager, and what uvicorn's handlers write."""
    started, log = {}, io.StringIO()

    def run(app, **options):
        # Config sets uvicorn's logging up, after the app is made.
        server = uvicorn.Server(uvicorn.Config(app, **{**options, "port": 0, "timeout_graceful_shutdown": 1}))
        for name in LOGGERS:
            for handler in logging.getLogger(name).handlers:
                handler.setStream(log)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        started.update(server=server, thread=thread)

    def manager(cfg):
        started["manager"] = m = Manager(cfg)
        m._spawn = lambda sid, **_: None  # sessions never run
        return m

    monkeypatch.setattr(daemon_main.uvicorn, "run", run)
    monkeypatch.setattr(daemon_main, "Manager", manager)
    monkeypatch.setattr(daemon_main.config_mod, "load", lambda *_: make_cfg(tmp_path))
    monkeypatch.setattr(sys, "argv", ["harness"])
    daemon_main.main()
    server, thread, m = started["server"], started["thread"], started["manager"]
    end = time.monotonic() + scaled(30)
    while not server.started:
        assert thread.is_alive() and time.monotonic() < end, "the Server did not start"
        time.sleep(0.02)
    m.cfg.port = server.servers[0].sockets[0].getsockname()[1]
    yield m, log
    server.should_exit = True
    thread.join(scaled(30))
    assert not thread.is_alive()


def ask(m: Manager, method: str, path: str, **headers) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", m.cfg.port, timeout=scaled(30))
    try:
        connection.request(method, path, body=headers.pop("body", None), headers=headers)
        answer = connection.getresponse()
        answer.read()
        return answer.status
    finally:
        connection.close()


def lines_after(log: io.StringIO, start: int, count: int) -> str:
    end = time.monotonic() + scaled(10)
    while log.getvalue().count("HTTP/1.1", start) < count and time.monotonic() < end:
        time.sleep(0.02)  # an answer may arrive before its line is written
    return log.getvalue()[start:]


def test_the_access_log_of_the_daemon_holds_no_ticket(daemon):
    m, log = daemon
    key, token = m.db.main.credentials.create_api_key("browser", "sessions", "app", [ORIGIN])

    assert ask(m, "POST", "/api/v1/sessions", body='{"prompt": "x"}', Origin=ORIGIN,
               Authorization=f"Bearer {token}", **{"Content-Type": "application/json"}) == 201
    sid = m.db.app_session_ids(key["id"])[0]
    ticket, _ = m.db.credentials.create_stream_ticket(key["id"], sid, ORIGIN, 3600)
    stream, unknown = f"/api/v1/sessions/{sid}/events", "made-up-ticket"
    asked = [
        ("GET", f"{stream}?ticket={ticket}&follow=false", 200, f"{stream}?ticket=[redacted]&follow=false"),
        ("GET", f"{stream}?follow=false&ticket={ticket}", 200, f"{stream}?follow=false&ticket=[redacted]"),
        ("GET", f"{stream}?follow=false&%74icket={ticket}", 200, f"{stream}?follow=false&%74icket=[redacted]"),
        ("GET", f"{stream}?ticket={unknown}&ticket={ticket}&follow=false", 200,
         f"{stream}?ticket=[redacted]&ticket=[redacted]&follow=false"),
        ("GET", f"{stream}?ticket={unknown}", 401, f"{stream}?ticket=[redacted]"),
        ("GET", f"{stream}/?ticket={ticket}", 401, f"{stream}/?ticket=[redacted]"),
        ("POST", f"{stream}?after=1&ticket={ticket}", 401, f"{stream}?after=1&ticket=[redacted]"),
        ("GET", f"/sessions/{sid}/events?ticket={ticket}", 401, f"/sessions/{sid}/events?ticket=[redacted]"),
    ]
    start = len(log.getvalue())
    assert [ask(m, method, path, Origin=ORIGIN) for method, path, _, _ in asked] == [status for _, _, status, _ in asked]
    written = lines_after(log, start, len(asked))
    assert ticket not in written and unknown not in written
    lines = re.findall(r'"(\S+) (\S+) HTTP/1\.1" (\d+)', written)
    assert lines == [(method, shown.replace(sid, log_codes.code(sid)), str(status)) for method, _, status, shown in asked]


def test_the_access_log_of_the_daemon_holds_no_sign_in_answer_and_no_approval_link(daemon, monkeypatch):
    m, log = daemon
    link, code, taps = "Made-Up_Link-0123456789abcdefghi", "made-up-code", []
    monkeypatch.setattr(m, "decide_by_token", lambda token, approve: taps.append((token, approve))
                        or {"id": "made-up", "status": "approved" if approve else "denied"})
    owner = {HEADER: m.local_owner_token}
    callback = "/auth/google/callback"
    asked = [
        # What the route takes, in each spelling that reaches it
        ("POST", f"/a/{link}/approve", owner, 200, "/a/[redacted]/approve"),
        ("POST", f"/a/{link}/deny", owner, 200, "/a/[redacted]/deny"),
        ("POST", f"/%61/{link}/approve", owner, 200, "/%61/[redacted]/approve"),
        ("POST", f"/a%2F{link}%2fapprove", owner, 200, "/a%2F[redacted]%2fapprove"),
        ("POST", f"/a/%4D{link[1:]}/approve", owner, 200, "/a/[redacted]/approve"),
        ("POST", f"/a/{link}/approve?from=phone", owner, 200, "/a/[redacted]/approve?from=phone"),
        # Refused requests
        ("POST", f"/a/{link}/approve", {}, 401, "/a/[redacted]/approve"),
        ("POST", f"/a/{link}/other", owner, 404, "/a/[redacted]/other"),
        ("POST", f"/a/{link}/approve/", owner, 405, "/a/[redacted]/approve/"),
        ("POST", f"/a/{link}", owner, 405, "/a/[redacted]"),
        ("POST", f"//a/{link}/approve", owner, 405, "//a/[redacted]/approve"),
        ("GET", f"{callback}?code={code}&state=x", owner, None, f"{callback}?[redacted]"),
        ("GET", f"/auth/google/c%61llback?code={code}&state=x", owner, None, "/auth/google/c%61llback?[redacted]"),
        ("GET", f"/auth%2Fgoogle/callback?code={code}&state=x", owner, None, "/auth%2Fgoogle/callback?[redacted]"),
    ]
    start = len(log.getvalue())
    answers = [ask(m, method, path, **headers) for method, path, headers, _, _ in asked]
    assert answers[:-3] == [status for _, _, _, status, _ in asked[:-3]]
    assert len(set(answers[-3:])) == 1  # each spelling of the callback gets the same answer
    assert taps == [(link, True), (link, False), *[(link, True)] * 4]
    written = lines_after(log, start, len(asked))
    lines = re.findall(r'"(\S+) (\S+) HTTP/1\.1" (\d+)', written)
    assert lines == [(method, shown, str(status))
                     for (method, _, _, _, shown), status in zip(asked, answers, strict=True)]
    assert link not in written and link[1:] not in written and code not in written


def test_a_refused_websocket_and_a_whole_line_hold_no_ticket():
    from harness.log_redaction import RedactQuery
    socket = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, '%s - "WebSocket %s" 403',
                               ("127.0.0.1:1", "/api/v1/sessions/a/events?ticket=s3cr3t"), None)
    line = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1,
                             'bad request "GET /api/v1/sessions/a/events?after=1&ticket=s3cr3t HTTP/1.1"', (), None)
    for record in (socket, line):
        assert RedactQuery().filter(record) is True
        assert "s3cr3t" not in record.getMessage() and "/api/v1/sessions/a/events?" in record.getMessage()


def test_what_holds_no_secret_stays_as_it_is():
    from harness.log_redaction import redact
    for value in ("/api/v1/sessions?limit=5&q=ticket", "/a?tickets=1&my_ticket=2", "/a?ticket", "/ticket=1", "?", "", 200,
                  None, "Is it done? Yes & no", "/a", "/a/", "/api/v1/a/b", "/files/a/b/approve", "/assets/a.js",
                  "started  in /srv/a/b"):
        assert redact(value) == value
