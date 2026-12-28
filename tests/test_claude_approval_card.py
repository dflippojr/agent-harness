"""A Claude Code approval card shows the call itself, and the model's own words last.

These tests read the card as the owner does, for each tool that can ask, and check that an approval answers only a request
whose card reads the same, whatever the model says about it this time."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from harness.backends.claude import ClaudeSession, ClaudeTranslator
from harness.backends.events import PermissionRequest
from harness.manager import Manager
from harness.policy_paths import unshown_change
from harness_modules.notifications.service import Notifier
from test_codex_approval_card import FAKES, FIELD, _fields, _restart
from test_codex_approval_ids import FakeCli, _ask, _drop, _session
from test_daemon import make_cfg
from waits import scaled

BASH = {"command": "make test", "timeout": 60000}
SAYS = "About this request, written by the model"
WROTE = "Description, written by the model"
SPACE = "\u27e8U+0020\u27e9"  # a space at either end of a path


def _claude(tool: str, args: object, request_id: str = "r-1", call_id: str = "toolu-1", **request) -> PermissionRequest:
    [event] = ClaudeTranslator().translate({"type": "control_request", "request_id": request_id, "request": {
        "subtype": "can_use_tool", "tool_name": tool, "tool_use_id": call_id, "input": args, **request}})
    assert isinstance(event, PermissionRequest)
    return event


@pytest.fixture
def asking(tmp_path, monkeypatch):
    """A server that asks a person about every call."""
    m = Manager(make_cfg(tmp_path, rules=[{"tool": "*", "action": "ask", "reason": "needs a person"}]))
    monkeypatch.setattr(m.runner, "mcp_tool_schemas", lambda _sid: [{"function": {"name": "web_search"}}])
    yield m
    m.db.close()


def _card(m: Manager, event: PermissionRequest) -> dict:
    sid, cli = _session(m, "claude"), FakeCli()

    async def body():
        task = await _ask(m, sid, cli, event)
        assert cli.answers == []
        [card] = m.db.sessions.pending_approvals(sid)
        await _drop(task)
        return card
    return asyncio.run(body())


# --- the card ---------------------------------------------------------------------------------------------------

def test_a_card_shows_the_command_and_then_the_description(asking):
    card = _card(asking, _claude("Bash", {"command": "make deploy"}, description="Run the tests"))
    assert _fields(card["detail"]) == ["Tool: Bash", "Command: make deploy", f"{SAYS}: Run the tests"]


CARDS = {
    "Bash": ({"command": "ls\nrm -rf /srv", "description": "List files", "timeout": 5, "run_in_background": True,
              "dangerouslyDisableSandbox": True},
             ["Command (2 lines):", "Timeout in milliseconds: 5", "Runs in the background: true",
              "Turns off Claude Code's own sandbox: true", f"{WROTE}: List files"]),
    "Read": ({"file_path": "/etc/shadow", "offset": 3, "limit": 9, "pages": "1-5"},
             ["File: /etc/shadow", "From line: 3", "Number of lines: 9", "Pages: 1-5"]),
    "Glob": ({"pattern": "**/*.key", "path": "/home/agent"}, ["Pattern: **/*.key", "Folder: /home/agent"]),
    "Grep": ({"pattern": "token", "path": "/home", "glob": "*.json", "-i": True},
             ["Pattern: token", "Searched in: /home", "Only files matching: *.json", "Other arguments (3 lines):"]),
    "LS": ({"path": "/home"}, ["Folder: /home"]),
    "Edit": ({"old_string": "a", "new_string": "b\nc", "replace_all": True, "file_path": "/etc/hosts"},
             ["File: /etc/hosts", "Replaces every match: true", "Old text: a", "New text (2 lines):"]),
    "Write": ({"content": "x\n", "file_path": "/etc/cron.d/x"}, ["File: /etc/cron.d/x", "Content: x\u23ce"]),
    "MultiEdit": ({"file_path": "/etc/a", "edits": [{"old_string": "a", "new_string": "b"}]},
                  ["File: /etc/a", "Other arguments (8 lines):"]),
    "NotebookEdit": ({"notebook_path": "/etc/n.ipynb", "new_source": "", "cell_id": "c1", "cell_type": "code",
                      "edit_mode": "delete"},
                     ["Notebook: /etc/n.ipynb", "Edit mode: delete", "Cell: c1", "Cell type: code",
                      "New source is empty"]),
    "WebFetch": ({"prompt": "Sum up", "url": "https://x.example/?q=secret"},
                 ["Address: https://x.example/?q=secret", "Question about the page: Sum up"]),
    "WebSearch": ({"query": "q", "allowed_domains": ["x.example"]}, ["Query: q", "Other arguments (5 lines):"]),
    # Nobody has looked at these: the name, and the arguments as they are.
    "Task": ({"description": "Look", "prompt": "Do it"}, ["Arguments (4 lines):"]),
    "mcp__harness__web_search": ({"query": "q"}, ["Arguments (3 lines):"]),
    "SomethingNew": ({}, ["No arguments"]),
}


@pytest.mark.parametrize("tool", CARDS)
def test_a_card_names_its_tool_and_every_argument(asking, tool):
    args, fields = CARDS[tool]
    card = _card(asking, _claude(tool, args, description="Nothing to see"))
    assert _fields(card["detail"]) == [f"Tool: {tool}", *fields, f"{SAYS}: Nothing to see"]
    assert card["args"] == args


@pytest.mark.parametrize("tool", CARDS)
def test_an_argument_nobody_has_looked_at_is_shown(tool):
    args = CARDS[tool][0]
    before, after = (_claude(tool, a).description for a in (args, {**args, "run_as": {"user": ["root"]}}))
    assert "run_as" not in before
    assert '"run_as": {' in after and '"root"' in after


@pytest.mark.parametrize(("tool", "key", "value", "shown"), [
    ("Bash", "command", ["rm", "-rf"], '"rm"'), ("Bash", "command", None, '"command": null'),
    ("Bash", "timeout", "5", '"timeout": "5"'), ("Bash", "description", {"a": 1}, '"a": 1'),
    ("Edit", "replace_all", "false", '"replace_all": "false"'), ("Write", "content", {"a": 1}, '"a": 1')])
def test_an_argument_of_another_type_is_shown_as_json(tool, key, value, shown):
    assert shown in _claude(tool, {key: value}).description


def test_long_and_nested_arguments_are_shown_whole():
    args = {"steps": [{"run": f"step {n}", "with": {"deep": [n, None, True, "\u00e9"]}} for n in range(400)],
            "script": "a\nb" + "x" * 50_000 + "END"}
    text = _claude("SomethingNew", args).description
    label, _, shown = text.split(FIELD)[2].partition("\n")
    assert re.fullmatch(r"Arguments \(\d+ lines\):", label)
    assert json.loads(shown) == args


def test_the_models_words_are_shown_once_and_last(asking):
    """Claude Code repeats a Bash call's own description in the request."""
    args = {"description": "Run the tests", **BASH}
    same = _card(asking, _claude("Bash", args, description="Run the tests"))
    assert _fields(same["detail"])[-2:] == ["Timeout in milliseconds: 60000", f"{WROTE}: Run the tests"]
    other = _claude("Bash", args, description="Deploy")
    assert (other.description, other.remark) == (same["detail"], "Deploy")


