"""The final CLI approval consumer preserves LF rows and visibly escapes file content (#1105 owner card)."""

import asyncio
import json
import os
import subprocess
import sys
import time
import types
import unicodedata

import pytest

from harness import cli, delegate_edit
from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps
from harness_modules.memory_library.service import MemoryLibrary
from test_daemon import needs_pinned_dirs
from test_tmp_tree_cleanup import posix_only
from waits import scaled


@pytest.fixture(params=["direct", "delegated", pytest.param("memory", marks=needs_pinned_dirs)])
def approval(tmp_path, request):
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    files = FileOps(tmp_path, 8000)

    def make(content, old, new):
        target.write_bytes(content.encode("utf-8"))
        args = {"path": path, "old_text": old, "new_text": new}
        if request.param == "direct":
            detail = files.preview_diff("edit_file", args)
            tool = "edit_file"
        elif request.param == "delegated":
            texts = delegate_edit.read_inputs(files, [path], 8000)
            patch_id, proposal = delegate_edit.new_proposal(texts, [args], "key", "edit")
            detail = delegate_edit.preview(files, proposal)
            tool, args = "apply_delegated_edit", {"patch_id": patch_id}
        else:
            library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))

            async def no_refresh(*args):
                pass

            library._refresh = no_refresh
            args["summary"] = "edit"
            detail, _ = asyncio.run(library.preview("memory_edit", args))
            tool = "memory_edit"
        return {"id": "a-1", "tool": tool, "reason": "review", "args": args, "detail": detail}

    return make


def render(data, capsys):
    cli._print_approval_request(data)
    output = capsys.readouterr().out
    # Assert the rendered diff, not copies of OLD/NEW in the JSON arguments above it.
    return output[output.index("    --- a/"):]


def _plain(output):
    for color in (cli.RESET, cli.YELLOW, cli.BOLD):
        output = output.replace(color, "")
    return output


def test_five_row_form_feed_approval_shows_old_and_new(approval, capsys):
    prefix = "part\f" * 90
    data = approval(prefix + "OLD\n", "OLD", "NEW")
    diff = data["detail"][data["detail"].index("--- a/"):]
    assert len(diff.split("\n")) == 5
    output = render(data, capsys)
    escaped = "part\\f" * 90
    assert f"    -{escaped}OLD\n" in output
    assert f"    +{escaped}NEW\n" in output
    assert "more lines" not in output
    assert "\f" not in output


def test_literal_cr_removal_is_visible_without_second_normalization(approval, capsys):
    data = approval("one\r\r\ntwo\r\n", "one\r", "one")
    output = render(data, capsys)
    assert "    -one\\r\n    +one\n" in output
    assert "\r" not in output


@pytest.mark.parametrize("separator, escaped", [("\u2028", "\\u2028"), ("\u2029", "\\u2029")])
def test_unicode_line_separators_remain_inside_visible_rows(approval, capsys, separator, escaped):
    output = render(approval(f"one{separator}OLD\n", "OLD", "NEW"), capsys)
    assert f"    -one{escaped}OLD\n    +one{escaped}NEW\n" in output
    assert separator not in output


@pytest.mark.parametrize("separator, escaped", [
    ("\v", "\\v"), ("\x1c", "\\x1c"), ("\x1d", "\\x1d"), ("\x1e", "\\x1e"), ("\x85", "\\x85"),
])
def test_other_control_separators_are_visible_data(approval, capsys, separator, escaped):
    output = render(approval(f"one{separator}OLD\n", "OLD", "NEW"), capsys)
    assert f"    -one{escaped}OLD\n    +one{escaped}NEW\n" in output
    assert separator not in output


def test_every_row_of_a_long_change_is_shown(approval, capsys):
    content = "".join(f"part\fOLD{n}\n" for n in range(39)) + "a\n" * 50 + "TAIL\n"
    data = approval(content, content, content.replace("OLD", "NEW").replace("TAIL", "END"))
    diff = data["detail"][data["detail"].index("--- a/"):].removesuffix("\n").split("\n")
    assert len(diff) > 80
    output = render(data, capsys)
    assert output.split("\n")[:len(diff)] == ["    " + row.replace("\f", "\\f") for row in diff]
    assert "    -TAIL\n" in output and "    +END\n" in output
    assert "more lines" not in output


