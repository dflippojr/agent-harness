"""A runner's result that is too large for the results route is answered once, with a small failure that names the limit.

The real runner client talks to the Server under test: `urlopen` hands its requests to a TestClient and raises an
error status as urllib does. Synthetic data only.
"""
from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
from contextlib import nullcontext
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from harness.api import create_app
from harness.fileops import FileOps, ToolError
from harness_modules.runners import routes, service
from mac_runner_support import answer_inline
from old_mac_runner import OldClient, OldRunner
from test_module_runners import runner_manager

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402

LIMIT = 16 * 2**20
SID = "0123456789"
READ = {"path": "big.txt"}


class Mac:
    """A Server and a runner's real client. `sent` holds (path, body bytes, status) of every request."""

    def __init__(self, client, app):
        self.client, self.hub, self.sent, self.ran = client, app.state.manager.hub, [], []
        self.value: object = None

    def urlopen(self, request, timeout):
        path = request.full_url.removeprefix("https://tower.example")
        r = self.client.post(path, content=request.data, headers=dict(request.header_items()))
        self.sent.append((path.rsplit("/", 1)[-1], len(request.data), r.status_code))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, r.status_code, r.text, Message(), None)
        return nullcontext(SimpleNamespace(read=lambda: r.content))

    def runner(self, cls=harness_runner.Runner, client=harness_runner.Client):
        def handle(rid, op, params):
            self.ran.append(rid)
            return self.value
        executor = SimpleNamespace(info=lambda: {"protocol": 3}, handle=handle)
        return cls(client("https://tower.example", "mac", "already-paired"), executor)

    def read(self):
        """The agent's read_file on the runner, waiting for its answer."""
        async def queue():
            task = asyncio.create_task(service.RemoteWorkspace(self.hub, "mac", SID, 1000).call("read_file", READ))
            await asyncio.sleep(0)
            return task
        return self.client.portal.call(queue)

    def outcome(self, task):
        async def result():
            return await asyncio.wait_for(task, 10)
        return self.client.portal.call(result)

    def results(self):
        return [(size, status) for path, size, status in self.sent if path == "results"]


@pytest.fixture
def mac(tmp_path, monkeypatch):
    answer_inline(monkeypatch)
    monkeypatch.setattr(service, "POLL_HOLD_SECONDS", 0)
    monkeypatch.setattr(service, "REDELIVER_SECONDS", -1)  # a request that is not in flight is repeated at once
    m = runner_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        mac = Mac(client, app)
        monkeypatch.setattr(harness_runner.urllib.request, "urlopen", mac.urlopen)
        yield mac
    m.db.close()


def poll_and_answer(runner) -> int:
    """One poll, and every request in it answered. Returns how many the Server handed out."""
    response, _, _ = runner.poll_once(1.0)
    for request in response["requests"]:
        runner.dispatch(request)
    return len(response["requests"])


def test_a_result_over_the_limit_is_answered_once_with_a_failure_that_names_it(mac):
    runner, task = mac.runner(), mac.read()
    mac.value = "x" * (LIMIT + 1)
    assert poll_and_answer(runner) == 1
    assert task.done(), f"the agent has no answer after {mac.results()}"
    with pytest.raises(ToolError, match="16 MiB"):
        mac.outcome(task)
    [(size, status)] = mac.results()  # what is known to be too large is never sent
    assert size < 1000 and status == 200
    assert poll_and_answer(runner) == 0
    assert len(mac.ran) == 1


def test_a_result_the_server_finds_too_large_is_answered_with_a_failure(mac, monkeypatch):
    """A Server with a lower limit than the runner knows. The failure replaces the result in the runner's memory."""
    monkeypatch.setattr(routes, "RUNNER_BODY_LIMIT", 2000)
    runner, task = mac.runner(), mac.read()
    mac.value = "x" * 5000
    assert poll_and_answer(runner) == 1
    assert [status for _, status in mac.results()] == [413, 200]
    with pytest.raises(ToolError, match="too large"):
        mac.outcome(task)
    assert poll_and_answer(runner) == 0
    [kept] = runner.results.values()
    assert kept["ok"] is False and len(json.dumps(kept)) < 1000


def test_a_failure_the_server_finds_too_large_as_well_is_not_posted_in_a_loop(mac, monkeypatch):
    monkeypatch.setattr(routes, "RUNNER_BODY_LIMIT", 10)
    runner = mac.runner()
    mac.read()
    mac.value = "x" * 5000
    assert poll_and_answer(runner) == 1
    assert [status for _, status in mac.results()] == [413, 413]


def test_a_failure_that_is_too_large_is_cut_too(mac, monkeypatch):
    """Not only a value: an error's text may hold a command's whole output."""
    runner, task = mac.runner(), mac.read()

    def fail(rid, op, params):
        raise harness_runner.OpError("x" * (LIMIT + 1), "tool")

    monkeypatch.setattr(runner.executor, "handle", fail)
    assert poll_and_answer(runner) == 1
    with pytest.raises(ToolError, match="16 MiB"):
        mac.outcome(task)


def test_a_result_at_the_limit_is_sent_whole(mac):
    """Guard. The runner and the Server count the same bytes."""
    assert routes.RUNNER_BODY_LIMIT == LIMIT
    runner, task = mac.runner(), mac.read()
    around = len(json.dumps({"id": "0" * 12, "ok": True, "value": ""}))
    mac.value = "x" * (LIMIT - around)
    assert poll_and_answer(runner) == 1
    assert mac.results() == [(LIMIT, 200)]
    assert mac.outcome(task) == mac.value


def test_an_older_runner_still_posts_the_large_result_again(mac):
    """Guard. What a runner does that was installed before: the Server refuses it, unread, each time."""
    runner, task = mac.runner(OldRunner, OldClient), mac.read()
    mac.value = "x" * (LIMIT + 1)
    assert [poll_and_answer(runner), poll_and_answer(runner)] == [1, 1]
    assert [status for _, status in mac.results()] == [413, 413]
    assert not task.done() and len(mac.ran) == 1
    mac.client.portal.call(task.cancel)


# The first line of a file read

def reader(tmp_path, text: str) -> FileOps:
    (tmp_path / "f.txt").write_text(text, encoding="utf-8")
    return FileOps(tmp_path, 1000)  # a read's budget is 8000 characters


def test_the_first_line_of_a_read_is_cut_at_the_reads_budget(tmp_path):
    text = reader(tmp_path, "y" * 20_000 + "\nsecond\n").read_file("f.txt")
    first, *rest = text.split("\n")
    assert first == "1\t" + "y" * 7998
    assert rest == ["... (line 1 is cut: 7998 of 20000 characters shown)",
                    "... (2 lines total; continue with start_line=2)"]


def test_a_long_line_further_down_is_cut_when_a_read_starts_there(tmp_path):
    """The read before it stops in front of it, as before. The last line says that it is cut, too."""
    files = reader(tmp_path, "one\n" + "z" * 9000)
    assert files.read_file("f.txt") == "1\tone\n... (2 lines total; continue with start_line=2)"
    assert files.read_file("f.txt", start_line=2) == (
        "2\t" + "z" * 7998 + "\n... (line 2 is cut: 7998 of 9000 characters shown)")


@pytest.mark.parametrize("length", [7997, 7998])
def test_a_first_line_within_the_budget_is_whole(tmp_path, length):
    """Guard."""
    assert reader(tmp_path, "y" * length).read_file("f.txt") == "1\t" + "y" * length