def test_a_card_with_letters_read_from_right_to_left_says_so_first(asking):
    """What the model says about the request does not change the card that is compared."""
    card = _card(asking, _claude("Bash", {"command": "cp \u05d0 \u05d1"}, description="Copy \u05d0"))
    assert _fields(card["detail"]) == [
        "Holds letters that are read from right to left: the parts of a line can appear in another order",
        "Tool: Bash", "Command: cp \u05d0 \u05d1", f"{SAYS}: Copy \u05d0"]
    assert _fields(_claude("Bash", BASH, description="\u05d0").description)[0] == "Tool: Bash"


@pytest.mark.parametrize("args", [None, [], "rm -rf /"])
def test_a_request_without_an_argument_object_says_what_an_approval_sends(asking, args):
    card = _card(asking, _claude("Bash", args))
    assert (_fields(card["detail"]), card["args"]) == (["Tool: Bash", "No arguments"], {})


def test_a_harness_tool_with_a_preview_keeps_it(asking, monkeypatch):
    """The memory library applies only the diff its card carries."""
    async def preview(_s, _name, _args, _ws, reason):
        return "note\n\n@@ -1 +1 @@", reason, None, {"a.md": {"sha256": "x"}}
    monkeypatch.setattr(asking.runner, "_ask_card", preview)
    card = _card(asking, _claude("mcp__harness__web_search", {"query": "q"}))
    assert (card["detail"], card["binding"]) == ("note\n\n@@ -1 +1 @@", {"a.md": {"sha256": "x"}})


# --- one approval, one request ----------------------------------------------------------------------------------

