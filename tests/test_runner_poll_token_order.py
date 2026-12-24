"""A runner's token is checked before its poll is read or decoded, with the results route's one answer to a refusal
(tests/test_runner_result_token_order.py): nothing in it tells a configured runner from an unknown one. The runner, and
one installed before that answer, waits and says to check the token. Synthetic data only.
"""
from __future__ import annotations

import json
import sys
import urllib.error
from email.message import Message
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import body_limit
from harness.api import create_app
from harness_modules.runners import service
from old_mac_runner import OldRunner
from test_module_runners import runner_manager
from test_request_body_streaming import JSON_LIMIT, _owner, assert_too_large, padded, send_body

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402

RIGHT = b"Bearer already-paired"  # the token runner_manager sets up for `mac`
NAMES = ("mac", "missing")        # a configured runner and an unknown one
WRONG = {"wrong": b"Bearer not-the-token", "not ASCII": b"Bearer already-pair\xe9d", "empty": b"Bearer ",
         "missing": None}
POLL = b'{"instance": "i", "inflight": [], "info": {"protocol": 3}}'


@pytest.fixture
def runners(tmp_path, monkeypatch):
    """(client, app, decoded): `decoded` collects the size of every JSON body the routes decode."""
    decoded: list[int] = []
    loads = body_limit.loads_body

    def counted(raw):
        decoded.append(len(raw))
        return loads(raw)

    monkeypatch.setattr(body_limit, "loads_body", counted)
    monkeypatch.setattr(service, "POLL_HOLD_SECONDS", 0)
    m = runner_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        yield client, app, decoded
    m.db.close()


def poll(client, app, name: str, token: bytes | None, body: bytes, *, declared: bool = True):
    """The local owner token takes a request without a bearer past the loopback guard, to the route itself."""
    bearer = () if token is None else ((b"authorization", token),)
    return send_body(client, app, f"/runners/{name}/poll", body, declared=declared, chunk=64 * 1024,
                     headers=(*_owner(app), *bearer))


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
@pytest.mark.parametrize("token", WRONG.values(), ids=WRONG.keys())
@pytest.mark.parametrize("name", NAMES)
def test_a_poll_without_the_runners_token_is_refused_unread(runners, name, token, declared):
    client, app, decoded = runners
    status, body, pulled = poll(client, app, name, token, padded(POLL, JSON_LIMIT), declared=declared)
    assert decoded == [], f"the Server decoded a body of {decoded} bytes before it checked the token"
    assert pulled == 0, f"the Server read {pulled} bytes before it checked the token"
    assert status == 404 and json.loads(body)["detail"] == "unknown runner", body[:300]
    state = app.state.manager.hub.state["mac"]
    assert not state.last_seen and not state.instance, "a refused poll must not make the runner look online"


@pytest.mark.parametrize("sent", [POLL, b"{", b"{}", padded(POLL, 2 * JSON_LIMIT)],
                         ids=["valid", "not JSON", "not a poll", "over the limit"])
@pytest.mark.parametrize("token", [*WRONG.values(), RIGHT], ids=[*WRONG.keys(), "another runner's"])
def test_the_refusal_is_the_same_for_a_configured_and_an_unknown_name(runners, token, sent):
    """Status and body, for any body sent. The right token of `mac` is a wrong one for every other name."""
    client, app, _ = runners
    known = poll(client, app, "mac", WRONG["wrong"] if token == RIGHT else token, sent)
    unknown = poll(client, app, "missing", token, sent)
    assert known == unknown
    assert known[0] == 404


def test_a_token_that_changes_while_the_poll_arrives_is_refused(runners, tmp_path, monkeypatch):
    client, app, _ = runners
    loads = body_limit.loads_body

    def rotated(raw):
        (tmp_path / "runner.token").write_text("a-new-token", encoding="utf-8")
        return loads(raw)

    monkeypatch.setattr(body_limit, "loads_body", rotated)
    status, body, _ = poll(client, app, "mac", RIGHT, POLL)
    assert status == 404 and json.loads(body)["detail"] == "unknown runner", body[:300]


def test_the_runner_itself_keeps_the_default_body_limit(runners):
    """Guard. A poll of up to 1 MiB is answered; a longer one is the 413 that names the limit, unread if declared."""
    client, app, decoded = runners
    status, body, _ = poll(client, app, "mac", RIGHT, padded(POLL, JSON_LIMIT))
    assert status == 200 and json.loads(body) == {"requests": [], "keep_awake": False}, body[:300]
    assert decoded == [JSON_LIMIT]
    status, body, pulled = poll(client, app, "mac", RIGHT, padded(POLL, JSON_LIMIT + 1))
    assert_too_large(status, body, JSON_LIMIT)
    assert pulled == 0


@pytest.mark.parametrize("bearer", ["Bearer already-paired", "Bearer not-the-token"], ids=["right token", "wrong token"])
def test_a_refused_poll_is_logged_without_the_name_from_the_url(runners, caplog, bearer):
    client, _, _ = runners
    with caplog.at_level("WARNING", logger="harness.runners"):
        r = client.post("/runners/no-such-name/poll", content=POLL, headers={
            "Authorization": bearer, "Content-Type": "application/json"})
    assert r.status_code == 404
    [line] = [r.getMessage() for r in caplog.records if r.name == "harness.runners"]
    assert "unknown runner" in line and "no-such-name" not in line


class LiveClient:
    """The runner's HTTP client over the app under test: an error status is raised as urllib raises it."""

    def __init__(self, client, token: str):
        self.client, self.token = client, token

    def post(self, path, body, timeout):
        r = self.client.post(f"/runners/mac{path}", json=body, headers={"Authorization": f"Bearer {self.token}"})
        if r.status_code >= 400:
            raise urllib.error.HTTPError(path, r.status_code, r.text, Message(), None)
        return r.json()


class Info:
    def info(self):
        return {"protocol": 3}


def refused_poll(runner, caplog) -> tuple[str, float]:
    with caplog.at_level("WARNING"):
        response, wait, _ = runner.poll_once(1.0)
    assert response is None
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("poll refused")]
    return line, wait


def test_the_runner_says_to_check_the_token_after_a_refused_poll(runners, caplog):
    client, _, _ = runners
    line, wait = refused_poll(harness_runner.Runner(LiveClient(client, "not-the-token"), Info()), caplog)
    assert "HTTP 404" in line and "check the token" in line
    assert wait == 60


def test_the_runner_says_to_check_the_token_after_an_older_servers_401(caplog):
    """Guard: a Server from before the one answer refuses a wrong token with a 401."""
    class Older:
        def post(self, path, body, timeout):
            raise urllib.error.HTTPError(path, 401, "bad runner token", Message(), None)

    line, wait = refused_poll(harness_runner.Runner(Older(), Info()), caplog)
    assert "HTTP 401" in line and "check the token" in line
    assert wait == 60


def test_an_older_runner_waits_a_minute_and_logs_the_refusal(runners, caplog):
    """A runner that knows only the 401 for a wrong token."""
    client, _, _ = runners
    line, wait = refused_poll(OldRunner(LiveClient(client, "not-the-token"), Info()), caplog)
    assert line == "poll refused: HTTP 404"
    assert wait == 60
