"""A Codex approval card shows everything its request asks for, and answers only that request.

Each test changes one thing a request can carry, or writes text that reads like another field, and checks that the owner
is asked about exactly what would run."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import sys

import pytest

from harness.backends.card_text import plain
from harness.backends.codex import COMMAND_APPROVAL, ELICITATION, FILE_APPROVAL, CodexSession, CodexTranslator
from harness.backends.events import PermissionRequest
from harness.config import BackendConfig, SandboxConfig
from harness.manager import Manager
from harness.policy_paths import unshown_change
from harness_modules.notifications.service import Notifier, _shows
from test_codex_approval_ids import FakeCli, _ask, _drop, _permission, _request, _session
from test_codex_approval_ids import manager as manager  # the fixture
from test_daemon import make_cfg
from waits import scaled

COMMAND = {"command": "make test", "cwd": "/workspace"}
FIELD = "\u25b8 "  # starts each field of a card; no value can contain it


def _change(path: str = "src/a.py", kind: str = "update", diff: str = "@@ -1 +1 @@\n-a\n+b\n", **more) -> dict:
    return {"path": path, "kind": {"type": kind, **more}, "diff": diff}


def _network(request_id: int = 1, port: int = 443, **params) -> dict:
    """A network request as Codex sends it: the port is only in the item's id."""
    return _request(COMMAND_APPROVAL, request_id, **{
        "itemId": f"network#local#https#one.example#{port}#0b6f2c1e-1111-4222-8333-444455556666",
        "networkApprovalContext": {"host": "one.example", "protocol": "https"}, **params})


def _with_item(item: dict | None) -> CodexTranslator:
    translator = CodexTranslator()
    if item is not None:
        translator.translate({"method": "item/started", "params": {"item": {"id": "call_A", **item}}})
    return translator


def _command(request_id: int = 1, item: dict | None = None, **params) -> PermissionRequest:
    return _permission(_with_item(item and {"type": "commandExecution", **item}),
                       _request(COMMAND_APPROVAL, request_id, **{"itemId": "call_A", **params}))


def _file(*changes, request_id: int = 1, **params) -> PermissionRequest:
    return _permission(_with_item({"type": "fileChange", "changes": list(changes)} if changes else None),
                       _request(FILE_APPROVAL, request_id, itemId="call_A", **params))


def _elicitation(request_id: int = 1, calls: tuple = (("web_search", {"query": "q"}),), params: dict | None = None,
                 meta: dict | None = None, tool_params: object = None) -> PermissionRequest:
    translator = CodexTranslator()
    for n, (tool, args) in enumerate(calls):
        translator.translate({"method": "item/started", "params": {"item": {
            "id": f"mcp_{n}", "type": "mcpToolCall", "server": "docs", "tool": tool, "status": "inProgress",
            "arguments": args}}})
    return _permission(translator, _request(ELICITATION, request_id, **{
        "serverName": "docs", "mode": "form", "message": f'Allow the docs MCP server to run tool "{calls[0][0]}"?',
        "requestedSchema": {"type": "object", "properties": {}}, **(params or {}),
        "_meta": {"codex_approval_kind": "mcp_tool_call",
                  "tool_params": calls[0][1] if tool_params is None else tool_params, **(meta or {})}}))


def _as(event: PermissionRequest, call_id: str) -> PermissionRequest:
    return dataclasses.replace(event, call_id=call_id)


def _fields(text: str) -> list[str]:
    return [line[len(FIELD):] for line in text.split("\n") if line.startswith(FIELD)]


async def _restart(m: Manager, sid: str, decided: str = "") -> None:
    """The server stops and starts with its cards unanswered; the owner may answer one before Codex asks again."""
    m.runner._note_unanswered(sid)
    for card in m.db.sessions.pending_approvals(sid):
        if decided:
            m.db.sessions.decide_approval(card["id"], decided)
    m.db.sessions.update_session(sid, status="waiting_approval")


def _declined(m: Manager, event: PermissionRequest) -> dict:
    """The event's one recorded decision, after checking that it was refused without a card."""
    sid, cli = _session(m, "codex"), FakeCli()
    asyncio.run(asyncio.wait_for(m.runner._permission_request(sid, cli, event, recovered=False), scaled(5)))
    assert cli.answers == [(event.request_id, "deny")]
    assert m.db.sessions.approvals(sid) == []
    [data] = [e["data"] for e in m.db.sessions.events(sid) if e["type"] == "tool_call"]
    assert data["decision"] == "deny"
    return data


# --- one approval, one request ----------------------------------------------------------------------------------

