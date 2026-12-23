"""Notifications about a network request name its host, port and protocol (#1250).

Codex asks for a network request with no command, so without the target the "Approved" and "Denied" notifications
showed only the globe."""
from __future__ import annotations

from harness.manager import Manager
from harness_modules.notifications.service import Notifier
from test_daemon import make_cfg

SID = "s-net-1"
CODEX_ARGS = {"command": "", "cwd": "", "network": True, "host": "one.example", "protocol": "https", "port": 443}


def notifications(tmp_path, args: dict, reason: str = "network access", tool: str = "exec_command") -> dict[str, str]:
    """The message of each notification built for one stored approval."""
    m = Manager(make_cfg(tmp_path))
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "codex", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    m.db.sessions.insert_approval({"id": "a1", "session_id": SID, "tool_call_id": "c1", "tool": tool,
                                   "args": args, "reason": reason})
    notifier = Notifier(m.cfg, m.db)

    def build(kind: str, **data) -> dict:
        note = notifier.build({"type": kind, "session_id": SID, "data": {"id": "a1", **data}})
        assert note is not None
        return note

    built = [build("approval_requested", tool=tool, args=args, reason=reason),
             build("approval_decided", status="approved"), build("approval_decided", status="denied")]
    assert [n["title"] for n in built] == ["Approve? t", "✅ Approved: t", "🚫 Denied: t"]
    return dict(zip(("asked", "approved", "denied"), (n["message"] for n in built), strict=True))


def test_every_notification_names_the_target_of_a_codex_network_request(tmp_path):
    assert notifications(tmp_path, CODEX_ARGS) == {
        "asked": "network access: 🌐 https one.example port 443",
        "approved": "🌐 https one.example port 443",
        "denied": "🌐 https one.example port 443"}
