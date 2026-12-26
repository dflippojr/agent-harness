"""The target of a Codex network request in the approval it asks for (#1255).

Codex names the target in `networkApprovalContext`. The approval's arguments carry it as `host`, `protocol` and `port`,
so the notifications, the approval card and the matching of an earlier decision all read the same target."""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from harness.backends.codex import COMMAND_APPROVAL, CodexTranslator
from harness.backends.events import PermissionRequest
from harness.manager import Manager
from harness.policy import ALLOW, ASK, DENY, Policy
from harness_modules.notifications.service import Notifier
from test_daemon import make_cfg

SID = "s-codex-net"
TARGET = {"host": "one.example", "protocol": "https", "port": 443}


def request(context: object = None, request_id: int = 7, **params) -> dict:
    """The app-server's approval request; a network request has no command (Codex 0.154.0 sends none)."""
    if context is not None:
        params["networkApprovalContext"] = context
    return {"id": request_id, "method": COMMAND_APPROVAL,
            "params": {"threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1", **params}}


def permission(record: dict) -> PermissionRequest:
    [event] = CodexTranslator().translate(record)
    assert isinstance(event, PermissionRequest)
    return event


class FakeCli:
    def __init__(self):
        self.answers: list[tuple[object, str]] = []

    async def respond_permission(self, request_id, behavior, _args, _message=""):
        self.answers.append((request_id, behavior))


@pytest.fixture
def manager(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "codex", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {"run_id": "run-1"}})
    yield m
    m.db.close()


@contextlib.asynccontextmanager
async def asking(m: Manager, record: dict, recovered: bool = False):
    """The runner handling one request, until it is answered or waits on a person; the CLI that gets the answer."""
    cli = FakeCli()
    waiting = set(m.runner.approval_events)
    task = asyncio.create_task(m.runner._permission_request(SID, cli, permission(record), recovered=recovered))
    try:
        for _ in range(500):
            if task.done() or set(m.runner.approval_events) - waiting:
                break
            await asyncio.sleep(0.01)
        yield cli, task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_a_request_that_gets_no_card_in_time_fails_the_wait_for_it(manager, monkeypatch):
    """A slow machine can hold a request back before its card exists: the test must not go on as if it had one."""
    monkeypatch.setenv("HARNESS_TEST_TIMEOUT_SCALE", "0.02")

    async def held(*_args):
        await asyncio.Event().wait()
    monkeypatch.setattr(manager.runner.policy_checks, "decide", held)

    async def body():
        async with asking(manager, request(TARGET)):
            pass
    with pytest.raises(AssertionError, match=r"exec_command request 7 was neither answered nor waiting on a person"):
        asyncio.run(body())


def test_a_network_request_gives_an_approval_and_notifications_that_name_its_target(manager):
    m = manager

    async def body():
        async with asking(m, request(TARGET, reason="network access")):
            [approval] = m.db.sessions.pending_approvals(SID)
            assert approval["args"] == {"command": "", "cwd": "", "network": True, **TARGET}
            notifier = Notifier(m.cfg, m.db)
            asked = notifier.build({"type": "approval_requested", "session_id": SID, "data": approval})
            decided = notifier.build({"type": "approval_decided", "session_id": SID,
                                      "data": {"id": approval["id"], "status": "approved"}})
            assert asked is not None and decided is not None
            says = "🌐 https one.example port 443\n▸ Reason from Codex: network access"
            assert asked["message"] == f"details not shown, open to read\ncommand needs network access: {says}"
            assert decided["message"] == f"details not shown, open to read\n{says}"

    asyncio.run(body())


# --- an earlier decision answers only a request for the same target ---------------------------------------------------

def without(key: str) -> dict:
    return {k: v for k, v in TARGET.items() if k != key}


# (the first request's context, the second's, whether the first's decision may answer the second)
PAIRS = {
    "same": (TARGET, TARGET, True),
    "other-host": (TARGET, {**TARGET, "host": "two.example"}, False),
    "other-protocol": (TARGET, {**TARGET, "protocol": "http"}, False),
    "other-port": (TARGET, {**TARGET, "port": 8443}, False),
    "long-hosts-that-differ-at-the-end": ({**TARGET, "host": "a" * 400 + "b"}, {**TARGET, "host": "a" * 400 + "c"},
                                          False),
    "port-becomes-unknown": (TARGET, without("port"), False),
    "port-becomes-known": (without("port"), TARGET, False),
    # Equal arguments, but the missing part may differ (Codex 0.154.0 never sends the port).
    "port-unknown": (without("port"), without("port"), False),
    "protocol-unknown": (without("protocol"), without("protocol"), False),
    "host-unknown": (without("host"), without("host"), False),
    "nothing-known": ({"mode": "x"}, {"mode": "x"}, False),
}


