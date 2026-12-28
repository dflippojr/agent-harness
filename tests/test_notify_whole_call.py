"""An approval's notification offers Approve only when its text holds the whole call, with the line ends marked.
Otherwise it says how much is missing, keeps Deny, and opens the card when tapped."""
from __future__ import annotations

import itertools
import json
import sys

import pytest

from harness import delegate_edit, runner
from harness.backends.claude import ClaudeTranslator
from harness.backends.card_text import with_remark
from harness.backends.codex import COMMAND_APPROVAL, ELICITATION, FILE_APPROVAL, CodexTranslator
from harness.fileops import file_diff
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness_modules.notifications.service import Notifier
from test_api import PUBLIC as SERVER, make_client, wait_for
from test_daemon import call, make_cfg
from waits import looks_no_more

SID = "s-whole-1"
PUBLIC = "https://harness.example"
MAX_BYTES, MAX_LINES, COLUMNS = 1000, 12, 32  # what a notification shows whole; a long line counts as it wraps


@pytest.fixture
def notify(tmp_path):
    """Store one approval and build its notifications: (the question, the message after the decision)."""
    m = Manager(make_cfg(tmp_path))
    m.cfg.public_url = PUBLIC
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "local", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    notifier, ids = Notifier(m.cfg, m.db), itertools.count(1)

    def build(tool: str, args: dict, reason: str = "asks", detail: str = "", **row) -> tuple[dict, dict]:
        aid = f"a{next(ids)}"
        approval = {"id": aid, "session_id": SID, "tool_call_id": "c1", "tool": tool, "args": args,
                    "reason": reason, "detail": detail, **row}
        m.db.sessions.insert_approval(approval)
        asked = notifier.build({"type": "approval_requested", "session_id": SID, "data": approval})
        decided = notifier.build({"type": "approval_decided", "session_id": SID,
                                  "data": {"id": aid, "status": "approved"}})
        assert asked is not None and decided is not None
        assert asked["click"] == f"{PUBLIC}/#/s/{SID}/approval/{aid}"  # a tap opens the card in every case
        return asked, decided

    return build


def card(old: str, new: str, path: str = "a.txt") -> str:
    """The diff on a file change's card."""
    return "\n".join(file_diff(old, new, f"a/{path}", f"b/{path}"))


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
    assert asked["message"] == "asks: cd app⏎\n⏎\nmake ␣test⏎\n"
    assert decided["message"] == "cd app⏎\n⏎\nmake ␣test⏎\n"
    assert buttons(asked) == ["Approve", "Deny"]


@pytest.mark.parametrize("tool, args, text", [
    ("run_shell", {"command": "make", "timeout": 600, "network": True}, "🌐 make\ntimeout: 600"),
    ("run_shell", {"command": "make", "network": False}, "make"),
    ("Bash", {"command": "make", "run_in_background": True}, "make\nrun_in_background: true"),
    ("exec_command", {"command": "make", "cwd": "/workspace/app"}, "make\ncwd: /workspace/app"),
    ("git_clone", {"url": "https://one.example/r", "dest": "d", "branch": "b"},
     "git clone https://one.example/r\ndest: d\nbranch: b"),
    ("restart_service", {"service": "web"}, "restart web"),
    ("rebuild_service", {"service": "web"}, "rebuild and restart web"),
    ("WebFetch", {"url": "https://one.example/", "prompt": "sum it up"},
     "WebFetch\nurl: https://one.example/\nprompt: sum it up"),
    ("MultiEdit", {"file_path": "/x", "edits": [{"old_string": "a\nb", "new_string": "æ"}]},
     'MultiEdit\nfile_path: /x\nedits: [{"old_string": "a\\nb", "new_string": "æ"}]'),
])
def test_every_argument_is_in_the_text(notify, tool, args, text):
    asked, decided = notify(tool, args)
    assert asked["message"] == f"asks: {text}" and decided["message"] == text
    assert shown_whole(asked)


@pytest.mark.parametrize("tool, args, text, detail", [
    ("write_file", {"path": "a.txt", "content": "one\ntwo\n"}, "write_file a.txt\ncontent: one⏎\ntwo⏎\n",
     card("", "one\ntwo\n")),
    ("edit_file", {"path": "a.txt", "old_text": "x", "new_text": "y"}, "edit_file a.txt\nold_text: x\nnew_text: y",
     card("a\nx\n", "a\ny\n")),
    ("edit_file", {"path": "a.txt", "old_text": "x", "new_text": ""}, 'edit_file a.txt\nold_text: x\nnew_text: ""',
     card("a\nx\n", "a\n\n")),
])
def test_every_argument_of_a_file_change_is_in_the_text(notify, tool, args, text, detail):
    asked, decided = notify(tool, args, detail=detail)
    assert asked["message"] == f"asks: {text}" and decided["message"] == text
    assert shown_whole(asked)


def test_an_argument_does_not_read_as_a_line_of_the_command(notify):
    """Only a line break inside the call carries the mark; the break before the next argument does not."""
    asked, _ = notify("run_shell", {"command": "make\ntimeout: 5", "timeout": 600})
    assert asked["message"] == "asks: make⏎\ntimeout: 5\ntimeout: 600"


