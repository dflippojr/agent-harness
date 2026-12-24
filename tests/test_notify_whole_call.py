"""An approval's notification offers Approve only when its text holds the whole call, with the line ends marked.
Otherwise it says how much is missing, keeps Deny, and opens the card when tapped."""
from __future__ import annotations

import json

import pytest

from harness import delegate_edit
from harness.llm import Completion
from harness.manager import Manager
from harness_modules.notifications.service import Notifier
from test_api import PUBLIC as SERVER, make_client, wait_for
from test_daemon import call, make_cfg

SID = "s-whole-1"
PUBLIC = "https://harness.example"
MAX_BYTES, MAX_LINES = 1000, 12  # what a notification shows whole


@pytest.fixture
def notify(tmp_path):
    """Store one approval and build its notifications: (the question, the message after the decision)."""
    m = Manager(make_cfg(tmp_path))
    m.cfg.public_url = PUBLIC
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "local", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    notifier = Notifier(m.cfg, m.db)

    def build(tool: str, args: dict, reason: str = "asks", detail: str = "") -> tuple[dict, dict]:
        approval = {"id": "a1", "session_id": SID, "tool_call_id": "c1", "tool": tool, "args": args,
                    "reason": reason, "detail": detail}
        m.db.sessions.insert_approval(approval)
        asked = notifier.build({"type": "approval_requested", "session_id": SID, "data": approval})
        decided = notifier.build({"type": "approval_decided", "session_id": SID,
                                  "data": {"id": "a1", "status": "approved"}})
        assert asked is not None and decided is not None
        assert asked["click"] == f"{PUBLIC}/#/s/{SID}/approval/a1"  # a tap opens the card in every case
        return asked, decided

    return build


def buttons(note: dict) -> list[str]:
    return [action["label"] for action in note["actions"]]


def shown_whole(note: dict) -> bool:
    assert buttons(note) in (["Approve", "Deny"], ["Deny"])
    whole = "Approve" in buttons(note)
    assert whole == ("open to read" not in note["message"])
    return whole


# --- a call that fits -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("tool", ["run_shell", "Bash", "exec_command"])
def test_a_command_with_line_breaks_shows_where_its_lines_end(notify, tool):
    asked, decided = notify(tool, {"command": "cd app\n\nmake  test\n"})
    assert asked["message"] == "asks: cd app⏎\n⏎\nmake  test⏎\n"
    assert decided["message"] == "cd app⏎\n⏎\nmake  test⏎\n"
    assert buttons(asked) == ["Approve", "Deny"]


@pytest.mark.parametrize("tool, args, text", [
    ("run_shell", {"command": "make", "timeout": 600, "network": True}, "🌐 make\ntimeout: 600"),
    ("run_shell", {"command": "make", "network": False}, "make"),
    ("Bash", {"command": "make", "run_in_background": True}, "make\nrun_in_background: true"),
    ("exec_command", {"command": "make", "cwd": "/workspace/app"}, "make\ncwd: /workspace/app"),
    ("write_file", {"path": "a.txt", "content": "one\ntwo\n"}, "write_file a.txt\ncontent: one⏎\ntwo⏎\n"),
    ("write_file", {"path": "a.txt", "content": ""}, 'write_file a.txt\ncontent: ""'),
    ("edit_file", {"path": "a.txt", "old_text": "x", "new_text": "y"}, "edit_file a.txt\nold_text: x\nnew_text: y"),
    ("git_clone", {"url": "https://one.example/r", "dest": "d", "branch": "b"},
     "git clone https://one.example/r\ndest: d\nbranch: b"),
    ("restart_service", {"service": "web"}, "restart web"),
    ("rebuild_service", {"service": "web"}, "rebuild and restart web"),
    ("memory_write", {"path": "n.md", "content": "c", "summary": "add n"}, "add n (n.md)\ncontent: c"),
    ("WebFetch", {"url": "https://one.example/", "prompt": "sum it up"},
     "WebFetch\nurl: https://one.example/\nprompt: sum it up"),
    ("MultiEdit", {"file_path": "/x", "edits": [{"old_string": "a\nb", "new_string": "æ"}]},
     'MultiEdit\nfile_path: /x\nedits: [{"old_string": "a\\nb", "new_string": "æ"}]'),
])
def test_every_argument_is_in_the_text(notify, tool, args, text):
    asked, decided = notify(tool, args)
    assert asked["message"] == f"asks: {text}" and decided["message"] == text
    assert shown_whole(asked)