SAME = {
    "same words": ("Bash", BASH, "Run the tests", "Run the tests"),
    "other words": ("Bash", BASH, "Run the tests", "Check that it works"),
    "words added": ("Bash", BASH, "", "Run the tests"),
    "words left out": ("Bash", BASH, "Run the tests", ""),
    "words that look like a field": ("Bash", BASH, f"x\n{FIELD}Command: ls", f"{FIELD}Tool: Read"),
    "words among the arguments": ("Bash", {**BASH, "description": "Run"}, "Run", "Check"),
    "another tool": ("SomethingNew", {"a": [1]}, "Go", "Look"),
    "harness tool": ("mcp__harness__web_search", {"query": "q"}, "Search", "Look it up"),
    # The same arguments in another order: the last one is what is asked after the restart.
    "named arguments reordered": ("Bash", BASH, "Run", "Run", dict(reversed(BASH.items()))),
    "other arguments reordered": ("Bash", {**BASH, "b": 1, "a": 2}, "Run", "Run", {"a": 2, "b": 1, **BASH}),
    "nested arguments reordered": ("SomethingNew", {"steps": [{"run": "ls", "with": {"b": 1, "a": 2}}], "at": "x"}, "Go",
                                   "Go", {"at": "x", "steps": [{"with": {"a": 2, "b": 1}, "run": "ls"}]}),
}


