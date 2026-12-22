"""Memory library changes whose diff is longer than a short card.

The approval card holds the whole change, however long, so the user sees every line before approving, and a change
is applied only while the full recomputed diff is the one on the card: an edit anywhere in the file since the
proposal, its middle included, means the change is proposed again."""
from __future__ import annotations

import asyncio
import subprocess

import pytest

from harness.fileops import MAX_CARD_DIFF_CHARS, ToolError
from harness_modules.memory_library.service import MemoryLibrary
from test_phase7 import git, library_remote, remote_file
from test_daemon import needs_pinned_dirs

PATH = "categories/sport/rounds.md"
LINES = 600


def _old_text() -> str:
    return "# Rounds\n" + "".join(f"- 2026 round {n:04d}: par on the back nine\n" for n in range(LINES))


def _new_text() -> str:
    return "# Rounds\n" + "".join(f"- rewritten entry {n:04d}: kept the short version\n" for n in range(LINES))


def _push(tmp_path, bare, name: str, text: str, message: str) -> None:
    other = tmp_path / name
    if not other.exists():
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    git(other, "pull", "-q")
    (other / PATH).write_text(text, encoding="utf-8")
    git(other, "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A")
    git(other, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message)
    git(other, "push", "-q")


class Approvals:
    """The store's approvals, as the memory library reads them: one approved row per call id."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.sessions = self

    def approval_for_exact_call(self, _sid, call_id, tools, args):
        row = self.rows.get(call_id)
        return row if row is not None and row["tool"] in tools and row["args"] == args else None


@pytest.fixture
def long_change(tmp_path):
    bare, lib_cfg = library_remote(tmp_path)
    _push(tmp_path, bare, "other", _old_text(), "a long rounds file")
    lib = MemoryLibrary(lib_cfg, db=None)
    lib.db = Approvals()
    args = {"path": PATH, "content": _new_text(), "summary": "Rewrite the rounds file"}
    return tmp_path, bare, lib, args


@needs_pinned_dirs
def test_an_edit_in_the_middle_of_a_long_change_since_the_proposal_is_not_overwritten(long_change):
    tmp_path, bare, lib, args = long_change

    async def body():
        detail, _, binding = await lib.preview_bound("memory_write", args)
        # Someone changes one line in the middle of the file after the proposal; the line keeps its length.
        middle = LINES // 2
        edited = _old_text().replace(f"round {middle:04d}: par on", f"round {middle:04d}: ace on")
        assert len(edited) == len(_old_text())
        _push(tmp_path, bare, "other", edited, "an edit made meanwhile")
        lib.db.rows["c1"] = {"status": "approved", "detail": detail, "tool": "memory_write", "args": args,
                             "binding": binding}
        with pytest.raises(Exception, match="changed after this change was proposed"):
            await lib.call("memory_write", args, session={"id": "s1"}, call_id="c1")
        text, message = remote_file(tmp_path, bare, PATH)
        assert f"round {middle:04d}: ace on" in text
        assert message.startswith("an edit made meanwhile")
    asyncio.run(body())


@needs_pinned_dirs
def test_the_card_of_a_long_change_shows_all_of_it_and_says_it_is_long(long_change):
    _, _, lib, args = long_change

    async def body():
        detail, _ = await lib.preview("memory_write", args)
        summary, card = detail.split("\n\n", 1)
        assert summary == "Rewrite the rounds file"
        first, _, diff = card.partition("\n")
        assert first.startswith("This change is long: "), first
        assert f"all {len(diff):,} characters" in first
        expected = lib._diff(PATH, _old_text(), _new_text())
        assert diff == expected  # every line, the middle included
        middle = LINES // 2
        assert f"-- 2026 round {middle:04d}: par on the back nine" in diff
        assert f"+- rewritten entry {middle:04d}: kept the short version" in diff
    asyncio.run(body())


@needs_pinned_dirs
def test_a_long_change_applies_while_the_file_is_unchanged(long_change):
    tmp_path, bare, lib, args = long_change

    async def body():
        detail, _, binding = await lib.preview_bound("memory_write", args)
        lib.db.rows["c1"] = {"status": "approved", "detail": detail, "tool": "memory_write", "args": args,
                             "binding": binding}
        result = await lib.call("memory_write", args, session={"id": "s1"}, call_id="c1")
        assert "pushed" in result
        assert remote_file(tmp_path, bare, PATH)[0] == _new_text()
    asyncio.run(body())


@needs_pinned_dirs
def test_a_change_too_long_to_review_in_one_approval_is_refused_before_asking(long_change):
    tmp_path, bare, lib, _ = long_change
    lines = 2 * LINES * 2  # a rewrite whose diff is past the card's ceiling
    content = "# Rounds\n" + "".join(f"- rewritten entry {n:05d}: kept the short version\n" for n in range(lines))
    args = {"path": PATH, "content": content, "summary": "Rewrite everything"}
    _push(tmp_path, bare, "other", "# Rounds\n" + "".join(f"- 2026 round {n:05d}: par on the back nine\n"
                                                         for n in range(lines)), "a longer rounds file")

    async def body():
        assert len(lib._diff(PATH, remote_file(tmp_path, bare, PATH)[0], content)) > MAX_CARD_DIFF_CHARS
        with pytest.raises(ToolError, match="smaller steps"):
            await lib.preview("memory_write", args)
    asyncio.run(body())
    assert "rewritten" not in remote_file(tmp_path, bare, PATH)[0]


@needs_pinned_dirs
def test_a_short_change_card_is_the_diff_alone(long_change):
    _, _, lib, _ = long_change
    args = {"path": PATH, "content": _old_text() + "- one more round\n", "summary": "Add  a\nround"}

    async def body():
        detail, _ = await lib.preview("memory_write", args)
        assert detail == "Add a round\n\n" + lib._diff(PATH, _old_text(), args["content"])
    asyncio.run(body())
