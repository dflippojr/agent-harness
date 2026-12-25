"""Notifications about a network request name its host, port and protocol (#1250).

Codex asks for a network request with no command, so without the target the "Approved" and "Denied" notifications
showed only the globe."""
from __future__ import annotations

import pytest

from harness import taint
from harness.manager import Manager
from harness_modules.notifications.service import Notifier
from test_daemon import make_cfg

SID = "s-net-1"
ON_CARD = "details not shown, open to read\n"  # a request that names no command is decided on its card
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
        "asked": f"{ON_CARD}network access: 🌐 https one.example port 443",
        "approved": f"{ON_CARD}🌐 https one.example port 443",
        "denied": f"{ON_CARD}🌐 https one.example port 443"}


@pytest.mark.parametrize("args, text", [
    ({"port": None}, "🌐 https one.example port unknown"),
    ({"command": "make  fetch"}, "🌐 https one.example port 443: make ␣fetch"),
    ({"command": "x" * 300}, "🌐 https one.example port 443: " + "x" * 300),
    ({"protocol": ""}, "🌐 one.example port 443"),
    ({"host": "a" * 249 + ".com"}, "🌐 https " + "a" * 249 + ".com port 443"),
    ({"host": "a" * 300}, "🌐 https " + "a" * 300 + " port 443"),
    ({"host": "one\n\n example"}, "🌐 https one⏎\n⏎\n example port 443"),
])
def test_the_target_beside_a_command_and_with_odd_values(tmp_path, args, text):
    first = "" if args.get("command") else ON_CARD
    assert notifications(tmp_path, {**CODEX_ARGS, **args}) == {
        "asked": f"{first}network access: {text}", "approved": first + text, "denied": first + text}


def test_a_request_without_a_port_key_says_the_port_is_unknown(tmp_path):
    args = {k: v for k, v in CODEX_ARGS.items() if k != "port"}
    assert notifications(tmp_path, args)["approved"] == f"{ON_CARD}🌐 https one.example port unknown"


@pytest.mark.parametrize("reason", [
    "Allow https one.example port 443?", "Fetch https://one.example:443/x", "Fetch 'HTTPS://ONE.example:443'."])
def test_the_question_does_not_repeat_a_target_its_reason_names_in_full(tmp_path, reason):
    messages = notifications(tmp_path, CODEX_ARGS, reason)
    assert messages["asked"] == f"{ON_CARD}{reason}: 🌐"
    assert messages["approved"] == messages["denied"] == f"{ON_CARD}🌐 https one.example port 443"


@pytest.mark.parametrize("reason", [
    # The host in another role: the owner must still read where the request goes.
    taint.reason([{"origin": "one.example"}]),
    "Fetch https://two.example/one.example",
    "Fetch https://two.example/?next=https://one.example:443",
    # Another target, or only a part of this one.
    "Fetch https://one.example/443",
    "Fetch http://one.example:443",
    "Fetch https://one.example:4430",
    "Fetch https://one.example.org:443",
    "Fetch https://sub.one.example:443",
    "Fetch https://one.example:443@two.example",
    "Fetch https://oneXexample:443",
])
def test_the_question_names_the_whole_target_unless_its_reason_does(tmp_path, reason):
    assert notifications(tmp_path, CODEX_ARGS, reason)["asked"] == f"{ON_CARD}{reason}: 🌐 https one.example port 443"


def test_an_unknown_port_is_said_even_when_the_reason_names_the_host(tmp_path):
    asked = notifications(tmp_path, {**CODEX_ARGS, "port": None}, "Fetch https://one.example")["asked"]
    assert asked == f"{ON_CARD}Fetch https://one.example: 🌐 https one.example port unknown"


@pytest.mark.parametrize("tool", ["run_shell", "Bash", "exec_command"])
@pytest.mark.parametrize("args, text", [
    ({"command": "make test"}, "make test"),
    ({"command": "make fetch", "network": True}, "🌐 make fetch"),
    ({"command": "ls", "host": ""}, "ls"),
])
def test_a_shell_call_without_a_host_reads_as_before(tmp_path, tool, args, text):
    assert notifications(tmp_path, args, tool=tool) == {
        "asked": f"network access: {text}", "approved": text, "denied": text}


@pytest.mark.parametrize("tool", ["run_shell", "Bash", "exec_command"])
def test_a_network_request_without_a_host_or_a_command_says_that_its_details_are_missing(tmp_path, tool):
    missing, text = ON_CARD, "🌐\nprotocol: https\nport: 443"
    assert notifications(tmp_path, {"command": "", "network": True, "protocol": "https", "port": 443}, tool=tool) == {
        "asked": f"{missing}network access: {text}", "approved": missing + text, "denied": missing + text}