def test_a_command_longer_than_300_characters_keeps_its_button(notify):
    command = "git commit -m '" + "The parser now reads its last line once. " * 8 + "'"
    assert 300 < len(command) < 350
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


def test_the_last_byte_that_fits_decides(notify):
    room = (MAX_BYTES - len(json.dumps("asks: "))) // 6  # ntfy writes < as six bytes
    asked, _ = notify("run_shell", {"command": "<" * room})
    assert shown_whole(asked) and asked["message"] == "asks: " + "<" * room
    asked, _ = notify("run_shell", {"command": "<" * (room + 1)})
    assert not shown_whole(asked)


@pytest.mark.parametrize("command, more", [
    ("x" * COLUMNS * (MAX_LINES - 1), "x"),              # one word, on the rows after "asks:"
    ("日" * (COLUMNS // 2) * (MAX_LINES - 1), "日"),      # letters of two columns
    (" ".join(["y" * 17] * MAX_LINES), " " + "y" * 17),  # a row has room for one of these words
    ("\n".join(["z" * COLUMNS] * 6), "\nz"),             # its line-end mark puts each line on two rows
], ids=["one word", "wide letters", "words", "lines"])
def test_a_long_line_counts_as_the_rows_it_takes_on_a_narrow_phone(notify, command, more):
    asked, _ = notify("run_shell", {"command": command})
    assert shown_whole(asked)
    asked, _ = notify("run_shell", {"command": command + more})
    assert not shown_whole(asked)
    assert "\nasks: " in asked["message"] and not asked["message"].startswith("0 ")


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


# --- what only the card has -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("prefix", ["", "mcp__harness__"])
@pytest.mark.parametrize("old, missing", [
    ("one\ntwo\nthree\n", "3 removed lines"), ("x\none\n", "1 removed line"), ("x\nx\n", "1 removed line")])
def test_a_write_that_removes_lines_is_decided_on_the_card(notify, prefix, old, missing):
    asked, decided = notify(prefix + "write_file", {"path": "a.txt", "content": "x\n"}, detail=card(old, "x\n"))
    assert asked["message"].startswith(f"{missing} not shown, open to read\nasks: ")
    assert decided["message"].startswith(f"{missing} not shown, open to read\n")
    assert not shown_whole(asked)


def test_a_write_that_only_adds_lines_keeps_its_button(notify):
    asked, _ = notify("write_file", {"path": "a.txt", "content": "one\ntwo\n"}, detail=card("one\n", "one\ntwo\n"))
    assert shown_whole(asked)


def test_an_edit_that_joins_the_next_line_removes_that_line_too(notify):
    asked, _ = notify("edit_file", {"path": "a.txt", "old_text": "b\n", "new_text": "new "},
                      detail=card("a\nb\nc\n", "a\nnew c\n"))
    assert not shown_whole(asked) and asked["message"].startswith("1 removed line not shown, open to read\n")


@pytest.mark.parametrize("old_text, whole", [("  b = 1\n", True), ("  b = 1\n  c = 2", True), ("b = 1", False)])
def test_an_edit_shows_every_line_it_removes_or_has_no_approve_button(notify, old_text, whole):
    old, new_text = "a = 0\n  b = 1\n  c = 2\n", "new\n" if old_text.endswith("\n") else "new"
    asked, _ = notify("edit_file", {"path": "a.txt", "old_text": old_text, "new_text": new_text},
                      detail=card(old, old.replace(old_text, new_text)))
    assert shown_whole(asked) == whole
    assert whole or asked["message"].startswith("1 removed line not shown, open to read\n")


@pytest.mark.parametrize("detail", ["", "not a diff", "s\n\nnot a diff", "--- a/x\n+++ b/x\nnot a diff"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "memory_write", "memory_edit"])
def test_a_file_change_without_a_readable_diff_is_decided_on_the_card(notify, tool, detail):
    asked, _ = notify(tool, {"path": "x", "content": "a", "old_text": "a", "new_text": "b", "summary": "s"},
                      detail=detail)
    assert not shown_whole(asked)


def test_a_stored_change_without_its_text_is_decided_on_the_card(notify):
    asked, _ = notify(delegate_edit.APPLY, {"patch_id": "p1"})
    assert not shown_whole(asked)


COMMAND = {"command": "make test", "description": "Run the tests"}
NETWORK = {"command": "", "cwd": "", "network": True, "host": "one.example", "protocol": "https", "port": 443}


@pytest.mark.parametrize("tool, args, detail, whole", [
    ("Bash", COMMAND, "Run the tests", True),
    ("exec_command", COMMAND, "make test", True),
    ("exec_command", NETWORK, "Network request: https one.example port 443", False),  # it does not say for which command
    ("exec_command", {**NETWORK, "command": "make"}, "Network request: https one.example port 443\nmake", True),
    # a detail that is not in a form the notification knows
    ("exec_command", NETWORK, "Network request: https two.example port 443", False),
    ("exec_command", NETWORK, "to read the list", False),
    ("exec_command", NETWORK, "Network request: https one.example port 443\none\ntwo", False),
    ("exec_command", {**NETWORK, "host": ""}, "to read the list", False),
    ("exec_command", COMMAND, "▸ Command: make test\n▸ Folder: /workspace", False),
    ("Bash", COMMAND, "▸ Tool: Bash\n▸ Command: make test", False),
    # kinds of call whose card text is not known to be the model's
    ("run_shell", COMMAND, "to run the tests", False),
    ("restart_service", {"service": "web"}, "to load the settings", False),
    ("Write", {"file_path": "/x", "content": "a"}, "to add a file", False),
    ("WebFetch", {"url": "https://one.example/"}, "", True),
    ("WebFetch", {"url": "https://one.example/"}, "Read a page", False),
])
def test_text_that_only_the_card_has_takes_the_button_away(notify, tool, args, detail, whole):
    asked, _ = notify(tool, args, detail=detail)
    assert shown_whole(asked) == whole
    assert whole or asked["message"].startswith("details not shown, open to read\nasks: ")


@pytest.mark.parametrize("tool", ["mcp__one__tool", "mcp__harness__new_tool", "new_tool", "Task", "Write",
                                  "NotebookEdit", "propose_skill", ""])
def test_a_kind_of_call_that_nobody_has_looked_at_has_no_approve_button(notify, tool):
    asked, _ = notify(tool, {"body": "x"})
    assert not shown_whole(asked) and asked["message"].startswith("details not shown, open to read\n")


# --- a file change that Codex asks about ------------------------------------------------------------------------------

def codex_change(kind: object, path: str = "/srv/x.conf", **params) -> tuple[str, dict, str]:
    """The tool, arguments and detail of the approval for one file change."""
    translator = CodexTranslator()
    translator.translate({"method": "item/started", "params": {"item": {
        "id": "i1", "type": "fileChange", "changes": [{"path": path, "kind": kind, "diff": "a=1\n"}]}}})
    [event] = translator.translate({"id": 1, "method": FILE_APPROVAL, "params": {"itemId": "i1", **params}})
    return event.tool, event.args, event.description


@pytest.mark.parametrize("kind", ["add", "delete", "update"])
def test_a_codex_file_change_says_what_it_does_to_the_file(notify, kind):
    tool, args, detail = codex_change({"type": kind})
    asked, _ = notify(tool, args, detail=detail)
    assert f'"kind": "{kind}"' in asked["message"] and shown_whole(asked)


def test_a_codex_file_change_names_the_new_path_of_a_moved_file(notify):
    tool, args, detail = codex_change({"type": "update", "move_path": "/srv/y.conf"})
    asked, _ = notify(tool, args, detail=detail)
    assert "/srv/y.conf" in asked["message"] and shown_whole(asked)


def test_a_codex_file_change_names_the_folder_it_asks_for(notify):
    tool, args, detail = codex_change({"type": "add"}, grantRoot="/srv/app")
    asked, _ = notify(tool, args, detail=detail)
    assert "\ngrant_root: /srv/app" in asked["message"] and shown_whole(asked)


@pytest.mark.parametrize("kind", [None, "delete", {}, {"type": ""}, {"type": "link"}, {"type": ["add"]}])
def test_a_codex_file_change_of_an_unknown_kind_has_no_approve_button(notify, kind):
    tool, args, detail = codex_change(kind)
    asked, _ = notify(tool, args, detail=detail)
    assert not shown_whole(asked)


@pytest.mark.parametrize("args", [
    {"file_paths": ["/x"], "patch": "a"},  # an approval stored before the arguments said what a change does
    {"file_paths": ["/x"], "patch": "", "changes": [], "grant_root": "/x"},
    {"file_paths": ["/x"], "patch": "a", "changes": "add"},
    {"file_paths": ["/x"], "patch": "a", "changes": [{"path": "/x", "kind": "add"}, "y"]},
    # a change without a path, or an update that does not say what it changes
    {"file_paths": ["/x"], "patch": "a", "changes": [{"path": "/x", "kind": "add"}, {"path": "", "kind": "delete"}]},
    {"file_paths": ["/x"], "patch": "a", "changes": [{"path": " ", "kind": "add", "diff_lines": 1}]},
    {"file_paths": ["/x"], "patch": "", "changes": [{"path": "/x", "kind": "update", "diff_lines": 0}]},
    {"file_paths": ["/x"], "patch": "", "changes": [{"path": "/x", "kind": "update"}]},
    {"file_paths": ["/x"], "patch": "", "changes": [{"path": "/x", "kind": "update", "move_path": ""}]},
])
def test_a_codex_file_change_that_does_not_name_its_changes_has_no_approve_button(notify, args):
    asked, _ = notify("apply_patch", args)
    assert not shown_whole(asked)


@pytest.mark.parametrize("change", [
    {"kind": "add", "diff_lines": 0}, {"kind": "delete", "diff_lines": 0},  # an empty file
    {"kind": "update", "move_path": "/y", "diff_lines": 0},                  # only a move
])
def test_a_codex_file_change_that_needs_no_text_keeps_its_button(notify, change):
    asked, _ = notify("apply_patch", {"file_paths": ["/x"], "changes": [{"path": "/x", **change}], "patch": ""})
    assert shown_whole(asked)


def test_an_entry_of_a_codex_file_change_that_is_no_change_is_not_left_out(notify):
    translator = CodexTranslator()
    translator.translate({"method": "item/started", "params": {"item": {"id": "i1", "type": "fileChange", "changes": [
        {"path": "/srv/x", "kind": {"type": "add"}, "diff": "a"}, "odd"]}}})
    [event] = translator.translate({"id": 1, "method": FILE_APPROVAL, "params": {"itemId": "i1"}})
    asked, _ = notify(event.tool, event.args, detail=event.description)
    assert not shown_whole(asked)


def test_a_codex_command_without_a_reason_keeps_its_button(notify):
    [event] = CodexTranslator().translate({"id": 1, "method": COMMAND_APPROVAL, "params": {
        "command": "make test", "cwd": "/workspace"}})
    asked, _ = notify(event.tool, event.args, detail=event.description)
    assert shown_whole(asked)


# --- what the model says about its request -----------------------------------------------------------------------------

CODEX, CLAUDE = "▸ Reason from Codex: ", "▸ About this request, written by the model: "
DESCRIPTION = "▸ Description, written by the model: "
CHANGE = {"file_paths": ["/x"], "changes": [{"path": "/x", "kind": "add", "diff_lines": 1}], "patch": "a"}


@pytest.mark.parametrize("tool, args, detail, last", [
    ("exec_command", {"command": "make"}, "to run the tests", CODEX + "to run the tests"),
    ("exec_command", {**NETWORK, "command": "make"}, "Network request: https one.example port 443\nto read the list",
     CODEX + "to read the list"),
    ("apply_patch", CHANGE, "needs more access", CODEX + "needs more access"),
    ("Bash", {"command": "make"}, "Run the tests", CLAUDE + "Run the tests"),
    ("Edit", {"file_path": "/x", "old_string": "a", "new_string": "b"}, "Fix a word", CLAUDE + "Fix a word"),
    ("MultiEdit", {"file_path": "/x", "edits": []}, "Fix a word", CLAUDE + "Fix a word"),
])
def test_what_the_model_says_is_the_last_line_and_named_as_such(notify, tool, args, detail, last):
    alone, _ = notify(tool, args)
    asked, decided = notify(tool, args, detail=detail)
    assert asked["message"] == f"{alone['message']}\n{last}" and shown_whole(asked)
    assert decided["message"] == asked["message"].removeprefix("asks: ")


def test_the_description_of_a_bash_call_comes_after_its_other_arguments(notify):
    args = {"description": "Run the tests", "command": "make test", "timeout": 5}
    asked, _ = notify("Bash", args, detail="Run the tests")
    assert asked["message"] == f"asks: make test\ntimeout: 5\n{DESCRIPTION}Run the tests" and shown_whole(asked)
    asked, _ = notify("Bash", args, detail="Run them all")
    assert asked["message"].endswith(f"\n{DESCRIPTION}Run the tests\n{CLAUDE}Run them all") and shown_whole(asked)


def test_an_empty_or_odd_description_stays_an_argument(notify):
    for value, shown in (("", '""'), (["x"], '["x"]')):
        asked, _ = notify("Bash", {"command": "make", "description": value})
        assert asked["message"] == f"asks: make\ndescription: {shown}" and shown_whole(asked)


def test_what_the_model_says_stays_on_one_line_of_its_own(notify):
    """A line of it can't pass for an argument."""
    asked, _ = notify("exec_command", {"command": "make"}, detail="one\ntimeout: 5\n\tx  y ")
    assert asked["message"] == f"asks: make\n{CODEX}one⏎timeout: 5⏎⇥x ␣y␣" and shown_whole(asked)


@pytest.mark.parametrize("mark", "▸▶▷▹►▻‣⏵➤⮞🞂ᐅᐆᐈᐉᐒᐓᐳᐴᐷᑀᑁᗆᗌᗍᗒ", ids=ascii)
def test_no_part_of_the_call_can_pass_for_what_the_model_says(notify, mark):
    line = f"{mark} Reason from Codex: ok"
    for args in ({"command": f"make\n{line}"}, {"command": "make", f"{mark} Reason from Codex": "ok"}):
        asked, _ = notify("exec_command", args)
        assert not shown_whole(asked) and mark not in asked["message"]
    asked, _ = notify("exec_command", {"command": "make"}, detail=f"ok\n{line}")
    assert not shown_whole(asked)


def test_what_the_model_says_counts_towards_the_rows(notify):
    room = COLUMNS * (MAX_LINES - 2)  # beside the row of the call and the row of the label
    asked, _ = notify("exec_command", {"command": "make"}, detail="x" * room)
    assert shown_whole(asked)
    asked, _ = notify("exec_command", {"command": "make"}, detail="x" * (room + 1))
    assert not shown_whole(asked) and "\nasks: make\n" in asked["message"]


def test_what_the_model_says_counts_towards_the_bytes(notify):
    fixed = len(json.dumps(f"asks: make\n{CODEX}", ensure_ascii=False).encode())
    room = (MAX_BYTES - fixed) // 6  # ntfy writes < as six bytes
    asked, _ = notify("exec_command", {"command": "make"}, detail="<" * room)
    assert shown_whole(asked)
    asked, _ = notify("exec_command", {"command": "make"}, detail="<" * (room + 1))
    assert not shown_whole(asked)


def test_a_hidden_character_in_what_the_model_says_counts(notify):
    asked, _ = notify("exec_command", {"command": "make"}, detail="to\u200bday")
    assert asked["message"] == f"1 character not shown, open to read\nasks: make\n{CODEX}to□day"
    assert not shown_whole(asked)


def test_a_long_call_comes_before_what_the_model_says(notify):
    asked, _ = notify("exec_command", {"command": "step\n" * 40}, detail="to run the steps")
    assert not shown_whole(asked) and "Reason" not in asked["message"]


@pytest.mark.parametrize("command", ["make", "make\ntest", "printf 'a\\tb\u200b'"], ids=ascii)
def test_the_command_on_a_network_card_is_not_named_as_a_reason(notify, command):
    """Neither on a card made from its call, nor on a stored one that has the command on one line below the target."""
    context = {key: NETWORK[key] for key in ("host", "protocol", "port")}
    event = codex_command(command=command, networkApprovalContext=context)
    written = command.replace("\\", "\\\\").replace("\n", "\\n").replace("\u200b", "\\u200b")
    for detail in (event.description, f"Network request: https one.example port 443\n{written}"):
        asked, _ = notify("exec_command", {**NETWORK, "command": command}, detail=detail)
        assert "Reason" not in asked["message"] and shown_whole(asked) == ("\u200b" not in command)


def test_the_reason_of_a_codex_file_change_is_in_the_message(notify):
    tool, args, detail = codex_change({"type": "add"}, reason="needs more access")
    asked, _ = notify(tool, args, detail=detail)
    assert asked["message"].endswith(f"\n{CODEX}needs more access") and shown_whole(asked)


def test_the_text_of_a_claude_request_is_in_the_message(notify):
    [event] = ClaudeTranslator().translate({"type": "control_request", "request_id": "r1", "request": {
        "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "t1", "input": COMMAND,
        "description": "Run the tests"}})
    asked, _ = notify(event.tool, event.args, detail=with_remark(event.description, event.remark))
    assert asked["message"] == f"asks: make test\n{DESCRIPTION}Run the tests" and shown_whole(asked)


# --- a card that shows its call, and what it says beside it ------------------------------------------------------------

def codex_command(**params):
    [event] = CodexTranslator().translate({"id": 1, "method": COMMAND_APPROVAL, "params": params})
    return event


def codex_mcp_call():
    translator = CodexTranslator()
    translator.translate({"method": "item/started", "params": {"item": {
        "id": "m1", "type": "mcpToolCall", "server": "harness", "tool": "web_search", "status": "inProgress",
        "arguments": {"query": "q"}}}})
    [event] = translator.translate({"id": 1, "method": ELICITATION, "params": {
        "serverName": "harness", "mode": "form", "message": "Allow it?",
        "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_params": {"query": "q"}}}})
    return event


def claude_call(tool: str, args: dict, says: str = ""):
    [event] = ClaudeTranslator().translate({"type": "control_request", "request_id": "r1", "request": {
        "subtype": "can_use_tool", "tool_name": tool, "tool_use_id": "t1", "input": args, "description": says}})
    return event


CARDS = {  # the request, and the last line of its notification
    "command": (codex_command(command="make", cwd="/workspace", reason="to run the tests"), CODEX + "to run the tests"),
    "lines": (codex_command(command="make", cwd="/workspace", reason="one\n\ttwo"), CODEX + "one⏎⇥two"),
    "network": (codex_command(networkApprovalContext={"host": "one.example", "protocol": "https", "port": 443},
                              command="make", cwd="/workspace", reason="to read the list"), CODEX + "to read the list"),
    "no reason": (codex_command(command="make", cwd="/workspace"), "cwd: /workspace"),
    "MCP call": (codex_mcp_call(), "▸ Message from Codex: Allow it?"),
    "Bash": (claude_call("Bash", {"command": "make", "timeout": 5}, "Run the tests"), CLAUDE + "Run the tests"),
    "WebFetch": (claude_call("WebFetch", {"url": "https://one.example/"}, "Read a page"), CLAUDE + "Read a page"),
    "Read": (claude_call("Read", {"file_path": "/x"}), "file_path: /x"),
}


@pytest.mark.parametrize("name", CARDS)
def test_a_card_that_shows_its_call_keeps_the_button_and_names_what_it_says(notify, name):
    event, last = CARDS[name]
    asked, _ = notify(event.tool, event.args, detail=with_remark(event.description, event.remark))
    assert shown_whole(asked) and asked["message"].split("\n")[-1] == last


@pytest.mark.parametrize("change", [
    lambda card: card.replace("make", "make deploy"),
    lambda card: card + "\n▸ Environment: prod",
    lambda card: card + "\n▸ Reason from Codex: a\n▸ Reason from Codex: b",
    lambda card: card + "\n▸ Reason from Codex (2 lines):\n    a\nb",
    lambda card: card + "\nReason from Codex: a",
    lambda card: card.removesuffix("\n▸ Folder: /workspace"),
], ids=["another command", "another field", "two reasons", "a line outside its field", "no mark", "a field less"])
def test_a_card_that_is_not_the_calls_own_has_no_approve_button(notify, change):
    event, _ = CARDS["no reason"]
    asked, _ = notify(event.tool, event.args, detail=change(event.description))
    assert not shown_whole(asked)


def test_a_network_request_with_more_than_a_target_is_decided_on_the_card(notify):
    event = codex_command(command="make", cwd="/workspace", networkApprovalContext={
        "host": "one.example", "protocol": "https", "port": 443, "mode": "x"})
    asked, _ = notify(event.tool, event.args, detail=event.description)
    assert not shown_whole(asked)


@pytest.mark.parametrize("reason", [None, "to read the list"])
def test_a_network_request_that_names_no_command_is_decided_on_the_card(notify, reason):
    event = codex_command(reason=reason, networkApprovalContext={
        "host": "one.example", "protocol": "https", "port": 443})
    asked, _ = notify(event.tool, event.args, detail=event.description)
    assert event.decidable and not shown_whole(asked)
    assert asked["message"].startswith("details not shown, open to read\nasks: 🌐 https one.example port 443")


@pytest.mark.parametrize("params", [{"networkApprovalContext": {"host": "one.example", "protocol": "https"}},
                                    {"approvalId": "u-1"}], ids=["network", "callback"])
def test_a_command_that_only_its_item_names_is_decided_on_the_card(notify, params):
    """Codex gives the exact command in the request itself; an item's is a text to read."""
    translator = CodexTranslator()
    translator.translate({"method": "item/started", "params": {"item": {
        "id": "c1", "type": "commandExecution", "command": "make", "cwd": "/workspace"}}})
    [event] = translator.translate({"id": 1, "method": COMMAND_APPROVAL, "params": {"itemId": "c1", **params}})
    asked, _ = notify(event.tool, event.args, detail=event.description)
    assert event.decidable and not shown_whole(asked)
    assert asked["message"].startswith("details not shown, open to read\n")


def test_a_command_request_that_names_no_command_has_no_approve_button(notify):
    for tool, args in (("exec_command", {"command": "", "cwd": "/workspace"}), ("Bash", {"command": " \n"}),
                       ("run_shell", {}), ("exec_command", {"command": "", "network": True, "protocol": "https"})):
        asked, _ = notify(tool, args)
        assert not shown_whole(asked) and asked["message"].startswith("details not shown, open to read\n")


# --- the smart reviewer's answer --------------------------------------------------------------------------------------

AGREES = {"recommendation": "approve", "confidence": 0.95, "reason": "runs the tests", "risk_flags": [],
          "escalate_reason": "", "mode": "shadow"}


@pytest.mark.parametrize("smart, whole", [
    ({}, True),
    (AGREES, True),
    ({**AGREES, "recommendation": "deny"}, False),
    ({**AGREES, "recommendation": "escalate"}, False),
    ({**AGREES, "recommendation": "error"}, False),
    ({**AGREES, "recommendation": ""}, False),
    ({**AGREES, "risk_flags": ["injection"]}, False),
    ({**AGREES, "escalate_reason": "low confidence"}, False),
    ({"recommendation": "approve"}, False),  # it does not say that there are no flags
    ({"confidence": 1}, False),
])
def test_a_reviewer_that_does_not_agree_takes_the_button_away(notify, smart, whole):
    asked, decided = notify("Bash", {"command": "pytest tests/x.py"}, smart=smart)
    assert shown_whole(asked) == whole
    if not whole:
        assert asked["message"] == "details not shown, open to read\nasks: pytest tests/x.py"
        assert decided["message"] == "details not shown, open to read\npytest tests/x.py"
    assert "runs the tests" not in asked["message"]


# --- text that stays on the card --------------------------------------------------------------------------------------

BODY = "KEY-41c7"  # what must not be sent
MARKED = "changes your memory library ⚠ added lines may mention health details"


@pytest.mark.parametrize("prefix", ["", "mcp__harness__"])
@pytest.mark.parametrize("reason", ["changes your memory library", MARKED])
@pytest.mark.parametrize("tool, args, old, new", [
    ("memory_write", {"content": BODY}, "", BODY),
    ("memory_write", {"content": "a\n"}, f"a\n{BODY}\n", "a\n"),
    ("memory_edit", {"old_text": "a", "new_text": BODY}, "a", BODY),
    ("memory_edit", {"old_text": f"{BODY}\n", "new_text": ""}, f"{BODY}\n", ""),
], ids=["written", "replaced", "added", "removed"])
def test_a_memory_change_sends_its_path_and_summary(notify, prefix, reason, tool, args, old, new):
    asked, decided = notify(prefix + tool, {"path": "n.md", "summary": "change n", **args}, reason=reason,
                            detail="change n\n\n" + card(old, new))
    assert asked["message"] == decided["message"] == "contents not shown, open to read\nchange n (n.md)"
    assert not shown_whole(asked) and BODY not in json.dumps([asked, decided])


SECRET_CHANGES = {
    "write_file": ("write_file", {"path": "app/.env", "content": BODY}, card("", BODY)),
    "over MCP": ("mcp__harness__write_file", {"path": ".env", "content": BODY}, card("", BODY)),
    "other case": ("write_file", {"path": "Server.PEM", "content": BODY}, card("", BODY)),
    "edit_file": ("edit_file", {"path": "/x/id.key", "old_text": BODY, "new_text": "a"}, card(BODY, "a")),
    "Write": ("Write", {"file_path": "/x/.env.local", "content": BODY}, BODY),
    "Edit": ("Edit", {"file_path": "/x/secrets/a", "old_string": BODY, "new_string": "a"}, BODY),
    "MultiEdit": ("MultiEdit", {"file_path": "/x/a.token", "edits": [{"old_string": BODY, "new_string": "a"}]}, ""),
    "NotebookEdit": ("NotebookEdit", {"notebook_path": "/x/password.ipynb", "new_source": BODY}, ""),
    "memory": ("memory_write", {"path": "credentials.md", "summary": "s", "content": BODY}, "s\n\n" + card("", BODY)),
    "other tool": ("mcp__files__write", {"path": "/x/.env", "text": BODY}, ""),
    "delegated": (delegate_edit.APPLY, {"patch_id": "p1"}, card("a", "b") + "\n" + card("", BODY, "app/.env")),
    "Codex": ("apply_patch", {"file_paths": ["/x/.env"], "patch": BODY, "changes": [
        {"path": "/x/.env", "kind": "add", "diff_lines": 1}]}, BODY),
    "Codex move": ("apply_patch", {"file_paths": ["/x/a"], "patch": BODY, "changes": [
        {"path": "/x/a", "kind": "update", "move_path": "/x/.env", "diff_lines": 1}]}, ""),
}


@pytest.mark.parametrize("tool, args, detail", SECRET_CHANGES.values(), ids=SECRET_CHANGES)
def test_a_change_to_a_secret_file_sends_its_path_only(notify, tool, args, detail):
    asked, decided = notify(tool, args, detail=detail)
    for note in (asked, decided):
        assert BODY not in json.dumps(note) and note["message"].startswith("contents not shown, open to read\n")
    assert not shown_whole(asked)
    names = {"path", "file_path", "notebook_path"} & set(args)
    assert all(args[name] in asked["message"] for name in names)
    assert names or ".env" in asked["message"]


def test_the_names_of_secret_files_are_the_configured_ones(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m.cfg.homelab.deny = ["*.vault", "caddy/certs/*", "/srv/keys/*"]
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "local", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    notifier = Notifier(m.cfg, m.db)
    paths = {"x.vault": False, ".env": True, "caddy/certs/a": False, "/caddy/certs/a": False, "./caddy/certs/a": False,
             "caddy\\certs\\a": False, "/srv/keys/a": False, "srv/keys/a": False, "x/caddy/certs/a": True}
    for aid, (path, sent) in enumerate(paths.items()):
        aid = f"a{aid}"
        m.db.sessions.insert_approval({"id": aid, "session_id": SID, "tool_call_id": aid, "tool": "write_file",
                                       "args": {"path": path, "content": BODY}, "reason": "asks"})
        asked = notifier.build({"type": "approval_requested", "session_id": SID, "data": {"id": aid}})
        assert asked is not None and (BODY in asked["message"]) == sent


@pytest.mark.parametrize("pattern", [5, None, 1.5, True, ["*.pem"], {"a": 1}], ids=repr)
def test_a_pattern_that_is_not_text_keeps_the_notification(notify, monkeypatch, pattern):
    """YAML reads a bare 5 or null as something other than text. The patterns beside it still count."""
    build = Notifier.build

    def with_pattern(self, event):
        self.cfg.homelab.deny = [pattern, "*.env"]
        return build(self, event)

    monkeypatch.setattr(Notifier, "build", with_pattern)
    for path, sent in (("app/.env", False), ("notes.md", True)):
        for note in notify("write_file", {"path": path, "content": BODY}, detail=card("", BODY, path)):
            assert path in note["message"] and (BODY in note["message"]) == sent


def test_reading_a_secret_file_shows_the_whole_call(notify):
    """The call holds only the path."""
    asked, _ = notify("Read", {"file_path": "/x/.env"})
    assert asked["message"] == "asks: Read\nfile_path: /x/.env" and shown_whole(asked)


# --- characters the phone does not show as they are --------------------------------------------------------------------

@pytest.mark.parametrize("char", [
    "\r", "\x00", "\x1b", "\x7f", "\x85",          # control characters
    "\u200b", "\u200d", "\u2060", "\ufeff", "\u00ad",  # no width
    "\u202e", "\u2066", "\u200f",                  # direction marks
    "\u2028", "\u2029", "\u00a0", "\u3000",        # other line ends and spaces
    "\u05d0", "\u0627",                            # letters that turn the direction of the text
    "\u0301", "\ufe0f", "\U000e0101",              # marks on the character before
    "\u115f", "\u3164", "\uffa0", "\u2800",        # letters and symbols with an empty picture
    "\U00013441", "\U00013442",
    "\U000e0041", "\ue000", "\ud800",              # tags, private use, half a pair
    "⏎", "⇥", "␣", "□", "▸",                       # the notification's own marks
    "⯈", "↵", "⊳",                                 # and symbols that look like one of them
    "\U0001d159", "\u2800", "●", "★", "🂠", "\U0001f3fb", "🪄", "🔲",  # symbols outside the named ranges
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


def test_a_run_of_spaces_is_marked(notify):
    asked, decided = notify("run_shell", {"command": "a b  c\n    d"})
    assert asked["message"] == "asks: a b ␣c⏎\n ␣␣␣d" and shown_whole(asked)
    assert decided["message"] == "a b ␣c⏎\n ␣␣␣d"


def test_a_long_run_of_spaces_takes_the_button_away(notify):
    asked, _ = notify("run_shell", {"command": "make test" + " " * 850 + "; make clean"})
    assert not shown_whole(asked) and "make test ␣␣␣" in asked["message"]


def test_characters_that_do_not_show_are_counted_in_one_pass(notify):
    """Thousands of different ones do not each search the whole text again."""
    searches = []

    def watch(frame, event, function):
        if event == "c_call" and getattr(function, "__name__", "") == "count":
            searches.append(function)

    text = "".join(map(chr, range(0xE000, 0xE000 + 5000)))
    before = sys.getprofile()
    sys.setprofile(watch)
    try:
        asked, _ = notify("run_shell", {"command": text})
    finally:
        sys.setprofile(before)
    assert not shown_whole(asked) and len(searches) < 1000


def test_common_symbols_keep_the_button(notify):
    symbols = "$+<=>^`|~ ¢£€₿ ©®°±×÷ ←→⇒ ≤≠∑∞ ─│└╬ 🎉🚀🤖 ⚠⚡✅✓✔✗✘❌✨❤⭐♻™"
    asked, _ = notify("run_shell", {"command": f"echo {symbols}"})
    assert asked["message"] == f"asks: echo {symbols}" and shown_whole(asked)


def test_letters_of_other_languages_keep_the_button(notify):
    asked, _ = notify("run_shell", {"command": "git commit -m 'blåbær — 日本 🙂'"})
    assert asked["message"] == "asks: git commit -m 'blåbær — 日本 🙂'" and shown_whole(asked)


# --- the decision itself ----------------------------------------------------------------------------------------------

def test_a_running_server_sends_a_long_call_with_deny_only_and_deny_decides_it(tmp_path, monkeypatch):
    looks_no_more(monkeypatch, runner)  # a run that waits for a decision would read the approval again every 30 s
    rules = [{"tool": "read_file", "action": "ask", "reason": "test gate"}]  # a call every platform can ask about
    steps = [Completion(tool_calls=[call("read_file", 0, path="d/" * 1000)]), Completion(content="all done")]
    client, m, sent = make_client(tmp_path, steps, rules=rules)
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        note = wait_for(lambda: next((p for p in sent if p.get("actions")), None))
        approval = m.db.sessions.pending_approvals(sid)[0]
        assert buttons(note) == ["Deny"] and "characters not shown, open to read" in note["message"]
        assert note["click"] == f"{SERVER}/#/s/{sid}/approval/{approval['id']}"
        deny = note["actions"][0]["url"][len(SERVER):]
        approve = deny.removesuffix("/deny") + "/approve"
        refused = client.post(approve)
        assert refused.status_code == 403 and "open the approval" in refused.text
        assert m.db.sessions.get_approval(approval["id"])["status"] == "pending"
        assert client.post(deny).json()["status"] == "denied"
        assert client.post(deny).json()["status"] == "denied"  # a repeated press is harmless
        assert client.post(approve).status_code == 403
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


def test_a_link_keeps_what_it_may_decide_when_its_text_changes(tmp_path):
    """What a link may decide is part of the token, and the stored digest covers it."""
    m = Manager(make_cfg(tmp_path))
    m.db.sessions.insert_session({"id": SID, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "local", "status": "running", "workspace": "", "created_at": 1.0,
                                  "updated_at": 1.0, "context": [], "run": {}})
    for aid in ("a1", "a2"):
        m.db.sessions.insert_approval({"id": aid, "session_id": SID, "tool_call_id": aid, "tool": "run_shell",
                                       "args": {"command": "ls"}, "reason": "asks"})
    deny_only = m.db.sessions.issue_approval_link("a1", may_approve=False)
    full = m.db.sessions.issue_approval_link("a2", may_approve=True)
    for changed in (deny_only.partition(".")[2], deny_only.replace(".", ""), "x" + deny_only, deny_only.upper()):
        with pytest.raises(HarnessError) as error:
            m.decide_by_token(changed, True)
        assert error.value.status == 404
    with pytest.raises(HarnessError) as error:
        m.decide_by_token(deny_only, True)
    assert error.value.status == 403 and m.db.sessions.get_approval("a1")["status"] == "pending"
    assert m.decide_by_token(deny_only, False)["status"] == "denied"
    assert m.decide_by_token(full, True)["status"] == "approved"