def test_an_argument_does_not_read_as_a_line_of_the_command(notify):
    """Only a line break inside the call carries the mark; the break before the next argument does not."""
    asked, _ = notify("run_shell", {"command": "make\ntimeout: 5", "timeout": 600})
    assert asked["message"] == "asks: make⏎\ntimeout: 5\ntimeout: 600"


def test_a_command_longer_than_300_characters_keeps_its_button(notify):
    command = "python -m pytest " + " ".join(f"tests/test_module_{n}.py" for n in range(20))
    assert 400 < len(command) < 600
    asked, _ = notify("run_shell", {"command": command})
    assert asked["message"] == f"asks: {command}" and shown_whole(asked)


# --- a call that does not fit -----------------------------------------------------------------------------------------

def test_a_long_script_says_how_many_lines_are_missing(notify):
    asked, decided = notify("run_shell", {"command": "\n".join(f"step {n}" for n in range(MAX_LINES + 3))})
    first = "⏎\n".join(f"step {n}" for n in range(MAX_LINES)) + "⏎…"
    assert asked["message"] == f"3 lines not shown, open to read\nasks: {first}"
    assert decided["message"] == f"3 lines not shown, open to read\n{first}"
    assert buttons(asked) == ["Deny"]
    assert asked["actions"][0]["url"].endswith("/deny")


def test_a_long_line_says_how_many_characters_are_missing(notify):
    asked, _ = notify("run_shell", {"command": "x" * 2000})
    note, _, rest = asked["message"].partition("\n")
    shown = rest.removeprefix("asks: ").removesuffix("…")
    assert note == f"{2000 - len(shown)} characters not shown, open to read" and set(shown) == {"x"}
    assert buttons(asked) == ["Deny"]


def test_the_last_character_that_fits_decides(notify):
    room = MAX_BYTES - len(json.dumps("asks: "))
    asked, _ = notify("run_shell", {"command": "x" * room})
    assert shown_whole(asked) and asked["message"] == "asks: " + "x" * room


def test_one_character_more_does_not_fit(notify):
    asked, _ = notify("run_shell", {"command": "x" * (MAX_BYTES - len(json.dumps("asks: ")) + 1)})
    assert not shown_whole(asked)


