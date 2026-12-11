"""Approval cards of file changes (write_file, edit_file, applying a delegated edit) hold the whole change.

A long diff is shown in full, opening with a line that says how long it is; a change too long to review in one
approval goes back to the agent with a way to split it, and nobody is asked."""
from __future__ import annotations

import asyncio

import pytest

from harness import delegate_edit
from harness.fileops import file_diff
from harness.manager import Manager
from harness.tools import Workspace
from test_daemon import make_cfg, needs_pinned_dirs

pytestmark = needs_pinned_dirs

PATH = "rounds.md"
LINES = 600
LONG = "This change is long: "


def _text(word: str, lines: int = LINES) -> str:
    return "# Rounds\n" + "".join(f"- {word} {n:05d}: on the back nine\n" for n in range(lines))


def _diff(old: str, new: str) -> str:
    return "\n".join(file_diff(old, new, f"a/{PATH}", f"b/{PATH}"))


@pytest.fixture
def session(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    s = m.create("edit the rounds file", project="scratch")
    ws = m.runner.workspace(s)
    assert isinstance(ws, Workspace)
    ws.root.mkdir(parents=True, exist_ok=True)
    yield m, s, ws
    m.db.close()


def _write(ws, text: str) -> None:
    (ws.root / PATH).write_text(text, encoding="utf-8")


def _ask(m, s, ws, name: str, args: dict):
    return asyncio.run(m.runner._ask_details(s, name, args, ws, "asks"))


def _assert_whole(detail: str, diff: str) -> None:
    first, _, rest = detail.partition("\n")
    assert first.startswith(LONG), first
    assert f"all {len(diff):,} characters" in first
    assert rest == diff  # every line, the middle included


def _delegate(s, old: str, new: str) -> dict:
    patch_id, proposal = delegate_edit.new_proposal({PATH: old}, [{"path": PATH, "old_text": old, "new_text": new}],
                                                   "k", "rewrite")
    s["run"]["delegate_proposals"] = {patch_id: proposal}
    return {"patch_id": patch_id}


def test_a_long_write_file_card_shows_every_line(session):
    m, s, ws = session
    _write(ws, _text("par"))
    detail, _, error = _ask(m, s, ws, "write_file", {"path": PATH, "content": _text("ace")})
    assert error is None
    _assert_whole(detail, _diff(_text("par"), _text("ace")))
    assert f"-- par {LINES // 2:05d}: on the back nine" in detail


def test_a_long_edit_file_card_shows_every_line(session):
    m, s, ws = session
    old = _text("par")
    _write(ws, old)
    block = "".join(f"- par {n:05d}: on the back nine\n" for n in range(100, 500))
    replaced = block.replace("par", "ace")
    detail, _, error = _ask(m, s, ws, "edit_file", {"path": PATH, "old_text": block, "new_text": replaced})
    assert error is None
    _assert_whole(detail, _diff(old, old.replace(block, replaced)))


def test_a_long_delegated_edit_card_shows_every_line(session):
    m, s, ws = session
    _write(ws, _text("par"))
    detail, _, error = _ask(m, s, ws, delegate_edit.APPLY, _delegate(s, _text("par"), _text("ace")))
    assert error is None
    _assert_whole(detail, _diff(_text("par"), _text("ace")))


def test_a_short_file_change_card_is_the_diff_alone(session):
    m, s, ws = session
    _write(ws, "a\nb\n")
    detail, _, error = _ask(m, s, ws, "write_file", {"path": PATH, "content": "a\nc\n"})
    assert error is None
    assert detail == _diff("a\nb\n", "a\nc\n")


@pytest.mark.parametrize("tool", ["write_file", "edit_file", delegate_edit.APPLY])
def test_a_file_change_too_long_for_one_approval_goes_back_to_the_agent(session, tool):
    m, s, ws = session
    old, new = _text("par", 2400), _text("ace", 2400)
    _write(ws, old)
    args = {"write_file": {"path": PATH, "content": new},
            "edit_file": {"path": PATH, "old_text": old.removeprefix("# Rounds\n"),
                          "new_text": new.removeprefix("# Rounds\n")}}.get(tool) or _delegate(s, old, new)
    detail, _, error = _ask(m, s, ws, tool, args)
    assert detail == ""
    assert error is not None and "smaller steps" in error, error
    assert (ws.root / PATH).read_text(encoding="utf-8") == old