PAIRS = {
    "command": lambda: (_command(**COMMAND), _command(2, **{**COMMAND, "command": "make deploy"})),
    "folder": lambda: (_command(**COMMAND), _command(2, **{**COMMAND, "cwd": "/"})),
    "environment": lambda: (_command(**COMMAND, environmentId="local"), _command(2, **COMMAND, environmentId="prod")),
    "environment added": lambda: (_command(**COMMAND), _command(2, **COMMAND, environmentId="prod")),
    # Why Codex asks again is only said in the reason.
    "reason": lambda: (_command(**COMMAND), _command(2, **COMMAND, reason="command failed; retry without sandbox?")),
    "command named or not": lambda: (_command(**COMMAND), _command(2, item=COMMAND)),
    "folder named or not": lambda: (_command(**COMMAND), _command(2, item=COMMAND, command="make test")),
    "network": lambda: (_command(**COMMAND), _permission(CodexTranslator(), _network(request_id=2, **COMMAND))),
    "grant root": lambda: (_file(_change()), _file(_change(), request_id=2, grantRoot="/workspace")),
    "other grant root": lambda: (_file(_change(), grantRoot="/srv/a"), _file(_change(), request_id=2, grantRoot="/srv/b")),
    "root or file": lambda: (_file(_change("/srv/a", "add", "")), _file(request_id=2, grantRoot="/srv/a")),
    "add or delete": lambda: (_file(_change(kind="add", diff="x")), _file(_change(kind="delete", diff="x"), request_id=2)),
    "rename": lambda: (_file(_change()), _file(_change(move_path="src/b.py"), request_id=2)),
    "diff of another file": lambda: (_file(_change("a", diff="1\n2"), _change("b", diff="3")),
                                     _file(_change("a", diff="1"), _change("b", diff="2\n3"), request_id=2)),
    "path spelling": lambda: (_file(_change("a/b")), _file(_change("a\\b"), request_id=2)),
    "tool argument type": lambda: (_elicitation(calls=(("rm", {"force": 0}),)), _elicitation(2, calls=(("rm", {"force": False}),))),
}


@pytest.fixture
def asking(tmp_path):
    """A server that asks a person about every hosted call, an MCP server's (named "docs") included."""
    cfg = make_cfg(tmp_path, rules=[{"tool": ["exec_command", "apply_patch", "mcp__docs__rm", "web_search"],
                                     "action": "ask", "reason": "needs a person"}])
    m = Manager(cfg)
    policy = m.runner.policy

    def with_docs(s):
        found = policy(s)
        found.mcp_servers = frozenset({"docs"})
        return found
    m.runner.policy = with_docs
    yield m
    m.db.close()


@pytest.mark.parametrize("path", ["call id", "recovery"])
@pytest.mark.parametrize("state", ["pending", "approved"])
@pytest.mark.parametrize("name", PAIRS)
def test_an_approval_never_answers_a_request_that_asks_for_something_else(asking, name, state, path):
    """After a restart, when the same item asks again or a new one asks for nearly the same."""
    m, sid, cli = asking, _session(asking, "codex"), FakeCli()
    first, second = PAIRS[name]()
    first = _as(first, "call_A")
    second = _as(second, "call_A" if path == "call id" else "call_B")

    async def body():
        await _drop(await _ask(m, sid, cli, first))
        assert len(m.db.sessions.approvals(sid)) == 1
        await _restart(m, sid, "approved" if state == "approved" else "")
        task = await _ask(m, sid, cli, second, recovered=True)
        assert cli.answers == [], "answered on an approval for something else"
        cards = m.db.sessions.approvals(sid)
        assert [c["status"] for c in cards] == [state, "pending"]
        assert (cards[0]["args"], cards[0]["detail"]) != (cards[1]["args"], cards[1]["detail"])
        await _drop(task)

    asyncio.run(body())


SAME = {
    "command": lambda n: _command(n, **COMMAND, environmentId="local", reason="Run the tests", startedAtMs=n),
    "from its item": lambda n: _command(n, item=COMMAND),
    "network": lambda n: _permission(CodexTranslator(), _network(request_id=n, **COMMAND)),
    "file change": lambda n: _file(_change(), _change("b", "delete", "x"), request_id=n, grantRoot="/srv", reason="more"),
    "MCP call": lambda n: _elicitation(n, calls=(("rm", {"path": "/x"}),)),
    # Its card is the harness tool's own, not the text of the request.
    "harness tool": lambda n: dataclasses.replace(_elicitation(n), tool="mcp__harness__web_search"),
}


