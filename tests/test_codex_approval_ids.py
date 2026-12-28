"""Codex approval requests that name no thread item.

The app-server's JSON-RPC request ids start again with each process, so they cannot stand in for a tool call id: two
runs that ask about the same command without an `itemId` would share one, and the first run's decision would be
found for the second. A request without an item gets a call id of its own instead, so it is asked every time; and a
file change Codex does not describe (no item, no paths) is declined rather than shown as an empty change."""
from __future__ import annotations

import asyncio
import itertools
import time

import pytest

from harness import pattern_search
from harness.backends.codex import COMMAND_APPROVAL, FILE_APPROVAL, CodexTranslator
from harness.backends.events import PermissionRequest
from harness.manager import Manager
from harness.policy import UNDECIDED
from test_daemon import make_cfg
from waits import scaled

RULES = [{"tool": "exec_command", "action": "ask", "reason": "runs a command"}]


def _request(method: str, request_id: int = 7, **params) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method,
            "params": {"threadId": "thread-1", "turnId": "turn-1", **params}}


def _permission(translator: CodexTranslator, record: dict) -> PermissionRequest:
    [event] = translator.translate(record)
    assert isinstance(event, PermissionRequest)
    return event


class FakeCli:
    def __init__(self):
        self.answers: list[tuple[object, str]] = []

    async def respond_permission(self, request_id, behavior, _args, _message=""):
        self.answers.append((request_id, behavior))


_sessions = itertools.count(1)


@pytest.fixture
def manager(tmp_path):
    """A server that asks a person about every command and file change."""
    m = Manager(make_cfg(tmp_path, rules=[{"tool": ["exec_command", "apply_patch"], "action": "ask",
                                           "reason": "needs a person"}]))
    yield m
    m.db.close()


def _session(m: Manager, backend: str) -> str:
    """A running session of a hosted backend. Its run has an id: an approval is only ever found within its run."""
    sid = f"s-{backend}-{next(_sessions)}"
    m.db.sessions.insert_session({"id": sid, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": backend, "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {"run_id": "run-1"}})
    return sid


async def _ask(m: Manager, sid: str, cli, event: PermissionRequest, recovered: bool = False) -> asyncio.Task:
    """The runner handling one request, once it is answered or waits on a person. On a slow machine neither may happen
    in time, or the policy may run out of its own time and refuse the request: both fail here and say so, since the
    caller would take them for a card or for a rule's answer."""
    asked = f"the {event.tool} request {event.request_id}"
    waiting, seen = set(m.runner.approval_events), len(m.db.sessions.events(sid))
    task = asyncio.create_task(m.runner._permission_request(sid, cli, event, recovered=recovered))
    deadline = time.monotonic() + scaled(5)
    while not (task.done() or set(m.runner.approval_events) - waiting):
        if time.monotonic() > deadline:
            await _drop(task)
            raise AssertionError(f"{asked} was neither answered nor waiting on a person after {scaled(5):g} s")
        await asyncio.sleep(0.01)
    if task.done():
        task.result()  # a failure of the runner is the test's
        for reason in [e["data"]["reason"] for e in m.db.sessions.events(sid)[seen:] if e["type"] == "tool_call"]:
            assert not reason.startswith(UNDECIDED), f"{asked} was refused with no card: {reason}"
    return task


async def _drop(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def test_a_request_that_gets_no_card_in_time_fails_the_wait_for_it(manager, monkeypatch):
    """A slow machine can hold a request back before its card exists: that is not a request that waits on a person."""
    monkeypatch.setenv("HARNESS_TEST_TIMEOUT_SCALE", "0.02")

    async def held(*_args):
        await asyncio.Event().wait()
    monkeypatch.setattr(manager.runner.policy_checks, "decide", held)
    event = _permission(CodexTranslator(), _request(COMMAND_APPROVAL, command="ls"))
    with pytest.raises(AssertionError, match=r"exec_command request 7 was neither answered nor waiting on a person"):
        asyncio.run(_ask(manager, _session(manager, "codex"), FakeCli(), event))


def test_a_request_the_policy_had_no_time_for_fails_the_wait_for_it(manager, monkeypatch):
    """The program refuses a call whose rules it cannot decide within its time limit. No card was shown for it, and no
    rule refused it: the machine was too slow for the test."""
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", 0.0)
    event = _permission(CodexTranslator(), _request(COMMAND_APPROVAL, command="ls"))
    with pytest.raises(AssertionError, match=r"exec_command request 7 was refused .* could not be decided"):
        asyncio.run(_ask(manager, _session(manager, "codex"), FakeCli(), event))


def test_a_command_request_without_an_item_never_reuses_another_runs_decision(tmp_path):
    m = Manager(make_cfg(tmp_path, rules=RULES))
    sid = "s-codex-1"
    m.db.sessions.insert_session({"id": sid, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "codex", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    record = _request(COMMAND_APPROVAL, command="make deploy", cwd="/workspace")

    async def body():
        # The first app-server process asks; the owner approves.
        first, cli1 = _permission(CodexTranslator(), record), FakeCli()
        task = await _ask(m, sid, cli1, first)
        [approval] = m.db.sessions.pending_approvals(sid)
        m.decide(sid, approval["id"], approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli1.answers == [(7, "allow")]

        # A later process asks about the same command under the same JSON-RPC id, again with no item: it is asked
        # anew, not allowed on the earlier decision.
        second, cli2 = _permission(CodexTranslator(), record), FakeCli()
        task = await _ask(m, sid, cli2, second)
        assert cli2.answers == [], "the second run was answered on the first run's decision"
        assert len(m.db.sessions.pending_approvals(sid)) == 1
        ids = [a["tool_call_id"] for a in m.db.sessions.approvals(sid)]
        assert len(set(ids)) == 2 and not set(ids) & {"", "7"}, ids
        await _drop(task)

    try:
        asyncio.run(body())
    finally:
        m.db.close()


def test_a_request_without_an_item_names_no_call():
    """The JSON-RPC id is the request's, not a call's: the event carries no call id (the runner gives it one)."""
    translator = CodexTranslator()
    for n in (1, 1, 2):
        event = _permission(translator, _request(COMMAND_APPROVAL, n, command="ls"))
        assert (event.request_id, event.call_id) == (n, "")


def test_a_request_naming_its_item_keeps_the_item_id():
    translator = CodexTranslator()
    translator.translate({"method": "item/started", "params": {"item": {
        "id": "item-9", "type": "commandExecution", "command": "ls", "cwd": "/workspace"}}})
    event = _permission(translator, _request(COMMAND_APPROVAL, 3, itemId="item-9"))
    assert (event.call_id, event.tool, event.args) == ("item-9", "exec_command",
                                                        {"command": "ls", "cwd": "/workspace",
                                                         "from_item": ["command", "cwd"]})


def test_a_file_change_request_with_no_item_or_paths_is_declined_not_shown_empty():
    event = _permission(CodexTranslator(), _request(FILE_APPROVAL, 4, reason="needs to write"))
    assert not event.decidable


def test_a_file_change_request_for_a_root_is_still_asked():
    event = _permission(CodexTranslator(), _request(FILE_APPROVAL, 5, grantRoot="/workspace/out"))
    assert event.decidable
    assert event.args["file_paths"] == ["/workspace/out"]
