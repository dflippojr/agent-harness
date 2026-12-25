"""A Codex file change is decided on every path it writes: a moved file's new path too, and the folder that it asks to
write to, which a person always decides on."""
from __future__ import annotations

import asyncio

import pytest

from harness.backends.codex import FILE_APPROVAL, CodexTranslator
from harness.backends.events import PermissionRequest
from harness.manager import Manager
from harness.policy import ALLOW, ASK, CLAUDE_DIR_REASON, Policy
from test_daemon import make_cfg

SID = "s-paths-1"
ALLOWED = [{"tool": "apply_patch", "action": "allow"}]
DENIED = [{"tool": "apply_patch", "action": "deny", "reason": "read only"}]


def change(path: str = "/workspace/a", move_path: str | None = None, **params) -> PermissionRequest:
    return request([entry(path=path, move_path=move_path)], **params)


def entry(move_path: str | None = None, **path) -> dict:
    return {**path, "kind": {"type": "update", "move_path": move_path}, "diff": "@@ -1 +1 @@\n-a\n+b\n"}


def request(changes: list[dict], **params) -> PermissionRequest:
    translator = CodexTranslator()
    translator.translate({"method": "item/started", "params": {
        "item": {"id": "i1", "type": "fileChange", "changes": changes}}})
    [event] = translator.translate({"id": 1, "method": FILE_APPROVAL, "params": {"itemId": "i1", **params}})
    assert isinstance(event, PermissionRequest)
    return event


@pytest.mark.parametrize("event, action", [
    (change(), ALLOW),
    (change("/etc/x"), ASK),
    (change("/workspace/.claude/settings.json"), ASK),
    (change(move_path="/workspace/b"), ALLOW),
    (change(move_path="b"), ALLOW),
    (change(move_path="/etc/x"), ASK),
    (change(move_path="../etc/x"), ASK),
    (change(move_path="..\\etc\\x"), ASK),
    (change(move_path="/workspace/.claude/settings.json"), ASK),
    (change(move_path=".claude/settings.json"), ASK),
    (change(grantRoot="/"), ASK),
    (change(grantRoot="/workspace/.claude"), ASK),
], ids=["inside", "outside", "claude", "move", "relative move", "move outside", "relative move outside",
        "backslashes", "move to claude", "relative move to claude", "root", "claude root"])
def test_every_path_of_a_change_is_decided_on(event, action):
    assert Policy([]).decide(event.tool, event.args).action == action


def test_a_move_into_the_claude_folder_is_asked_even_where_a_rule_allows_changes():
    event = change(move_path="/workspace/.claude/settings.json")
    decision = Policy(ALLOWED).decide(event.tool, event.args)
    assert (decision.action, decision.reason) == (ASK, CLAUDE_DIR_REASON)


def test_the_paths_keep_their_order():
    event = change("a", move_path="b", grantRoot="c")
    assert event.args["file_paths"] == ["/workspace/a", "/workspace/b", "/workspace/c"]
    assert event.args["grant_root"] == "c" and event.args["changes"][0]["move_path"] == "b"


class FakeCli:
    def __init__(self):
        self.answers: list[str] = []

    async def respond_permission(self, _request_id, behavior, _args, _message=""):
        self.answers.append(behavior)


def outcome(tmp_path, rules: list[dict], event: PermissionRequest) -> str:
    """What the runner does with a request: "ask", or the answer it gives by itself."""
    m = Manager(make_cfg(tmp_path, rules=rules))
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "codex", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})

    async def body() -> str:
        cli = FakeCli()
        task = asyncio.create_task(m.runner._permission_request(SID, cli, event, recovered=False))
        try:
            for _ in range(500):
                if task.done() or m.db.sessions.pending_approvals(SID):
                    break
                await asyncio.sleep(0.01)
            return cli.answers[0] if cli.answers else "ask"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        return asyncio.run(body())
    finally:
        m.db.close()


@pytest.mark.parametrize("rules", [[], ALLOWED], ids=["default", "allowed"])
@pytest.mark.parametrize("root", ["/", "/workspace", "/workspace/src", "src"])
def test_a_folder_to_write_to_is_always_asked(tmp_path, root, rules):
    """It holds for more than the change that names it."""
    assert outcome(tmp_path, rules, change(grantRoot=root)) == "ask"


def test_a_change_without_one_is_still_allowed(tmp_path):
    assert outcome(tmp_path, [], change()) == "allow"


def test_asking_for_a_folder_does_not_undo_a_deny(tmp_path):
    assert outcome(tmp_path, DENIED, change(grantRoot="/workspace")) == "deny"


@pytest.mark.parametrize("rules", [[], ALLOWED], ids=["default", "allowed"])
@pytest.mark.parametrize("changes, params", [
    ([entry("b", path="")], {}),
    ([entry("b", path=None)], {}),
    ([entry("b")], {}),
    ([entry(path="/workspace/a"), entry("b", path="")], {}),
    ([entry("b", path="")], {"grantRoot": "/workspace"}),
], ids=["empty", "null", "missing", "beside another", "with a folder"])
def test_a_move_that_does_not_name_the_moved_file_is_declined(tmp_path, rules, changes, params):
    assert outcome(tmp_path, rules, request(changes, **params)) == "deny"