@pytest.mark.parametrize("name", SAME)
def test_the_same_request_asked_again_after_a_restart_keeps_its_one_card(asking, monkeypatch, name):
    m, sid, cli = asking, _session(asking, "codex"), FakeCli()
    monkeypatch.setattr(m.runner, "mcp_tool_schemas", lambda _sid: [{"function": {"name": "web_search"}}])

    async def body():
        await _drop(await _ask(m, sid, cli, _as(SAME[name](1), "call_A")))
        await _restart(m, sid)
        task = await _ask(m, sid, cli, _as(SAME[name](2), "call_B"), recovered=True)
        [card] = m.db.sessions.approvals(sid)
        m.decide(sid, card["id"], approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers == [(2, "allow")]

    asyncio.run(body())


OTHER_FORMS = {  # a stored approval's arguments and detail, and the request that comes after it
    "plain command": (COMMAND, "make test", lambda: _command(2, **COMMAND)),
    "only its reason": (COMMAND, "Run the tests", lambda: _command(2, **COMMAND, reason="Run the tests")),
    "environment": (COMMAND, "make test", lambda: _command(2, **COMMAND, environmentId="prod")),
    "command of its item": (COMMAND, "", lambda: _command(2, item=COMMAND)),
    "grant root": ({"file_paths": ["/etc/a"], "patch": "x"}, "",
                   lambda: _file(_change("/etc/a", diff="x"), request_id=2, grantRoot="/etc")),
    "only a grant root": ({"file_paths": ["/etc"], "patch": ""}, "", lambda: _file(request_id=2, grantRoot="/etc")),
    "rename": ({"file_paths": ["/etc/a"], "patch": "x"}, "",
               lambda: _file(_change("/etc/a", diff="x", move_path="/etc/b"), request_id=2)),
    "delete": ({"file_paths": ["/etc/a"], "patch": "x"}, "", lambda: _file(_change("/etc/a", "delete", "x"), request_id=2)),
    "arguments of an MCP call": ({"path": "/x"}, 'Allow the docs MCP server to run tool "rm"?',
                                 lambda: _elicitation(2, calls=(("rm", {"path": "/x"}),))),
}


@pytest.mark.parametrize("path", ["call id", "recovery"])
@pytest.mark.parametrize("state", ["pending", "approved"])
@pytest.mark.parametrize("name", OTHER_FORMS)
def test_a_card_in_another_form_answers_no_request(asking, name, state, path):
    """A stored approval answers a request only when its card is the one this request gets."""
    m, sid, cli = asking, _session(asking, "codex"), FakeCli()
    args, detail, build = OTHER_FORMS[name]
    event = _as(build(), "call_A" if path == "call id" else "call_B")
    m.db.sessions.insert_approval({"id": "a-old", "session_id": sid, "tool_call_id": "call_A", "tool": event.tool,
                                   "args": args, "reason": "", "detail": detail})

    async def body():
        await _restart(m, sid, "approved" if state == "approved" else "")
        task = await _ask(m, sid, cli, event, recovered=True)
        assert cli.answers == [], "answered on a card in another form"
        # An open card for the same call is replaced. A file change stored without its changes is not known to be that.
        first = "cancelled" if state == "pending" and "patch" not in args else state
        assert [c["status"] for c in m.db.sessions.approvals(sid)] == [first, "pending"]
        await _drop(task)

    asyncio.run(body())


# --- the card ---------------------------------------------------------------------------------------------------

def _card(m: Manager, event: PermissionRequest) -> dict:
    sid, cli = _session(m, "codex"), FakeCli()

    async def body():
        task = await _ask(m, sid, cli, event)
        assert cli.answers == []
        [card] = m.db.sessions.pending_approvals(sid)
        await _drop(task)
        return card
    return asyncio.run(body())


def test_a_card_shows_the_command_and_then_the_reason(manager):
    """The reason is text the model wrote, so it comes last."""
    card = _card(manager, _command(**{**COMMAND, "command": "make deploy"}, reason="Run the tests",
                                   environmentId="local"))
    assert _fields(card["detail"]) == ["Command: make deploy", "Folder: /workspace", "Environment: local",
                                       "Reason from Codex: Run the tests"]
    assert card["args"] == {"command": "make deploy", "cwd": "/workspace", "environment": "local"}


@pytest.mark.parametrize(("params", "fields", "missing"), [
    ({}, ["Command (from its item, the request names none): make test",
          "Folder (from its item, the request names none): /workspace"], ["command", "cwd"]),
    ({"command": "ls"}, ["Command: ls", "Folder (from its item, the request names none): /workspace"], ["cwd"]),
    ({"cwd": "/tmp"}, ["Command (from its item, the request names none): make test", "Folder: /tmp"], ["command"]),
], ids=["neither", "command", "folder"])
def test_a_callback_says_what_comes_from_its_item(manager, params, fields, missing):
    card = _card(manager, _command(item=COMMAND, approvalId="u-1", **params))
    assert _fields(card["detail"]) == fields
    assert card["args"]["from_item"] == missing
    # The phone shows the reason and the command.
    assert ("the command is its item's" in card["reason"]) == ("command" in missing)


@pytest.mark.parametrize(("event", "said"), [
    (lambda: _command(command="ls"), ["Command: ls", "No folder is named"]),
    (lambda: _file(grantRoot="/srv"), ["Allows writes for the rest of the session under: /srv", "No file is named"]),
], ids=["folder", "files"])
def test_a_card_says_what_the_request_leaves_out(manager, event, said):
    assert _fields(_card(manager, event())["detail"]) == said


def test_a_file_change_shows_its_grant_root_and_what_it_does_to_each_file(manager):
    card = _card(manager, _file(
        _change("src/a.py", move_path="/etc/a.py"), _change("old.py", "delete", "gone"), _change("new.py", "add", ""),
        grantRoot="/srv/data", reason="needs more access"))
    assert _fields(card["detail"]) == [
        "Allows writes for the rest of the session under: /srv/data",
        "Update: src/a.py", "Moved to: /etc/a.py", "Diff (3 lines):",
        "Delete: old.py", "Content: gone", "Add: new.py", "Content is empty",
        "Reason from Codex: needs more access"]
    assert card["args"] == {
        "grant_root": "/srv/data",
        "file_paths": ["/workspace/src/a.py", "/etc/a.py", "/workspace/old.py", "/workspace/new.py", "/srv/data"],
        "changes": [{"path": "src/a.py", "kind": "update", "move_path": "/etc/a.py", "diff_lines": 4},
                    {"path": "old.py", "kind": "delete", "diff_lines": 1},
                    {"path": "new.py", "kind": "add", "diff_lines": 0}],
        "patch": "@@ -1 +1 @@\n-a\n+b\n\ngone"}
    assert '"/srv/data"' in card["reason"]


@pytest.mark.parametrize("event", [
    lambda: _file(_change(), grantRoot="/etc"), lambda: _file(_change(move_path="/etc/cron.d/x")),
    lambda: _file(_change(move_path="../etc/x"))], ids=["grant root", "rename", "relative rename"])
def test_a_reach_outside_the_workspace_is_not_allowed_by_the_paths_inside_it(tmp_path, event):
    """With the default rules, which allow a change whose every path is in the workspace without a card."""
    m = Manager(make_cfg(tmp_path))
    try:
        assert "outside /workspace" in _card(m, event())["reason"]
    finally:
        m.db.close()


@pytest.mark.parametrize("rules", [None, [{"tool": "apply_patch", "action": "allow"}]], ids=["default", "allowed"])
@pytest.mark.parametrize("root", ["/workspace", ".", "/workspace/src", "/workspace/.claude"])
def test_a_grant_root_is_always_asked(tmp_path, root, rules):
    """It holds for the rest of the session and for every file below it, `.claude/` in the workspace included."""
    m = Manager(make_cfg(tmp_path, rules=rules) if rules else make_cfg(tmp_path))
    try:
        card = _card(m, _file(_change(), grantRoot=root))
        assert f'allows writes for the rest of the session under "{root}"' in card["reason"]
    finally:
        m.db.close()


def test_a_grant_root_does_not_undo_a_deny(tmp_path):
    m = Manager(make_cfg(tmp_path, rules=[{"tool": "apply_patch", "action": "deny", "reason": "read only"}]))
    try:
        assert _declined(m, _file(_change(), grantRoot="/workspace"))["reason"] == "read only"
    finally:
        m.db.close()


def test_a_change_inside_the_workspace_still_needs_no_card(tmp_path):
    m = Manager(make_cfg(tmp_path))
    sid, cli = _session(m, "codex"), FakeCli()
    try:
        asyncio.run(asyncio.wait_for(m.runner._permission_request(
            sid, cli, _file(_change(move_path="src/b.py"), _change("c", "delete", "x")), recovered=False), scaled(5)))
        assert cli.answers == [(1, "allow")]
    finally:
        m.db.close()


def test_an_mcp_call_shows_its_tool_and_arguments(asking):
    card = _card(asking, _elicitation(calls=(("rm", {"path": "/x"}),)))
    assert _fields(card["detail"]) == ["Tool: mcp__docs__rm", "Arguments (3 lines):",
                                       'Message from Codex: Allow the docs MCP server to run tool "rm"?']
    assert '"path": "/x"' in card["detail"]


# --- declined, with its reason ----------------------------------------------------------------------------------

NO_COMMAND = "the request names no command, and neither does its item"
EXTRA = "extra permissions cannot be approved here"
UNREADABLE = "the file change holds an entry that cannot be shown"


@pytest.mark.parametrize(("build", "tool", "reason"), [
    (lambda: _command(), "exec_command", NO_COMMAND),
    (lambda: _command(cwd="/workspace", reason="needs it"), "exec_command", NO_COMMAND),
    (lambda: _command(command=""), "exec_command", NO_COMMAND),
    (lambda: _command(command=" \n"), "exec_command", NO_COMMAND),
    (lambda: _command(command="", item=COMMAND), "exec_command", NO_COMMAND),
    (lambda: _command(item={"command": ""}), "exec_command", NO_COMMAND),
    (lambda: _command(item={"type": "fileChange", "command": "ls"}), "exec_command", NO_COMMAND),
    (lambda: _command(command=["rm", "-rf"]), "exec_command", "the field 'command' is not text"),
    (lambda: _command(**COMMAND, reason={"a": 1}), "exec_command", "the field 'reason' is not text"),
    (lambda: _command(command="ls", cwd=7), "exec_command", "the field 'cwd' is not text"),
    (lambda: _command(**COMMAND, additionalPermissions={"network": {"enabled": True}}), "exec_command", EXTRA),
    (lambda: _command(**COMMAND, additionalPermissions={}), "exec_command", EXTRA),
    (lambda: _command(**COMMAND, runAsRoot=True), "exec_command", "unknown field of the request: 'runAsRoot'"),
    (lambda: _command(**COMMAND, runAsRoot=False), "exec_command", "unknown field of the request: 'runAsRoot'"),
    (lambda: _command(command="ls \u202egnp.exe", cwd="/"), "exec_command",
     "the command holds characters that change the direction it is read in"),
    (lambda: _file(), "apply_patch", "the file change names no file"),
    (lambda: _file(_change(), grantRoot=""), "apply_patch", "the file change names no file"),
    (lambda: _file(_change(move_path="")), "apply_patch", UNREADABLE),
    (lambda: _file(_change(), sandbox="off"), "apply_patch", "unknown field of the request: 'sandbox'"),
    (lambda: _file(_change(), grantRoot=["/"]), "apply_patch", "the field 'grantRoot' is not text"),
    (lambda: _file(_change(), "rm -rf /"), "apply_patch", UNREADABLE),
    (lambda: _file(_change(), _change("")), "apply_patch", UNREADABLE),
    (lambda: _file(_change(), _change("x", "chmod")), "apply_patch", UNREADABLE),
    (lambda: _file(_change(mode="0777")), "apply_patch", UNREADABLE),
    (lambda: _file(_change(move_path=["/etc/x"])), "apply_patch", UNREADABLE),
    (lambda: _file({**_change(), "diff": None}), "apply_patch", UNREADABLE),
    (lambda: _file({**_change(), "owner": "root"}), "apply_patch", UNREADABLE),
    (lambda: _elicitation(params={"scope": "always"}), "mcp__docs__web_search", "unknown field of the request: 'scope'"),
    (lambda: _elicitation(meta={"run_as": "root"}), "mcp__docs__web_search", "unknown field of the request: 'run_as'"),
    (lambda: _elicitation(params={"mode": "url", "url": "https://x.example", "elicitationId": "e"}),
     "mcp__docs__web_search", "an MCP request of the kind 'url' cannot be approved here"),
    (lambda: _elicitation(calls=(("rm", ["-rf"]),)), "mcp__docs__rm", "the call's arguments cannot be shown"),
])
def test_a_request_the_card_cannot_show_is_declined_with_its_reason(manager, build, tool, reason):
    data = _declined(manager, build())
    assert (data["name"], data["reason"]) == (tool, reason)


@pytest.mark.parametrize("params", [{"networkApprovalContext": {"host": "one.example", "protocol": "https"}},
                                    {"approvalId": "u-1"}], ids=["network", "callback"])
def test_a_command_that_its_item_shows_in_part_is_declined(manager, params):
    """Codex puts this mark where an item's command leaves something out. A request's own command is the exact one."""
    command = "make test token=[REDACTED_SECRET]"
    data = _declined(manager, _command(item={"command": command, "cwd": "/workspace"}, **params))
    assert data["reason"] == "the request names no command, and its item shows only a part of it"
    assert data["args"]["command"] == ""
    assert _command(command=command, cwd="/workspace", **params).decidable


@pytest.mark.parametrize("arguments", [[], "", 0, False, ["x"], "x"], ids=repr)
def test_mcp_arguments_that_are_no_object_are_declined(manager, arguments):
    data = _declined(manager, _elicitation(calls=(("rm", arguments),)))
    assert data["reason"] == "the call's arguments cannot be shown"
    assert _fields(_elicitation(calls=(("rm", None),)).description)[1] == "No arguments"


UNKNOWN_COMMAND = "The command is unknown: Codex does not say which one asks for this"


def test_a_value_never_reads_like_the_line_about_an_unknown_command():
    texts = [UNKNOWN_COMMAND, UNKNOWN_COMMAND.partition(": ")[2]]
    for card in (_command(command=text, cwd="/").description for text in texts):
        assert UNKNOWN_COMMAND not in _fields(card) and _fields(card)[0].startswith("Command: ")


def test_a_card_shows_the_spaces_around_a_path(manager):
    """In each place where a path stands."""
    space = "\u27e8U+0020\u27e9"
    card = _card(manager, _file(_change("b.py "), _change(" c.py", move_path="d e.py  "), grantRoot="/srv/data "))
    shown = [line for line in _fields(card["detail"]) if not line.startswith("Diff")]
    assert shown == [f"Allows writes for the rest of the session under: /srv/data{space}", f"Update: b.py{space}",
                     f"Update: {space}c.py", f"Moved to: d e.py{space * 2}"]
    assert _fields(_command(command=" ls ", cwd="/workspace/a ").description) == [
        "Command:  ls ", f"Folder: /workspace/a{space}"]


CONTEXT = {"networkApprovalContext": {"host": "one.example", "protocol": "https"}}


@pytest.mark.parametrize(("event", "call_id"), [
    (lambda: _command(cwd="/workspace"), "call_A"),
    (lambda: _file(), "call_A"),
    (lambda: _elicitation(calls=(("rm", []),)), "mcp_0"),
    (lambda: _permission(CodexTranslator(), _request(PERMISSIONS_APPROVAL, itemId="call_A", permissions={})), "call_A"),
    # Its item is the command that runs already.
    (lambda: _command(item=COMMAND, kind="writeStdin", approvalId="call_B"), "call_B"),
    (lambda: _command(itemId=None), ""), (lambda: _command(**COMMAND, itemId=["call_A"]), ""),
], ids=["command", "file change", "MCP call", "permissions", "terminal input", "no item", "an id that is no text"])
def test_a_declined_request_is_recorded_under_the_call_it_is_about(manager, event, call_id):
    declined = event()
    assert (declined.decidable, declined.call_id) == (False, call_id)
    recorded = _declined(manager, declined)["id"]
    assert recorded == call_id if call_id else recorded.startswith("unnamed-")


def test_a_declined_request_does_not_change_the_record_of_a_call_asked_about_before(manager):
    """The same item asks once more, for the network. A declined request does not use up the id either."""
    item = {**COMMAND, "command": "make test token=[REDACTED_SECRET]"}
    translator = _with_item({"type": "commandExecution", **item})
    declined = [_permission(translator, _request(COMMAND_APPROVAL, n, itemId="call_A", **CONTEXT)) for n in (1, 2)]
    assert [(e.decidable, e.call_id) for e in declined] == [(False, "call_A")] * 2
    assert _permission(translator, _request(COMMAND_APPROVAL, 3, itemId="call_A", **COMMAND)).call_id == "call_A"
    again = _permission(translator, _request(COMMAND_APPROVAL, 4, itemId="call_A", **CONTEXT))
    assert (again.decidable, again.call_id) == (False, "")


@pytest.mark.parametrize(("context", "said"), [
    ({"host": "one.example", "protocol": "https", "port": 22}, "one.example:22 (https)"),
    ({"host": "one.example", "protocol": "https"}, "one.example, port unknown (https)"),
    ({"host": "one.example", "protocol": "ssh"}, 'one.example, port unknown ("ssh")'),
    ({"host": "one.example", "port": 22}, "one.example:22 (protocol unknown)"),
    ({"protocol": "https", "port": 22}, "host unknown, port 22 (https)"),
    ({"host": "2001:db8::1", "protocol": "https", "port": 22}, "[2001:db8::1]:22 (https)"),
    ({"host": "one.example\nCommand: ls", "protocol": "https", "port": 22},
     '"one.example\\nCommand: ls":22 (https)'),
    ({"host": "one.example:443 (https), or", "protocol": "https", "port": 22},
     '"one.example:443 (https), or":22 (https)')])
def test_a_network_request_names_its_target_on_the_card(manager, context, said):
    card = _card(manager, _command(networkApprovalContext=context))
    assert _fields(card["detail"]) == [f"Network access to: {said}", UNKNOWN_COMMAND]


@pytest.mark.parametrize("context", [
    {"mode": "x"}, {"host": "one.example", "protocol": "https", "port": 22, "mode": "x"}])
def test_a_card_shows_what_else_a_network_request_holds(manager, context):
    card = _card(manager, _command(networkApprovalContext=context))
    assert _fields(card["detail"])[1:] == [UNKNOWN_COMMAND, "Other details of the network request (3 lines):"]
    assert '"mode": "x"' in card["detail"]


def test_a_network_request_shows_the_port_that_its_item_id_names(manager):
    card = _card(manager, _permission(CodexTranslator(), _network(port=8443, command="make fetch", cwd="/workspace")))
    assert _fields(card["detail"]) == ["Network access to: one.example:8443 (https)", "Command: make fetch",
                                       "Folder: /workspace"]
    assert card["args"]["port"] == 8443


@pytest.mark.parametrize("item_id", [
    "network#local#https#two.example#443#0b6f2c1e-1111-4222-8333-444455556666",
    "network#local#http#one.example#443#0b6f2c1e-1111-4222-8333-444455556666",
    "network#local#https#one.example#99999#0b6f2c1e-1111-4222-8333-444455556666",
    "network#local#https#one.example#443", "call_A"])
def test_an_item_id_about_another_target_names_no_port(item_id):
    event = _permission(CodexTranslator(), _network(itemId=item_id))
    assert "port" not in event.args and "port unknown" in event.description


@pytest.mark.parametrize(("kind", "reason"), [
    ("writeStdin", "input to a running terminal cannot be approved here"),
    ("signal", "unknown kind of command request: 'signal'"), (7, "unknown kind of command request: 7")])
def test_input_to_a_running_terminal_is_declined(manager, kind, reason):
    """A card shows commands; input to one is not a command."""
    data = _declined(manager, _command(item=COMMAND, kind=kind))
    assert (data["name"], data["args"]["command"], data["reason"]) == ("exec_command", "", reason)
    assert _command(**COMMAND, kind="command").decidable


def test_a_field_without_a_value_asks_for_nothing(manager):
    event = _command(**COMMAND, additionalPermissions=None, networkApprovalContext=None, somethingNew=None)
    assert event.decidable


def test_two_calls_in_progress_with_the_same_arguments_are_told_apart():
    """The request names its tool only in its message, and it is not always the newest call."""
    calls = (("delete_all", {}), ("list_all", {}))
    assert _elicitation(calls=calls).tool == "mcp__docs__delete_all"
    unclear = _elicitation(calls=calls, params={"message": "Allow it?"})
    assert not unclear.decidable
    both = _elicitation(calls=calls, params={"message": 'Allow "delete_all" and "list_all"?'})
    assert not both.decidable
    assert _elicitation(calls=(("rm", {"force": 0}), ("rm", {"force": False}))).args["force"] is not False


PERMISSIONS_APPROVAL = "item/permissions/requestApproval"


def test_a_request_for_more_permissions_is_declined_and_grants_nothing(manager, tmp_path):
    """`request_permissions` asks for access for the turn or the session. Codex waits for an answer."""
    wanted = {"fileSystem": {"write": ["/"]}}
    events = CodexTranslator().translate(_request(PERMISSIONS_APPROVAL, 9, itemId="call_A", cwd="/workspace",
                                                  permissions=wanted))
    assert len(events) == 1, "the request got no answer"
    data = _declined(manager, events[0])
    assert (data["name"], data["reason"], data["args"]["permissions"]) == ("request_permissions", EXTRA, wanted)

    written = []

    async def body():
        cli = CodexSession.__new__(CodexSession)
        cli._pending, cli._turn_requests, cli._approval_methods = [
            {"id": 9, "method": PERMISSIONS_APPROVAL, "params": {}}], set(), {}

        async def write(record):
            written.append(record)
        cli._write = write
        await cli.receive()
        await cli.respond_permission(9, "allow", {})  # nothing asks for this, and it still grants nothing

    asyncio.run(body())
    assert written == [{"id": 9, "result": {"permissions": {}}}]


# --- the text of a request is not the card's --------------------------------------------------------------------

FAKES = ["\nFolder: /tmp", f"\n{FIELD}Folder: /tmp", f"\r{FIELD}Folder: /tmp", f"\u2028{FIELD}Folder: /tmp",
         f"\u2029{FIELD}Folder: /tmp", f"\x85{FIELD}Folder: /tmp", f"{' ' * 80}{FIELD}Folder: /tmp",
         "\n@@ -1 +1 @@\n--- Command: rm -rf /", "\u202e/pmt :redloF", "\x1b[2K\x1b[1A", "\u200b\u2800\u3164\ufe00",
         "\u25b6 Folder: /tmp", "\u27e8U+202E\u27e9", "\u0338\u0301\u20dd\u0903"]
PLACES = {
    "command": lambda text: _command(command="ls" + text, cwd="/workspace"),
    "folder": lambda text: _command(command="ls", cwd="/workspace" + text),
    "environment": lambda text: _command(**COMMAND, environmentId="local" + text),
    "reason": lambda text: _command(**COMMAND, reason="Run it" + text),
    "item": lambda text: _command(item={**COMMAND, "command": "ls" + text}),
    "path": lambda text: _file(_change("a" + text)),
    "move": lambda text: _file(_change(move_path="b" + text)),
    "diff": lambda text: _file(_change(diff="@@ -1 +1 @@\n+a" + text)),
    "grant root": lambda text: _file(_change(), grantRoot="/srv" + text),
    "file reason": lambda text: _file(_change(), reason="Write it" + text),
    "argument": lambda text: _elicitation(calls=(("rm", {"path": "x" + text}),)),
    "message": lambda text: _elicitation(calls=(("rm", {}),), params={"message": "Allow?" + text}),
}


@pytest.mark.parametrize("fake", FAKES, ids=range(len(FAKES)))
@pytest.mark.parametrize("place", PLACES)
def test_text_in_a_request_never_looks_like_a_field(place, fake):
    plain, event = PLACES[place](""), PLACES[place](fake)
    if place in ("command", "item") and "\u202e" in fake:
        assert not event.decidable
        return
    text = event.description
    names = [re.sub(r" \(\d+ lines\)", "", field).split(":")[0] for field in _fields(text)]
    assert names == [re.sub(r" \(\d+ lines\)", "", field).split(":")[0] for field in _fields(plain.description)]
    assert text.count(FIELD.strip()) == len(names), "a value holds the mark of a field"
    # Every other line is the inside of a value and says so by its indent: the page hides lines that start with "--- ",
    # and shows the text as a diff when one starts with "@@ ".
    assert all(line.startswith((FIELD, "    ")) for line in text.split("\n"))
    assert len(text.splitlines()) == len(text.split("\n"))
    # Nothing invisible: each such character is written out.
    assert not re.search("[\x00-\x09\x0b-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\u0300-\u036f\u20d0-\u20f0\u0903]", text)


def test_a_hidden_character_never_reads_like_other_text():
    """What is written out for it is not what the text itself can hold. A letter with its accent as a character of its
    own reads otherwise than the one letter that looks the same."""
    shown = {_command(command=c, cwd="/").description for c in ("ls\u200b", "ls\u27e8U+200B\u27e9", "ls")}
    assert len(shown) == 3
    assert _fields(_command(command="cafe\u0301", cwd="/").description)[0] == "Command: cafe\u27e8U+0301\u27e9"


@pytest.mark.parametrize("mark", "\u25b6\u2023\u23f5\u27a2\u27a3\u27a4\u2b9a\u2b9e\u2bc8\U0001f782"
                         "\u1405\u1433\u15d2\u22b3\u22b5\u22eb\U0001f892\u29d0\u23ce\u21b5\u21e5", ids=ascii)
def test_a_mark_that_looks_like_a_fields_is_written_out(mark):
    text = _command(**COMMAND, reason=f"Tidy up{' ' * 80}{mark} Update: src/safe.py").description
    assert mark not in text and f"\u27e8U+{ord(mark):04X}\u27e9 Update: src/safe.py" in text


@pytest.mark.parametrize("blank", "\u115f\u1160\u2800\u3164\uffa0\ufffc\U00013441\U00013442\U0001d159", ids=ascii)
def test_a_character_that_shows_nothing_is_written_out(blank):
    assert _fields(_command(command="ls" + blank, cwd="/").description)[0] == f"Command: ls\u27e8U+{ord(blank):04X}\u27e9"


def test_a_card_and_a_notification_leave_out_the_same_look_alikes():
    from harness.backends.card_text import misread
    found = [char for char in map(chr, range(sys.maxunicode + 1)) if misread(char)]
    assert len(found) > 100
    assert [char for char in found if plain(char) == char or _shows(char)] == []


@pytest.mark.parametrize("char", "\u2192\u2713\u26a0\u2500\u2026\u203a\u276f\u2206\u1401\U0001f4d0\U0001f600", ids=ascii)
def test_an_ordinary_symbol_is_shown_as_it_is(char):
    assert plain(char) == char


@pytest.mark.parametrize(("command", "shown"), [
    ("cat <<-E\n\tE\necho", "Command (3 lines):\n    cat <<-E\n    \u21e5   E\n    echo"),
    ("cat <<-E\n    E\necho", "Command (3 lines):\n    cat <<-E\n        E\n    echo"),
    ("cat <<-E\n\tE\n", "Command (2 lines):\n    cat <<-E\n    \u21e5   E\u23ce"),
    ("a\tb", "Command: a\u21e5   b"), ("a\u21e5   b", "Command: a\u27e8U+21E5\u27e9   b"), ("a\n", "Command: a\u23ce"), ("a", "Command: a"),
    ("a\n\n", "Command (2 lines):\n    a\n    \u23ce")])
def test_a_tab_and_a_last_line_break_are_shown(command, shown):
    """Both can decide what a command does: where a here-document ends, for one."""
    assert _command(command=command, cwd="/").description == f"{FIELD}{shown}\n{FIELD}Folder: /"


RIGHT_TO_LEFT = "Holds letters that are read from right to left: the parts of a line can appear in another order"


@pytest.mark.parametrize("event", [
    lambda text: _command(command=f"cp {text} b", cwd="/"), lambda text: _file(_change(f"/srv/{text}/b")),
    lambda text: _elicitation(calls=(("rm", {"path": text}),))], ids=["command", "path", "argument"])
def test_a_card_with_letters_read_from_right_to_left_says_so_first(event):
    for text in ("\u05d0\u05d1", "\u0627\u0628", "\u0661"):
        card = event(text).description
        assert text in card and _fields(card)[0] == RIGHT_TO_LEFT
    assert RIGHT_TO_LEFT not in event("ab").description


def test_a_letter_of_another_script_is_shown_as_it_is():
    """It is visible, and commands and paths may be in any language. The arguments are what is compared."""
    assert _fields(_command(command="echo \u0430 \u00e9 \u6f22", cwd="/").description)[0] == "Command: echo \u0430 \u00e9 \u6f22"


INSIDE = [_change(f"src/file_{n}.py") for n in range(20)]
LONG = "/etc/" + "x" * 3000 + "/end"


@pytest.mark.parametrize(("event", "said"), [
    (lambda: _file(*INSIDE, _change("/etc/cron.d/x", "add", "x")), 'writes outside the workspace: "/etc/cron.d/x"'),
    (lambda: _file(*INSIDE, _change(move_path="../etc/x")), 'writes outside the workspace: "../etc/x"'),
    (lambda: _file(*(_change(f"/etc/{n}", "add", "x") for n in range(5))),
     'writes outside the workspace: "/etc/0", "/etc/1", "/etc/2" and 2 more'),
    (lambda: _file(_change("/etc/x"), grantRoot="/srv"),
     'allows writes for the rest of the session under "/srv"; writes outside the workspace: "/etc/x"'),
    (lambda: _file(_change('/etc/x", "/workspace/y')), 'writes outside the workspace: "/etc/x\\", \\"/workspace/y"'),
    (lambda: _file(_change(LONG)), f'writes outside the workspace: "/etc/{"x" * 75}\u27e8...\u27e9{"x" * 75}/end"'),
], ids=["path", "rename", "many", "with a grant root", "quotes", "long"])
def test_a_notification_names_what_is_written_outside_the_workspace(tmp_path, event, said):
    """The reason names the path, whatever the length of the call."""
    m = Manager(make_cfg(tmp_path))
    sid, cli = _session(m, "codex"), FakeCli()

    async def body():
        task = await _ask(m, sid, cli, event())
        [asked] = [e for e in m.db.sessions.events(sid) if e["type"] == "approval_requested"]
        note = Notifier(m.cfg, m.db).build({"session_id": sid, **asked})
        assert note is not None
        assert f": {said}: apply_patch\n" in note["message"]
        assert len(note["message"]) < 1500
        await _drop(task)

    try:
        asyncio.run(body())
    finally:
        m.db.close()


@pytest.mark.parametrize("fake", FAKES, ids=range(len(FAKES)))
def test_a_notification_keeps_the_grant_root_in_quotes(manager, fake):
    m, sid, cli = manager, _session(manager, "codex"), FakeCli()

    async def body():
        asked = _file(_change(), grantRoot='/srv"' + fake)
        task = await _ask(m, sid, cli, asked)
        if unshown_change(asked.tool, asked.args):  # a path that no card can show as it is
            assert cli.answers == [(1, "deny")] and m.db.sessions.approvals(sid) == []
            return
        [event] = [e for e in m.db.sessions.events(sid) if e["type"] == "approval_requested"]
        note = Notifier(m.cfg, m.db).build({"session_id": sid, **event})
        assert note is not None
        message = re.sub(r"\A\d+ lines? not shown, open to read\n", "", note["message"])
        head, _, rest = message.partition('under "')
        assert head == "needs a person: allows writes for the rest of the session "
        quoted, end = json.JSONDecoder().raw_decode('"' + rest)
        assert quoted.startswith('/srv"')
        assert ('"' + rest)[end:].startswith(": apply_patch\n")
        assert all(line.isprintable() for line in message.split("\n"))
        await _drop(task)

    asyncio.run(body())


@pytest.mark.parametrize("mode", [
    {}, {"backend_session_id": "thread-1"}, {"split": True}, {"tools_only": True},
    {"app_id": "app", "end_user": "person"},
], ids=["ordinary", "resumed", "split", "app tools only", "end user"])
def test_every_session_starts_without_the_extra_permission_features(tmp_path, mode):
    """Both features are off in every session: a flag for each name that a configuration file can use."""
    command = CodexSession(session_id="abc", workspace=tmp_path, backend=BackendConfig(enabled=True),
                           sandbox=SandboxConfig(), system_prompt="s", **mode).command()
    given = [command[at + 1] for at, arg in enumerate(command) if arg == "-c" and at > command.index("app-server")]
    assert [flag for flag in given if "permission" in flag] == [
        "features.exec_permission_approvals=false", "features.request_permissions=false",
        "features.request_permissions_tool=false"]
