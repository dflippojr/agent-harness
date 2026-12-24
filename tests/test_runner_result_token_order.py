"""A runner's token is checked before the result it posts is read or decoded.

A result may be 16 MiB, far more than any other JSON body, so only a caller with that runner's token gets that far. Any
other caller gets one answer, whatever name it asks for: nothing in it tells a configured runner from an unknown one.
Requests go straight to the ASGI app (tests/test_request_body_streaming.py), which counts the bytes the Server pulled.
Synthetic data only.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import urllib.error
from email.message import Message
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import body_limit
from harness.api import create_app
from harness.fileops import OUTPUT_CAP, cap_command_output
from harness_modules.runners import service
from harness_modules.runners.routes import RUNNER_BODY_LIMIT
from test_module_runners import runner_manager
from test_request_body_streaming import MIB, _owner, send_body

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402

RIGHT = b"Bearer already-paired"  # the token runner_manager sets up for `mac`
NAMES = ("mac", "missing")        # a configured runner and an unknown one
WRONG = {"wrong": b"Bearer not-the-token", "not ASCII": b"Bearer already-pair\xe9d", "empty": b"Bearer ",
         "missing": None}


@pytest.fixture
def runners(tmp_path, monkeypatch):
    """(client, app, decoded): `decoded` collects the size of every JSON body the routes decode."""
    decoded: list[int] = []
    loads = body_limit.loads_body

    def counted(raw):
        decoded.append(len(raw))
        return loads(raw)

    monkeypatch.setattr(body_limit, "loads_body", counted)
    m = runner_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        yield client, app, decoded
    m.db.close()


def many_items(total: int) -> bytes:
    """A valid result of about `total` bytes whose value is a list of small items: the costliest kind to decode."""
    return b'{"id": "no-request", "ok": true, "value": [' + b"0," * (total // 2) + b"0]}"


def post(client, app, name: str, token: bytes | None, body: bytes, *, declared: bool = True):
    """The local owner token takes a request without a bearer past the loopback guard, to the route itself."""
    bearer = () if token is None else ((b"authorization", token),)
    return send_body(client, app, f"/runners/{name}/results", body, declared=declared, chunk=64 * 1024,
                     headers=(*_owner(app), *bearer))


@pytest.mark.parametrize("declared", [True, False], ids=["with Content-Length", "without Content-Length"])
@pytest.mark.parametrize("token", WRONG.values(), ids=WRONG.keys())
@pytest.mark.parametrize("name", NAMES)
def test_a_large_result_without_the_runners_token_is_refused_unread(runners, name, token, declared):
    client, app, decoded = runners
    status, body, pulled = post(client, app, name, token, many_items(4 * MIB), declared=declared)
    assert decoded == [], f"the Server decoded a body of {decoded} bytes before it checked the token"
    assert pulled == 0, f"the Server read {pulled} bytes before it checked the token"
    assert status == 404 and json.loads(body)["detail"] == "unknown runner", body[:300]


@pytest.mark.parametrize("sent", [b'{"id": "no-request", "ok": true}', b"{", b"{}", many_items(RUNNER_BODY_LIMIT)],
                         ids=["valid", "not JSON", "not a result", "over the limit"])
@pytest.mark.parametrize("token", [*WRONG.values(), RIGHT], ids=[*WRONG.keys(), "another runner's"])
def test_the_refusal_is_the_same_for_a_configured_and_an_unknown_name(runners, token, sent):
    """Status and body, for any body sent. The right token of `mac` is a wrong one for every other name."""
    client, app, _ = runners
    known = post(client, app, "mac", WRONG["wrong"] if token == RIGHT else token, sent)
    unknown = post(client, app, "missing", token, sent)
    assert known == unknown
    assert known[0] == 404


def test_a_token_that_changes_while_the_result_arrives_is_refused(runners, tmp_path, monkeypatch):
    """The handler checks again, with the same answer: an upload may outlast the token it started with."""
    client, app, _ = runners
    loads = body_limit.loads_body

    def rotated(raw):
        (tmp_path / "runner.token").write_text("a-new-token", encoding="utf-8")
        return loads(raw)

    monkeypatch.setattr(body_limit, "loads_body", rotated)
    status, body, _ = post(client, app, "mac", RIGHT, b'{"id": "no-request", "ok": true}')
    assert status == 404 and json.loads(body)["detail"] == "unknown runner", body[:300]


def test_the_largest_command_output_still_posts(runners):
    """Guard. A runner's largest capped result is a command's output: OUTPUT_CAP characters, each up to 12 bytes in the
    ASCII JSON the runner sends (Executor.run_sandboxed and Client.post in macrunner/harness_runner.py)."""
    client, app, decoded = runners
    hub = app.state.manager.hub
    output = cap_command_output("\U0001f600" * (OUTPUT_CAP + 1), OUTPUT_CAP) + "\n[command timed out after 1800s]"
    value = {"code": 124, "output": output}

    async def queue() -> tuple[str, asyncio.Task]:
        task = asyncio.create_task(hub.call("mac", "shell", {}))
        await asyncio.sleep(0)
        return next(iter(hub.state["mac"].requests)), task

    async def result(task):
        return await task

    rid, task = client.portal.call(queue)
    sent = json.dumps({"id": rid, "ok": True, "value": value}).encode("utf-8")
    assert 11 * MIB < len(sent) < RUNNER_BODY_LIMIT
    status, body, pulled = post(client, app, "mac", RIGHT, sent)
    assert status == 200 and json.loads(body) == {"accepted": True}, body[:300]
    assert pulled == len(sent) and decoded == [len(sent)]
    assert client.portal.call(result, task) == value


def test_an_unreadable_token_file_answers_like_an_unknown_name(runners, tmp_path):
    """A token file that is not UTF-8 text holds no token: nobody gets in, and the answer stays the same."""
    client, app, decoded = runners
    (tmp_path / "runner.token").write_bytes(b"\xff\xfe\x00not text")
    known = post(client, app, "mac", RIGHT, b'{"id": "no-request", "ok": true}')
    assert known == post(client, app, "missing", RIGHT, b'{"id": "no-request", "ok": true}')
    assert known[0] == 404 and decoded == []


class LiveClient:
    """The runner's HTTP client over the app under test: an error status is raised as urllib raises it."""

    def __init__(self, client):
        self.client, self.statuses = client, []

    def post(self, path, body, timeout):
        r = self.client.post(f"/runners/mac{path}", json=body, headers={"Authorization": RIGHT.decode()})
        self.statuses.append((path, r.status_code))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(path, r.status_code, r.text, Message(), None)
        return r.json()