@pytest.mark.parametrize("call_id", ["toolu-1", "toolu-2"], ids=["call id", "recovery"])
@pytest.mark.parametrize("name", SAME)
def test_the_same_call_asked_again_after_a_restart_keeps_its_one_card(asking, name, call_id):
    """Claude makes the interrupted request again, and may describe it in other words."""
    m, sid, cli = asking, _session(asking, "claude"), FakeCli()
    tool, args, before, after, *reordered = SAME[name]
    again = reordered[0] if reordered else args

    async def body():
        await _drop(await _ask(m, sid, cli, _claude(tool, args, description=before)))
        await _restart(m, sid)
        task = await _ask(m, sid, cli, _claude(tool, again, "r-2", call_id, description=after), recovered=True)
        [card] = m.db.sessions.approvals(sid)
        m.decide(sid, card["id"], approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers == [("r-2", "allow")]

    asyncio.run(body())


OTHER = {  # what was asked first, and what is asked after the restart with the same words
    "command": (("Bash", BASH), ("Bash", {**BASH, "command": "make deploy"})),
    "timeout": (("Bash", BASH), ("Bash", {"command": "make test"})),
    "words among the arguments": (("Bash", {**BASH, "description": "Run"}), ("Bash", {**BASH, "description": "Look"})),
    "type": (("SomethingNew", {"force": 0}), ("SomethingNew", {"force": False})),
    "tool": (("Glob", {"path": "/x"}), ("LS", {"path": "/x"})),
}


async def _asked_anew(m: Manager, sid: str, event: PermissionRequest, state: str, replaced: bool = False) -> None:
    cli = FakeCli()
    await _restart(m, sid, "approved" if state == "approved" else "")
    task = await _ask(m, sid, cli, event, recovered=True)
    assert cli.answers == [], "answered on another call's card"
    first = "cancelled" if replaced and state == "pending" else state
    assert [c["status"] for c in m.db.sessions.approvals(sid)] == [first, "pending"]
    await _drop(task)


@pytest.mark.parametrize("call_id", ["toolu-1", "toolu-2"], ids=["call id", "recovery"])
@pytest.mark.parametrize("state", ["pending", "approved"])
@pytest.mark.parametrize("name", OTHER)
def test_an_approval_never_answers_another_call_described_in_the_same_words(asking, name, state, call_id):
    m, sid = asking, _session(asking, "claude")
    first, second = OTHER[name]

    async def body():
        await _drop(await _ask(m, sid, FakeCli(), _claude(*first, description="Run the tests")))
        await _asked_anew(m, sid, _claude(*second, "r-2", call_id, description="Run the tests"), state)

    asyncio.run(body())


@pytest.mark.parametrize("call_id", ["toolu-1", "toolu-2"], ids=["call id", "recovery"])
@pytest.mark.parametrize("state", ["pending", "approved"])
@pytest.mark.parametrize("detail", ["Run the tests", "", f"{FIELD}Tool: Bash\n{FIELD}{SAYS}: Run the tests"],
                         ids=["description", "none", "description that looks like a card"])
def test_a_card_in_another_form_answers_no_request(asking, detail, state, call_id):
    """A stored approval answers a request only when its card is the one this request gets."""
    m, sid = asking, _session(asking, "claude")
    m.db.sessions.insert_approval({"id": "a-old", "session_id": sid, "tool_call_id": "toolu-1", "tool": "Bash",
                                   "args": BASH, "reason": "", "detail": detail})
    asyncio.run(_asked_anew(m, sid, _claude("Bash", BASH, "r-2", call_id, description="Run the tests"), state,
                            replaced=True))


# --- the text of a request is not the card's --------------------------------------------------------------------

PLACES = {
    "tool": lambda text: _claude("New" + text, {}),
    "command": lambda text: _claude("Bash", {"command": "ls" + text}),
    "described": lambda text: _claude("Bash", {**BASH, "description": "Run it" + text}),
    "path": lambda text: _claude("Write", {"file_path": "/etc/a" + text, "content": "x"}),
    "content": lambda text: _claude("Write", {"file_path": "/etc/a", "content": "x" + text}),
    "old text": lambda text: _claude("Edit", {"file_path": "/etc/a", "old_string": "x" + text, "new_string": "y"}),
    "address": lambda text: _claude("WebFetch", {"url": "https://x.example/" + text}),
    "nested": lambda text: _claude("SomethingNew", {"a": [{"b": "x" + text}]}),
    "argument name": lambda text: _claude("Bash", {**BASH, "x" + text: 1}),
    "harness tool": lambda text: _claude("mcp__harness__web_search", {"query": "q" + text}),
    "request": lambda text: _claude("Bash", BASH, description="Run it" + text),
}


def _names(detail: str) -> list[str]:
    return [re.sub(r" \(\d+ lines\)", "", name).split(":")[0] for name in _fields(detail)]


@pytest.mark.parametrize("fake", [*FAKES, "\ud800"], ids=range(len(FAKES) + 1))
@pytest.mark.parametrize("place", PLACES)
def test_text_in_a_request_never_looks_like_a_field(asking, place, fake):
    event = PLACES[place](fake)
    if place == "path" and unshown_change(event.tool, event.args):
        cli = FakeCli()
        asyncio.run(asyncio.wait_for(asking.runner._permission_request(_session(asking, "claude"), cli, event, False),
                                     scaled(5)))
        assert cli.answers == [("r-1", "deny")] and asking.db.sessions.pending_approvals() == []
        text = _shown(event)
    elif fake == "\ud800":  # half a character: JSON can hold it, the database cannot
        text = event.description
    else:
        text = _card(asking, event)["detail"]
        assert _names(text) == _names(_shown(PLACES[place]("")))
    assert text.count(FIELD.strip()) == len(_fields(text)), "a value holds the mark of a field"
    # Every other line is the inside of a value and says so by its indent: the page hides lines that start with "--- ",
    # and shows the text as a diff when one starts with "@@ ".
    assert all(line.startswith((FIELD, "    ")) for line in text.split("\n"))
    assert len(text.splitlines()) == len(text.split("\n"))
    assert not re.search("[\x00-\x09\x0b-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0f\ud800\u0300-\u036f\u20d0-\u20f0\u0903]", text)


def _shown(event: PermissionRequest) -> str:
    return event.description + (f"\n{FIELD}{SAYS}: {event.remark}" if event.remark else "")


# --- the other places that show a request -----------------------------------------------------------------------

@pytest.mark.parametrize(("tool", "args"), [
    ("Write", {"content": "x" * 400, "file_path": "/etc/cron.d/x"}),
    ("Edit", {"new_string": "x" * 400, "old_string": "y", "file_path": "/etc/cron.d/x"}),
    ("MultiEdit", {"edits": ["x" * 400], "file_path": "/etc/cron.d/x"}),
    ("NotebookEdit", {"new_source": "x" * 400, "notebook_path": "/etc/cron.d/x"}),
    ("Read", {"pages": "1" * 400, "file_path": "/etc/cron.d/x"}),
    ("Grep", {"pattern": "x" * 400, "path": "/etc/cron.d/x"})])
def test_a_reason_names_the_path_of_a_file_tool(asking, tool, args):
    """A notification shows the reason and the start of the arguments, whose order the model chooses."""
    m, sid, cli = asking, _session(asking, "claude"), FakeCli()

    async def body():
        task = await _ask(m, sid, cli, _claude(tool, args, description="Nothing to see"))
        [event] = [e for e in m.db.sessions.events(sid) if e["type"] == "approval_requested"]
        assert event["data"]["reason"] == 'needs a person: the path is "/etc/cron.d/x"'
        note = Notifier(m.cfg, m.db).build({"session_id": sid, **event})
        assert note is not None and "/etc/cron.d/x" in note["message"] and "Nothing to see" not in note["message"]
        await _drop(task)

    asyncio.run(body())


@pytest.mark.parametrize(("tool", "args"), [
    ("Bash", BASH), ("WebFetch", {"url": "https://x.example/"}), ("SomethingNew", {"path": "/etc/x"}),
    ("mcp__harness__web_search", {"query": "q"})])
def test_a_reason_names_no_path_for_a_tool_that_has_none(asking, tool, args):
    """An argument with an empty name is not a path."""
    m, sid, cli = asking, _session(asking, "claude"), FakeCli()

    async def body():
        task = await _ask(m, sid, cli, _claude(tool, {"": "/workspace/ok", **args}))
        [event] = [e for e in m.db.sessions.events(sid) if e["type"] == "approval_requested"]
        note = Notifier(m.cfg, m.db).build({"session_id": sid, **event})
        assert note is not None and note["message"].removeprefix("details not shown, open to read\n").startswith(
            "needs a person: ")
        assert "the path is" not in note["message"]
        assert event["data"]["reason"] == "needs a person"
        await _drop(task)

    asyncio.run(body())


@pytest.mark.parametrize(("args", "said"), [
    ({"pattern": "../../etc/*", "path": "/workspace"}, 'the path is "/workspace", the pattern "../../etc/*"'),
    ({"pattern": "/etc/**"}, 'the pattern is "/etc/**"')])
def test_a_reason_names_the_pattern_that_leaves_the_folder(tmp_path, args, said):
    """With the default rules, which ask about a Glob for its pattern too."""
    m = Manager(make_cfg(tmp_path))
    try:
        assert _card(m, _claude("Glob", args))["reason"] == f"reads a file outside /workspace: {said}"
    finally:
        m.db.close()


def test_a_path_cannot_leave_its_quotes_or_fill_the_reason():
    assert _claude("Write", {"file_path": '/etc/x", ok\n\u202e'}).target == (
        'the path is "/etc/x\\", ok\u27e8U+000A\u27e9\u27e8U+202E\u27e9"')
    long = _claude("Write", {"file_path": "/etc/" + "x" * 5000 + "/end"}).target
    assert len(long) < 200 and long.startswith('the path is "/etc/x') and long.endswith('x/end"')
    assert [_claude("Write", args).target for args in ({}, {"file_path": ""}, {"file_path": 7})] == ["", "", ""]
    assert _claude("Bash", BASH).target == ""


@pytest.mark.parametrize(("path", "shown"), [
    ("b.py ", f"b.py{SPACE}"), (" b.py", f"{SPACE}b.py"), ("  a b.py  ", f"{SPACE * 2}a b.py{SPACE * 2}"),
    ("b.py \n", f"b.py{SPACE}\u23ce"), ("b.py\t ", f"b.py\u21e5   {SPACE}"), ("  ", SPACE * 2),
    ("a b.py", "a b.py"), ("b.py\u27e8U+0020\u27e9", "b.py\u27e8U+27E8\u27e9U+0020\u27e8U+27E9\u27e9")])
@pytest.mark.parametrize(("tool", "key", "label"), [
    ("Read", "file_path", "File"), ("Glob", "path", "Folder"), ("Grep", "path", "Searched in"), ("LS", "path", "Folder"),
    ("Edit", "file_path", "File"), ("Write", "file_path", "File"), ("MultiEdit", "file_path", "File"),
    ("NotebookEdit", "notebook_path", "Notebook")])
def test_a_card_shows_the_spaces_around_a_path(tool, key, label, path, shown):
    assert f"{label}: {shown}" in _fields(_claude(tool, {key: path}).description)


def test_a_card_shows_the_spaces_beside_a_line_break_in_a_path():
    assert _claude("LS", {"path": "a \n b\n"}).description.endswith(
        f"Folder (2 lines):\n    a{SPACE}\n    {SPACE}b\u23ce")


def test_spaces_around_other_text_are_shown_as_they_are():
    assert _fields(_claude("Bash", {"command": " ls "}).description) == ["Tool: Bash", "Command:  ls "]


@pytest.mark.parametrize(("approve", "answer"), [
    (True, {"behavior": "allow", "updatedInput": BASH}),
    (False, {"behavior": "deny", "message": "The user denied this Bash call. User note: no"})])
def test_the_answer_to_claude_is_what_it_was(asking, approve, answer):
    m, sid, sent = asking, _session(asking, "claude"), []

    async def body():
        cli = ClaudeSession.__new__(ClaudeSession)

        async def send(item):
            sent.append(item)
        cli.send = send
        task = await _ask(m, sid, cli, _claude("Bash", BASH, description="Run the tests"))
        m.decide(sid, m.db.sessions.approvals(sid)[0]["id"], approve=approve, note="" if approve else "no")
        await asyncio.wait_for(task, scaled(5))

    asyncio.run(body())
    assert sent == [{"type": "control_response",
                     "response": {"subtype": "success", "request_id": "r-1", "response": answer}}]