@pytest.mark.parametrize("char", ["æ", "🙂", "&", "<", '"', "\n"], ids=ascii)
def test_the_limit_counts_the_bytes_that_are_sent(notify, char):
    asked, _ = notify("run_shell", {"command": char * (MAX_BYTES // 2)})
    assert not shown_whole(asked)


@pytest.mark.parametrize("tool, args", [
    ("write_file", {"path": "a.txt", "content": "x" * 5000}),
    ("edit_file", {"path": "a.txt", "old_text": "a", "new_text": "line\n" * 50}),
    ("memory_edit", {"path": "n.md", "summary": "s", "old_text": "a", "new_text": "x" * 5000}),
    ("restart_service", {"service": "web", "note": "x" * 5000}),
    ("apply_patch", {"file_paths": ["/x"], "patch": "+a\n" * 50}),
    ("mcp__one__tool", {"body": "x" * 5000}),
])
def test_long_text_in_any_argument_counts(notify, tool, args):
    asked, decided = notify(tool, args)
    assert not shown_whole(asked) and "not shown, open to read" in decided["message"]


def test_the_reason_beside_the_call_counts(notify):
    asked, _ = notify("run_shell", {"command": "make"}, reason="r" * 2000)
    assert not shown_whole(asked)


def test_the_reason_keeps_its_line_breaks(notify):
    asked, _ = notify("run_shell", {"command": "make"}, reason="one\ntwo")
    assert asked["message"] == "one⏎\ntwo: make" and shown_whole(asked)


@pytest.mark.parametrize("prefix", ["", "mcp__harness__"])
def test_a_change_that_only_the_card_holds_is_shown_or_counted(notify, prefix):
    tool = prefix + delegate_edit.APPLY
    asked, _ = notify(tool, {"patch_id": "p1"}, detail="--- a/x\n+++ b/x\n-a\n+b")
    assert asked["message"] == f"asks: {tool}\npatch_id: p1\nchange: --- a/x⏎\n+++ b/x⏎\n-a⏎\n+b"
    assert shown_whole(asked)


def test_a_long_change_that_only_the_card_holds_has_no_approve_button(notify):
    asked, _ = notify(delegate_edit.APPLY, {"patch_id": "p1"}, detail="+a\n" * 50)
    assert not shown_whole(asked)


# --- characters the phone does not show as they are --------------------------------------------------------------------

@pytest.mark.parametrize("char", [
    "\r", "\x00", "\x1b", "\x7f", "\x85",          # control characters
    "\u200b", "\u200d", "\u2060", "\ufeff", "\u00ad",  # no width
    "\u202e", "\u2066", "\u200f",                  # direction marks
    "\u2028", "\u2029", "\u00a0", "\u3000",        # other line ends and spaces
    "\u05d0", "\u0627",                            # letters that turn the direction of the text
    "\u0301", "\ufe0f", "\U000e0101",              # marks on the character before
    "\u115f", "\u3164", "\uffa0", "\u2800",        # letters and symbols with an empty picture
    "\U000e0041", "\ue000", "\ud800",              # tags, private use, half a pair
    "⏎", "⇥", "␣", "□",                            # the notification's own marks
], ids=ascii)
def test_a_character_that_does_not_show_takes_the_button_away(notify, char):
    asked, decided = notify("run_shell", {"command": f"echo a{char}b"})
    assert asked["message"] == "1 character not shown, open to read\nasks: echo a□b"
    assert decided["message"] == "1 character not shown, open to read\necho a□b"
    assert buttons(asked) == ["Deny"]
    json.dumps(asked, ensure_ascii=False).encode("utf-8")  # it can be sent


def test_tabs_and_spaces_at_the_end_are_marked(notify):
    asked, _ = notify("run_shell", {"command": "printf\tx  "})
    assert asked["message"] == "asks: printf⇥x␣␣" and shown_whole(asked)


def test_letters_of_other_languages_keep_the_button(notify):
    asked, _ = notify("run_shell", {"command": "git commit -m 'blåbær — 日本 🙂'"})
    assert asked["message"] == "asks: git commit -m 'blåbær — 日本 🙂'" and shown_whole(asked)


# --- the decision itself ----------------------------------------------------------------------------------------------

def test_a_running_server_sends_a_long_call_with_deny_only_and_deny_decides_it(tmp_path):
    rules = [{"tool": "read_file", "action": "ask", "reason": "test gate"}]  # a call every platform can ask about
    steps = [Completion(tool_calls=[call("read_file", 0, path="d/" * 1000)]), Completion(content="all done")]
    client, m, sent = make_client(tmp_path, steps, rules=rules)
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        note = wait_for(lambda: next((p for p in sent if p.get("actions")), None))
        approval = m.db.sessions.pending_approvals(sid)[0]
        assert buttons(note) == ["Deny"] and "characters not shown, open to read" in note["message"]
        assert note["click"] == f"{SERVER}/#/s/{sid}/approval/{approval['id']}"
        assert client.post(note["actions"][0]["url"][len(SERVER):]).json()["status"] == "denied"
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")


def test_without_a_public_address_a_long_call_still_says_it_is_cut(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m.cfg.public_url = ""
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "local", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    m.db.sessions.insert_approval({"id": "a1", "session_id": SID, "tool_call_id": "c1", "tool": "run_shell",
                                   "args": {"command": "x" * 2000}, "reason": "asks"})
    asked = Notifier(m.cfg, m.db).build({"type": "approval_requested", "session_id": SID,
                                         "data": {"id": "a1"}})
    assert asked is not None and "actions" not in asked and "not shown, open to read" in asked["message"]