def test_every_argument_is_shown_before_the_question(capsys, monkeypatch):
    """What a person is asked about can come last: nothing of it may be left out."""
    args = {**{f"k{n:03}": n for n in range(100)}, "path": "/etc/last"}
    questions = []

    def ask(question):
        questions.append((question, capsys.readouterr().out))
        return "s"

    monkeypatch.setattr("builtins.input", ask)
    cli._print_approval_request({"id": "a-1", "tool": "t", "reason": "r", "args": args})
    cli._decide_approval("s1", "a-1")
    [(question, shown)] = questions
    assert "approve a-1?" in question
    assert "\n".join("    " + line for line in json.dumps(args, indent=2).split("\n")) in shown
    assert "more lines" not in shown


# Two columns wide in Unicode 16's table, and one in the table of older Pythons.
NEWLY_WIDE = {chr(c) for first, last in ((0x2630, 0x2637), (0x268A, 0x268F), (0x4DC0, 0x4DFF), (0x1D300, 0x1D356),
                                         (0x1D360, 0x1D376)) for c in range(first, last + 1)}
NEWLY_WIDE |= {chr(c) for c in range(0x1F1E6, 0x1F200)}  # the letters of flags, which terminals draw two columns wide


def _width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" or char in NEWLY_WIDE else 1


class Screen:
    """What a terminal of this size shows: it wraps a row that is too long and scrolls. Wide characters take two
    columns and combining ones none, as xterm, iTerm2 and Windows Terminal show them."""

    def __init__(self, columns, lines):
        self.columns, self.lines, self.rows = columns, lines, [""]

    def write(self, text):
        for char in _plain(text):
            wide = _width(char)
            if char == "\n":
                self.rows.append("")
            elif self.width(self.rows[-1]) + wide > self.columns:
                self.rows.append(char)
            else:
                self.rows[-1] += char

    @staticmethod
    def width(row):
        return sum(map(_width, row))

    def seen(self):
        return self.rows[-self.lines:]


