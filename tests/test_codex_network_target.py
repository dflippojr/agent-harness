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
            assert asked["message"] == "command needs network access: 🌐 https one.example port 443"
            assert decided["message"] == "🌐 https one.example port 443"

    asyncio.run(body())