def test_a_refused_result_is_answered_from_memory_when_the_request_is_repeated(runners, tmp_path, monkeypatch):
    """The token fails while a command runs, so its result is refused. Once the token works again the Server repeats
    the request, and the runner posts the result it kept: the command runs once."""
    client, app, _ = runners
    monkeypatch.setattr(service, "POLL_HOLD_SECONDS", 0)
    monkeypatch.setattr(service, "REDELIVER_SECONDS", -1)
    token = tmp_path / "runner.token"
    ran = []

    class Executor:
        def info(self):
            return {"protocol": 3}

        def handle(self, rid, op, params):
            ran.append((op, params))
            token.write_text("another-token", encoding="utf-8")
            return {"code": 0, "output": "done"}

    runner = harness_runner.Runner(LiveClient(client), Executor())

    def poll_and_answer():
        response, _, _ = runner.poll_once(1.0)
        before = set(threading.enumerate())
        [request] = response["requests"]
        runner.dispatch(request)
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
            assert not thread.is_alive()

    async def queue():
        task = asyncio.create_task(app.state.manager.hub.call("mac", "shell", {"command": "x"}))
        await asyncio.sleep(0)
        return task

    async def result(task):
        return await asyncio.wait_for(task, 10)

    task = client.portal.call(queue)
    poll_and_answer()
    assert runner.client.statuses[-1] == ("/results", 404) and not task.done()
    token.write_text("already-paired", encoding="utf-8")
    poll_and_answer()
    assert runner.client.statuses[-1] == ("/results", 200)
    assert client.portal.call(result, task) == {"code": 0, "output": "done"}
    assert ran == [("shell", {"command": "x"})]