@pytest.mark.parametrize("path", ["same-call-id", "after-a-restart"])
@pytest.mark.parametrize("status", ["approved", "denied"])
@pytest.mark.parametrize("first, second, reused", PAIRS.values(), ids=PAIRS)
def test_a_decision_answers_only_a_request_for_the_same_target(manager, path, status, first, second, reused):
    """After a restart, a request with another item id is another request, whatever its target."""
    stored = permission(request(first))
    reused = reused and path == "same-call-id"
    check_reuse(manager, stored.args, request(second), path, status, reused, stored.description)


@pytest.mark.parametrize("path", ["same-call-id", "after-a-restart"])
@pytest.mark.parametrize("context", [TARGET, without("port"), without("host"), {"mode": "x"}])
def test_a_decision_stored_without_a_target_answers_no_network_request(manager, path, context):
    """What the adapter stored before #1255: `network` alone. It is never widened to a target it did not show."""
    check_reuse(manager, {"command": "", "cwd": "", "network": True}, request(context), path, "approved", False)


@pytest.mark.parametrize("path", ["same-call-id", "after-a-restart"])
def test_a_command_without_a_context_still_reuses_its_decision(manager, path):
    args = {"command": "rm -r src", "cwd": "/workspace"}
    record = request(command="rm -r src", cwd="/workspace")
    check_reuse(manager, args, record, path, "approved", True, permission(record).description)


def check_reuse(m: Manager, stored: dict, record: dict, path: str, status: str, reused: bool, detail: str = "") -> None:
    recovered = path == "after-a-restart"
    m.db.sessions.insert_approval({"id": "a-old", "session_id": SID, "tool": "exec_command", "args": stored,
                                   "tool_call_id": "item-0" if recovered else "item-1", "reason": "asks",
                                   "status": status, "detail": detail})
    if recovered:
        m.db.sessions.update_session(SID, status="waiting_approval")
        m.runner._recovery_unanswered[SID] = {"a-old"}

    async def body():
        async with asking(m, record, recovered) as (cli, _task):
            asked = m.db.sessions.pending_approvals(SID)
            if reused:
                assert (cli.answers, asked) == ([(7, "allow" if status == "approved" else "deny")], [])
            else:
                assert cli.answers == [], "answered on a decision made for another or an unknown target"
                assert len(asked) == 1

    asyncio.run(body())


@pytest.mark.parametrize("context, old_reason, bound", [
    (without("port"), "Fetch https://one.example:8443/y", True),
    (without("port"), "Fetch https://one.example:443/x", False),  # equal arguments, but the card names another port
    (without("port"), "", False),
    (without("host"), "Fetch https://one.example:8443/y", False),
])
def test_after_a_restart_an_undecided_card_is_kept_only_when_it_reads_the_same(manager, context, old_reason, bound):
    """The owner sees one card, not two, and decides the live request; the decision answers it once."""
    m = manager
    old, reason = permission(request(context, reason=old_reason)), "Fetch https://one.example:8443/y"
    m.db.sessions.insert_approval({"id": "a-old", "session_id": SID, "tool_call_id": "item-0", "tool": "exec_command",
                                   "args": old.args, "reason": "asks", "detail": old.description})
    m.db.sessions.update_session(SID, status="waiting_approval")
    m.runner._recovery_unanswered[SID] = {"a-old"}

    async def body():
        async with asking(m, request(context, reason=reason), recovered=True) as (cli, task):
            assert (len(m.db.sessions.pending_approvals(SID)) == 1) is bound
            if bound:
                m.decide(SID, "a-old", approve=True)
                await asyncio.wait_for(task, 5)
                assert cli.answers == [(7, "allow")]
        async with asking(m, request(context, 8, reason=reason), recovered=True) as (cli, _task):
            assert cli.answers == []

    asyncio.run(body())