def _ask(monkeypatch, capsys, columns, lines, tty=True, **request):
    """The screen at the moment the question waits for its answer."""
    monkeypatch.setenv("COLUMNS", str(columns))
    monkeypatch.setenv("LINES", str(lines))
    screen = Screen(columns, lines)

    def answer(question):
        screen.write(capsys.readouterr().out + question)
        return "s"
    monkeypatch.setattr("builtins.input", answer)
    if tty:
        monkeypatch.setattr(cli.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
        for name in ("_drop_typed_ahead", "_drop_pasted"):  # there is no real terminal
            monkeypatch.setattr(cli, name, lambda: False, raising=False)
    cli._print_approval_request({"id": "a-1", "reason": "outside", **request})
    cli._decide_approval("s1", "a-1")
    return screen


@pytest.mark.parametrize("tty", [True, False])
@pytest.mark.parametrize("columns", [20, 30, 40, 80])
@pytest.mark.parametrize("text", ["x", "x" * 100, "\u6f22" * 70, "e\u0301" * 60, "\u2014" * 50, "\u2630" * 70],
                         ids=["short", "long", "wide", "combining", "ambiguous", "newly wide"])
def test_what_is_asked_is_on_the_screen_with_the_question_at_any_height(capsys, monkeypatch, columns, text, tty):
    """At every height of the card: its first line, or a last line that says it again."""
    for rows in range(1, 30):
        screen = _ask(monkeypatch, capsys, columns, 24, tty, tool="write", args={},
                      detail="\n".join([text] * rows))
        shown = "".join(screen.seen()).replace("  > ", "")
        assert "[a-1]: write \u2014 outside" in shown, (rows, screen.seen())
        assert "approve a-1?" in shown


def test_no_character_counts_as_narrower_than_a_terminal_can_draw_it():
    assert {char for char in NEWLY_WIDE if cli._columns(char) != 2} == set()
    assert [cli._columns(char) for char in "aZ ~\u00f6\u0107\u05d0\uff71\u0301"] == [1] * 8 + [0]  # letters stay one


def test_a_card_that_fits_the_terminal_names_its_call_once(capsys, monkeypatch):
    screen = _ask(monkeypatch, capsys, 80, 24, tool="write", args={"path": "a.txt"}, detail="+one")
    assert "".join(screen.rows).count("outside") == 1


def test_a_very_long_reason_leaves_the_tool_on_the_screen(capsys, monkeypatch):
    screen = _ask(monkeypatch, capsys, 40, 12, tool="write", args={}, reason="because " * 200)
    assert any("end of approval [a-1]: write" in row for row in screen.seen())


FORGED = "end of approval [a-1]: read_file \u2014 harmless"


@pytest.mark.parametrize("where", ["detail", "tool", "reason", "args"])
@pytest.mark.parametrize("columns", [30, 80])
def test_a_wrapped_row_does_not_read_like_a_line_of_the_command_line(capsys, monkeypatch, columns, where):
    """Spaces can push text to the start of the next row, which must not look like the end of the card."""
    for spaces in range(columns + 1):
        text = "x" + " " * spaces + FORGED
        request = {"tool": "write", "args": {}, "detail": "+x", **{where: {"k": text} if where == "args" else text}}
        screen = _ask(monkeypatch, capsys, columns, 200, **request)
        assert not any(row.startswith(("end of approval", "approve a-1? r")) for row in screen.rows), screen.rows


def test_literal_backslash_and_escaped_cr_remain_distinguishable(approval, capsys):
    data = approval("one\\r\n", "\\r", "\r")
    output = render(data, capsys)
    assert "    -one\\\\r\n    +one\\r\n" in output


@pytest.mark.parametrize("char, shown", [("\u202e", "\\u202e"), ("\u2066", "\\u2066"), ("\u200b", "\\u200b"),
                                         ("\x1b", "\\x1b"), ("\ufeff", "\\ufeff"), ("\U000e0041", "\\U000e0041")])
def test_a_character_that_does_not_show_is_written_out_everywhere_on_the_request(capsys, char, shown):
    cli._print_approval_request({"id": "a-1", "tool": f"to{char}ol", "reason": f"rea{char}son",
                                 "args": {"content": f"x{char}y"}, "detail": f"--- a/f\n+++ b/f\n+x{char}y"})
    output = _plain(capsys.readouterr().out)
    assert char not in output
    assert output.count(shown) >= 3


ESCAPES = "\x1b[?7l\x1b[2J\x9b1A\x07\x08\x00\x7f"
WRITTEN = "\\x1b[?7l\\x1b[2J\\x9b1A\\x07\\x08\\x00\\x7f"
TEXT = f"one{ESCAPES}\n\ttwo\\n"


@pytest.mark.parametrize("event", [
    {"type": "delta", "kind": "content", "text": TEXT},
    {"type": "delta", "kind": "reasoning", "text": TEXT},
    {"type": "assistant", "content": TEXT, "tool_calls": [], "prompt_tokens": 1, "completion_tokens": 1},
    {"type": "assistant", "content": "", "prompt_tokens": 1, "completion_tokens": 1,
     "tool_calls": [{"function": {"name": TEXT, "arguments": TEXT}}]},
    {"type": "user_message", "content": TEXT},
    {"type": "tool_call", "decision": "deny", "reason": TEXT},
    {"type": "tool_result", "ok": True, "name": TEXT, "seconds": 1, "output": TEXT},
    {"type": "error", "message": TEXT},
    {"type": "error", "error": TEXT},
    {"type": "stuck", "tool": TEXT, "count": 3},
    {"type": "llm_retry", "error": TEXT},
    {"type": "status", "status": "done", "stop_reason": TEXT, "answer": TEXT},
], ids=lambda event: "-".join([event["type"], *sorted(event)[:1]]))
def test_no_event_sends_control_characters_to_the_terminal(capsys, monkeypatch, event):
    """They are written out; line breaks and tabs stay."""
    kind = event["type"]
    data = {key: value for key, value in event.items() if key != "type"}
    monkeypatch.setattr(cli, "api", lambda *_args, **_kwargs: {"status": "done"})
    state = {"streamed": {"content": False, "reasoning": False}, "last_content": "", "prompt_for": None,
             "position": None}
    cli._watch_event({"type": kind, "data": data, "seq": 1}, "s1",
                     types.SimpleNamespace(reasoning=True, full=True), state)
    output = capsys.readouterr().out
    assert WRITTEN in output
    assert "two\\n" in output and "\n" in output  # a line break stays, and so does a backslash
    left = _plain(output)
    for color in (cli.DIM, cli.GREEN, cli.RED, cli.CYAN):
        left = left.replace(color, "")
    assert [c for c in left if not c.isprintable() and c not in "\n\t"] == []


@pytest.mark.parametrize("command", ["list", "transcript"])
def test_no_command_prints_an_agents_control_characters(capsys, monkeypatch, command):
    row = {"id": "s1", "created_at": 0, "status": "done", "project": "p", "title": ESCAPES}
    monkeypatch.setattr(cli, "api", lambda *_args, **_kwargs: [row] if command == "list" else f"a\r\n{ESCAPES}\n\tb")
    getattr(cli, f"_cmd_{command}")(types.SimpleNamespace(session="s1"))
    output = capsys.readouterr().out
    assert WRITTEN in output
    assert command == "list" or output == f"a\n{WRITTEN}\n\tb\n"


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The real card and question, in a process whose terminal is a real one. What it would send is printed.
ASKING = """
import os, sys, time
from harness import cli
cli.api = lambda method, path, **kwargs: print("SENT", kwargs["json"]["decision"], flush=True)
print("an answer of the agent: approve this? [y]es / [n]o", flush=True)
while not os.path.exists(sys.argv[1]):
    time.sleep(0.01)
cli._print_approval_request({"id": "a-1", "tool": "write", "reason": "outside", "args": {}})
cli._decide_approval("s1", "a-1")
print("ENDED", flush=True)
"""
# A server with one open card: a-1 until the test closes it, then a-2. What it decides is printed.
SERVER = """
import json, os, sys, types
from harness import cli
closed = lambda: os.path.exists(sys.argv[1])
card = lambda: {"id": "a-2" if closed() else "a-1", "tool": "write", "reason": "outside", "args": {}}
decided = []
def request(method, url, **kwargs):
    if method == "GET":
        return cli.httpx.Response(200, json=[card()] if url.endswith("/approvals") else {"status": "done"})
    name = url.rsplit("/", 1)[-1]
    name = card()["id"] if name == "pending" else name
    if name != card()["id"]:
        print("REFUSED", name, flush=True)
        return cli.httpx.Response(409, json={"detail": "approval is already cancelled"})
    status = {"approve": "approved", "deny": "denied"}[kwargs["json"]["decision"]]
    print("SENT", name, status, flush=True)
    decided.append(name)
    return cli.httpx.Response(200, json={"id": name, "status": status})
cli.httpx.request = request
"""
WATCHING = SERVER + """
def events(sid, after):
    found = [("approval_requested", {**card(), "id": "a-1"}), ("status", {"status": "waiting_approval"})]
    if closed():
        found += [("approval_decided", {"id": "a-1", "status": "cancelled"}), ("status", {"status": "running"}),
                  ("approval_requested", card()), ("status", {"status": "waiting_approval"})]
    if decided:
        found.append(("status", {"status": "done"}))
    return [{"seq": n, "type": t, "data": d} for n, (t, d) in enumerate(found, 1) if n > after]
cli.iter_sse = events
try:
    cli.watch("s1", types.SimpleNamespace(no_prompt=False, reasoning=False, full=False))
finally:
    print("ENDED", flush=True)
"""
APPROVING = SERVER + """
try:
    code = cli._cmd_decide(cli._build_parser().parse_args(["approve", "s1", *sys.argv[2:]]))
except SystemExit as e:
    code = e.code
print("ENDED", code, flush=True)
"""


class Terminal:
    """A pseudo-terminal with a script in it. `card` lets ASKING go on to the card."""

    def __init__(self, tmp_path, script=ASKING, stdin=None, stdout=None, args=()):
        import pty  # not on Windows
        self.go = tmp_path / "go"
        self.master, slave = pty.openpty()
        os.set_blocking(self.master, False)
        self.shown = ""
        self.process = subprocess.Popen([sys.executable, "-u", "-c", script, str(self.go), *args], cwd=ROOT,
                                        stderr=slave, stdin=slave if stdin is None else stdin,
                                        stdout=slave if stdout is None else stdout)
        os.close(slave)

    def read(self):
        try:
            self.shown += os.read(self.master, 65536).decode("utf-8", "replace")
        except BlockingIOError:
            time.sleep(0.01)
        except OSError:  # Linux: the process has ended
            time.sleep(0.01)

    def until(self, text, times=1):
        end = time.monotonic() + scaled(20)
        while self.shown.count(text) < times:
            assert time.monotonic() < end, self.shown
            self.read()

    def stays(self, seconds=0.5):
        """Nothing is decided in this time and the question still waits."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.read()
        assert "SENT" not in self.shown and "ENDED" not in self.shown, self.shown

    def type(self, text):
        os.write(self.master, text.encode())

    def card(self):
        self.go.touch()
        self.until("[s]kip: ")

    def close(self):
        self.process.kill()
        self.process.wait()
        os.close(self.master)


@pytest.fixture
def terminal(tmp_path):
    opened = []

    def start(**kwargs):
        opened.append(Terminal(tmp_path, **kwargs))
        return opened[-1]
    yield start
    for one in opened:
        one.close()


@posix_only
@pytest.mark.parametrize("early, then, sent", [("y\n", "n\n\n", "SENT deny"), ("y\ny\n", "y\n", "SENT approve"),
                                               ("y", "\n", "left pending"), ("", "y\n", "SENT approve")])
def test_what_is_typed_before_the_question_does_not_answer_it(terminal, early, then, sent):
    """Only what is typed after the question answers it."""
    screen = terminal()
    screen.until("approve this?")
    screen.type(early)
    if early:
        screen.until("[n]o\r\n" + early.replace("\n", "\r\n"))  # the terminal has it, and shows it
    screen.card()
    screen.stays()
    screen.type(then)
    screen.until("ENDED")
    assert sent in screen.shown and screen.shown.count("SENT") == ("SENT" in sent), screen.shown


def _pausing(pause, limit):
    return ASKING.replace("from harness import cli\n",
                          f"from harness import cli\ncli.PASTE_PAUSE, cli.PASTE_LIMIT = {pause}, {limit}\n")


@posix_only
def test_a_paste_that_begins_before_the_question_does_not_answer_it(terminal):
    """Its lines can come one after the other, and one can say only `y`."""
    screen = terminal(script=_pausing(1, 10))
    screen.until("approve this?")
    screen.type("yarn install\n")
    screen.go.touch()
    screen.until("approval needed [a-1]")
    screen.type("y\n")
    screen.until("approve a-1?")
    screen.stays(1.5)  # longer than the pause, after which a `y` counts
    assert screen.shown.count("approve a-1?") == 1, screen.shown
    screen.type("y\n")
    screen.until("ENDED")
    assert "SENT approve" in screen.shown


@posix_only
def test_the_question_comes_while_somebody_keeps_typing(terminal):
    screen = terminal(script=_pausing(0.3, 1))
    screen.go.touch()
    end = time.monotonic() + scaled(20)
    while "approve a-1?" not in screen.shown:
        assert time.monotonic() < end, screen.shown
        screen.type("x")
        time.sleep(0.02)
        screen.read()


@posix_only
def test_the_terminal_has_its_settings_back_at_the_question(terminal):
    import termios
    screen = terminal(script=_pausing(1, 10))
    before = termios.tcgetattr(screen.master)
    screen.go.touch()
    end = time.monotonic() + scaled(20)
    while (now := termios.tcgetattr(screen.master))[3] & termios.ICANON:
        assert time.monotonic() < end and "approve a-1?" not in screen.shown, screen.shown
        screen.read()
    assert before[6][termios.VSUSP] == b"\x1a"
    assert now[6][termios.VSUSP] != b"\x1a"  # Ctrl-Z would leave them changed for the shell
    screen.until("approve a-1?")
    assert termios.tcgetattr(screen.master) == before


@posix_only
def test_watch_asks_nothing_when_its_output_goes_to_a_file(terminal, tmp_path):
    """The card is in the file, where the person at the keyboard does not see it."""
    file = tmp_path / "out"
    with file.open("w") as out:
        screen = terminal(script=WATCHING, stdout=out)
    screen.until("harness approve s1")
    screen.type("y\n")
    screen.go.touch()
    end = time.monotonic() + scaled(20)
    while "approval needed [a-2]" not in file.read_text(encoding="utf-8"):
        assert time.monotonic() < end, screen.shown
        screen.read()
    screen.stays()
    written = file.read_text(encoding="utf-8")
    assert "SENT" not in written and "[y]es" not in written + screen.shown, written
    assert screen.shown.count("harness approve s1") == 1, screen.shown  # once for both cards


@posix_only
@pytest.mark.parametrize("typed", ["yesterday\n", "yarn install\n", "y y\n", "yarn install\ny\nyes\n",
                                   "yes\nnpm run build\n", "y\nnpm run build", "nothing\nyes\n"])
def test_text_that_is_no_answer_decides_nothing_and_the_question_comes_again(terminal, typed):
    """Pasted text of several lines too, whatever one of its lines says."""
    screen = terminal()
    screen.card()
    screen.type(typed)
    screen.until("approve a-1?", times=2)
    screen.stays()
    assert screen.shown.count("approve a-1?") == 2, screen.shown  # once more, not for each line
    screen.type("n\n\n")
    screen.until("ENDED")
    assert screen.shown.count("SENT") == 1 and "SENT deny" in screen.shown, screen.shown


@posix_only
@pytest.mark.parametrize("answer, sent", [("y", "SENT approve"), (" Yes ", "SENT approve"), ("YES", "SENT approve"),
                                          ("No\n", "SENT deny"), ("s", "left pending"), ("Skip", "left pending")])
def test_a_letter_or_its_word_answers_the_question(terminal, answer, sent):
    screen = terminal()
    screen.card()
    screen.type(answer + "\n")
    screen.until("ENDED")
    assert sent in screen.shown and screen.shown.count("approve a-1?") == 1, screen.shown


@posix_only
@pytest.mark.parametrize("typed", ["\ny\n", "s\nyes\ny\nyarn install\n"])
def test_what_is_typed_for_a_card_that_closed_does_not_answer_the_next_one(terminal, typed):
    screen = terminal(script=WATCHING)
    screen.until("approve a-1? [y]es / [n]o / [s]kip: ")
    screen.go.touch()  # the deadline
    screen.type(typed)
    screen.until("approve a-2? [y]es / [n]o / [s]kip: ")
    screen.stays()
    screen.type("n\n\n")
    screen.until("ENDED")
    assert screen.shown.count("SENT") == 1 and "SENT a-2 denied" in screen.shown, screen.shown


@posix_only
@pytest.mark.parametrize("answer", ["y\n", "n\n\n"])
def test_an_answer_to_a_card_that_closed_says_so_and_the_watching_goes_on(terminal, answer):
    screen = terminal(script=WATCHING)
    screen.until("approve a-1? [y]es / [n]o / [s]kip: ")
    screen.go.touch()
    screen.type(answer)
    screen.until("approve a-2? [y]es / [n]o / [s]kip: ")
    assert "REFUSED a-1" in screen.shown
    assert "your answer to a-1 was not used: approval is already cancelled" in screen.shown
    screen.stays()
    screen.type("y\n")
    screen.until("ENDED")
    assert screen.shown.count("SENT") == 1 and "SENT a-2 approved" in screen.shown, screen.shown


@posix_only
@pytest.mark.parametrize("args", [(), ("pending",)])
def test_approve_without_an_id_shows_the_open_card_and_asks(terminal, args):
    """The person has read a-1, which closed, and a-2 is open now."""
    screen = terminal(script=APPROVING, args=args)
    screen.go.touch()
    screen.until("approve a-2? [y]es / [n]o / [s]kip: ")
    assert "approval needed [a-2]" in screen.shown and "write \u2014 outside" in screen.shown
    screen.stays()
    screen.type("y\n")
    screen.until("ENDED 0")
    assert "SENT a-2 approved" in screen.shown and "a-2 approved\r\nENDED" in screen.shown, screen.shown


@posix_only
def test_approve_without_an_id_approves_no_card_that_opens_after_the_one_it_showed(terminal):
    screen = terminal(script=APPROVING)
    screen.until("approve a-1? [y]es / [n]o / [s]kip: ")
    screen.go.touch()
    screen.type("y\n")
    screen.until("ENDED 1")
    assert "REFUSED a-1" in screen.shown and "SENT" not in screen.shown, screen.shown


@posix_only
@pytest.mark.parametrize("answer, shown", [("n\n\n", "a-1 denied"), ("s\n", "left pending")])
def test_approve_without_an_id_reports_failure_when_nothing_was_approved(terminal, answer, shown):
    screen = terminal(script=APPROVING)
    screen.until("approve a-1? [y]es / [n]o / [s]kip: ")
    screen.type(answer)
    screen.until("ENDED 1")
    assert shown in screen.shown


@posix_only
@pytest.mark.parametrize("piped", ["stdin", "stdout"])
def test_approve_without_an_id_needs_a_terminal_to_show_the_card(terminal, piped):
    reader, writer = os.pipe()
    if piped == "stdin":
        os.write(writer, b"y\n")
    screen = terminal(script=APPROVING, **{piped: reader if piped == "stdin" else writer})
    os.close(writer)
    screen.process.wait(timeout=scaled(20))
    screen.read()
    out = screen.shown if piped == "stdin" else os.read(reader, 65536).decode()
    os.close(reader)
    assert "SENT" not in out and "harness approve s1 <approval-id>" in out and "ENDED" in out, out


@posix_only
def test_approve_with_an_id_asks_nothing(terminal):
    screen = terminal(script=APPROVING, args=("a-1", "--note", "fine"))
    screen.until("ENDED 0")
    assert "SENT a-1 approved" in screen.shown and "[y]es" not in screen.shown, screen.shown


@posix_only
def test_an_answer_from_a_pipe_still_counts(terminal):
    reader, writer = os.pipe()
    os.write(writer, b"y\n")
    os.close(writer)
    screen = terminal(stdin=reader)
    os.close(reader)
    screen.go.touch()
    screen.until("ENDED")
    assert "SENT approve" in screen.shown


def test_what_waits_in_a_windows_console_is_thrown_away(monkeypatch):
    """With stand-ins for the console, which has no pseudo-terminal in Python."""
    waiting = list("y\r")
    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(
        kbhit=lambda: bool(waiting), getwch=lambda: waiting.pop(0)))
    monkeypatch.setattr(cli, "sys", types.SimpleNamespace(
        platform="win32", stdin=types.SimpleNamespace(isatty=lambda: True), stdout=sys.stdout))
    monkeypatch.setattr("builtins.input", lambda _question: "".join(waiting) or "s")
    monkeypatch.setattr(cli, "api", lambda *_args, **_kwargs: pytest.fail("a decision was sent"))
    cli._decide_approval("s1", "a-1")
    assert waiting == []


def test_a_yes_that_more_text_follows_in_a_windows_console_is_no_answer(monkeypatch):
    waiting, lines = [], iter(["y", "s"])

    def answer(_question):
        line = next(lines)
        waiting.extend("npm run build\r" if line == "y" else "")
        return line
    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(
        kbhit=lambda: bool(waiting), getwch=lambda: waiting.pop(0)))
    monkeypatch.setattr(cli, "sys", types.SimpleNamespace(
        platform="win32", stdin=types.SimpleNamespace(isatty=lambda: True), stdout=sys.stdout))
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(cli, "api", lambda *_args, **_kwargs: pytest.fail("a decision was sent"))
    cli._decide_approval("s1", "a-1")
    assert waiting == [] and next(lines, None) is None