# --- the policy -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("action", [ALLOW, ASK, DENY])
@pytest.mark.parametrize("tool", ["exec_command", "run_shell", "*"])
def test_a_network_rule_matches_with_and_without_a_target(tool, action):
    policy = Policy([{"tool": tool, "network": True, "action": action, "reason": "net"}])
    for context in (TARGET, without("port"), {"mode": "x"}):
        args = permission(request(context, command="ls")).args
        assert (policy.decide("exec_command", args).action, policy.decide("exec_command", args).reason) == (action, "net")
    assert policy.decide("exec_command", permission(request(command="ls")).args).action == ALLOW


def test_the_default_policy_still_asks_about_a_network_request():
    decision = Policy().decide("exec_command", permission(request(TARGET)).args)
    assert (decision.action, decision.reason) == (ASK, "command needs network access")


# --- the approval card ------------------------------------------------------------------------------------------------

UNKNOWN = "\n▸ The command is unknown: Codex does not say which one asks for this"


@pytest.mark.parametrize("context, params, detail", [
    (TARGET, {}, "▸ Network access to: one.example:443 (https)" + UNKNOWN),
    (without("port"), {"reason": "one.example is not in the allowed_domains"},
     f"▸ Network access to: one.example, port unknown (https){UNKNOWN}\n"
     "▸ Reason from Codex: one.example is not in the allowed_domains"),
    (without("protocol"), {}, "▸ Network access to: one.example:443 (protocol unknown)" + UNKNOWN),
    (TARGET, {"command": "make fetch"}, "▸ Network access to: one.example:443 (https)\n▸ Command: make fetch"),
    ({**TARGET, "host": "a" * 5000 + ".example"}, {},
     "▸ Network access to: " + "a" * 5000 + ".example:443 (https)" + UNKNOWN),
    ({**TARGET, "host": "one\n\x1b[2K\u202e\u2028\x85\\.example"}, {"reason": "ok\nNetwork request: x"},
     r'▸ Network access to: "one\n\u001b[2K⟨U+202E⟩⟨U+2028⟩⟨U+0085⟩\\.example":443 (https)'
     f"{UNKNOWN}\n▸ Reason from Codex (2 lines):\n    ok\n    Network request: x"),
    ({**TARGET, "protocol": "https\r", "host": "<b>one</b>\ud800"}, {},
     r'▸ Network access to: "<b>one</b>⟨U+D800⟩":443 ("https\r")' + UNKNOWN),
])
def test_the_card_shows_the_whole_target_as_plain_text(manager, context, params, detail):
    m = manager

    async def body():
        async with asking(m, request(context, **params)):
            [approval] = m.db.sessions.pending_approvals(SID)
            assert approval["detail"] == detail
            assert all(line.isprintable() for line in approval["detail"].split("\n"))
            assert approval["args"]["host"] == context["host"]  # exact, so that two targets never become equal

    asyncio.run(body())


# --- odd contexts, and none -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("context, target", [
    ({**TARGET, "port": None}, without("port")),
    ({**TARGET, "port": True}, without("port")),
    ({**TARGET, "port": 0}, without("port")),
    ({**TARGET, "port": 65536}, without("port")),
    ({**TARGET, "port": "443"}, without("port")),
    ({**TARGET, "host": ""}, without("host")),
    ({**TARGET, "host": ["one.example"]}, without("host")),
    ({**TARGET, "protocol": None}, without("protocol")),
    ({**TARGET, "extra": 1}, TARGET),
    ("one.example", {}),
])
def test_only_usable_parts_of_a_context_become_arguments(context, target):
    assert permission(request(context)).args == {"command": "", "cwd": "", "network": True, **target}


@pytest.mark.parametrize("context", [None, {}])
@pytest.mark.parametrize("params, detail", [
    ({"command": "make\ttest", "cwd": "/workspace"}, "▸ Command: make⇥   test\n▸ Folder: /workspace"),
    ({"command": "make test", "reason": "one\ntwo"},
     "▸ Command: make test\n▸ No folder is named\n▸ Reason from Codex (2 lines):\n    one\n    two"),
])
def test_a_request_without_a_context_is_as_before(context, params, detail):
    args = {"command": params.get("command", ""), "cwd": params.get("cwd", "")}
    assert permission(request(context, **params)) == PermissionRequest(7, "exec_command", args, "item-1", detail,
                                                                       shown=True)


@pytest.mark.parametrize("context", [None, {}])
def test_a_request_without_a_context_or_a_command_is_declined(context):
    assert permission(request(context)) == PermissionRequest(
        7, "exec_command", {"command": "", "cwd": ""}, "item-1", "the request names no command, and neither does its item",
        decidable=False)
