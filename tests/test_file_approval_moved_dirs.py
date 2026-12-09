"""An approved file change is made only through directories that are still where its path names them.

The change reads and writes the file through directories opened one at a time from the workspace root, without
following a link. An open directory stays open even after it is moved, so another writer could move the file's
directory away (out of the workspace, or elsewhere inside it) and put another directory, or a link to the moved one, in
its place. The change must not follow the moved directory. Each test moves the directory at one point: just before the
file is read, just before its new contents are staged, just before the last look at it, or just before the rename.
Nothing is written to the moved directory or to what took its place, and no staged file is left behind."""
from __future__ import annotations

import asyncio
import os

import pytest

from harness import delegate_edit, fileops
from test_file_approval_atomic import OLD, _approve, harness  # noqa: F401 (harness is a fixture)
from test_daemon import needs_pinned_dirs

pytestmark = needs_pinned_dirs

OWNER = b"new owner data\n"
CALLS = {"write_file": {"path": "pages/notes.md", "content": "approved\n"},
         "edit_file": {"path": "pages/notes.md", "old_text": "old", "new_text": "approved"}}


def _move_pages(root, where: str):
    """Move root/pages away, put another directory (or a link to the moved one) in its place, and return where it
    went."""
    pages = root / "pages"
    away = root.parent / "moved-pages" if where != "inside" else root / "elsewhere"
    os.rename(pages, away)
    if where == "linked back":
        os.symlink(away, pages, target_is_directory=True)
    else:
        pages.mkdir()
        (pages / "notes.md").write_bytes(OWNER)
    return away


def _hook(monkeypatch, when: str, root, where: str) -> list:
    """Move root/pages once, at `when`; the returned list holds where it went once it has moved."""
    moved: list = []

    def once():
        if not moved:
            moved.append(_move_pages(root, where))

    if when == "before the read":
        real_read = fileops._read_at

        def read_at(dfd, name, shown, link):
            once()
            return real_read(dfd, name, shown, link)
        monkeypatch.setattr(fileops, "_read_at", read_at)
    elif when == "before staging":
        real_stage = fileops._Staged.stage

        def stage(self, data):
            once()
            return real_stage(self, data)
        monkeypatch.setattr(fileops._Staged, "stage", stage)
    else:
        attr = "unchanged" if when == "before the last look" else "commit"
        real = getattr(fileops._Staged, attr)

        def wrapped(self):
            once()
            return real(self)
        monkeypatch.setattr(fileops._Staged, attr, wrapped)
    return moved


def _dispatch(m, sid, s, name, args, ws):
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, name, args, ws, None))


@pytest.mark.parametrize("name", sorted(CALLS))
@pytest.mark.parametrize("where", ["outside", "inside", "linked back"])
@pytest.mark.parametrize("when", ["before the read", "before staging", "before the last look", "before the rename"])
def test_a_directory_moved_during_an_approved_change_is_not_written_to(harness, monkeypatch, when, where, name):  # noqa: F811
    m, sid, ws = harness
    (ws.root / "pages").mkdir()
    (ws.root / "pages" / "notes.md").write_bytes(OLD)
    args = CALLS[name]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, name, args, ws, "asks"))
    assert error is None, error
    _approve(m, sid, "c1", name, args, detail, binding)
    moved = _hook(monkeypatch, when, ws.root, where)
    _dispatch(m, sid, s, name, args, ws)
    assert moved, "the directory was never moved"
    away = moved[0]
    assert (away / "notes.md").read_bytes() == OLD, "the change followed the moved directory"
    if where != "linked back":
        assert (ws.root / "pages" / "notes.md").read_bytes() == OWNER
    assert sorted(away.glob(".*.tmp")) == [] and sorted((ws.root / "pages").glob(".*.tmp")) == []


def test_a_directory_moved_between_two_renames_stops_the_second_and_puts_the_first_back(harness, monkeypatch):  # noqa: F811
    """A delegated edit of two files in two directories: the second file's directory moves out of the workspace after
    the first file is renamed in. The second is not written and the first is put back."""
    m, sid, ws = harness
    for folder in ("a", "pages"):
        (ws.root / folder).mkdir()
    (ws.root / "a" / "first.txt").write_bytes(OLD)
    (ws.root / "pages" / "notes.md").write_bytes(OLD)
    edits = [{"path": path, "old_text": "old", "new_text": "approved"} for path in ("a/first.txt", "pages/notes.md")]
    patch_id, proposal = delegate_edit.new_proposal({"a/first.txt": "old\n", "pages/notes.md": "old\n"}, edits, "k",
                                                    "both")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, run={**s["run"], "delegate_proposals": {patch_id: proposal}})
    s = m.db.sessions.get_session(sid)
    args = {"patch_id": patch_id}
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, delegate_edit.APPLY, args, ws, "asks"))
    assert error is None, error
    _approve(m, sid, "c1", delegate_edit.APPLY, args, detail, binding)
    real, moved = fileops._Staged.commit, []

    def commit(self):
        if self.rel == "pages/notes.md" and not moved:
            moved.append(_move_pages(ws.root, "outside"))
        return real(self)
    monkeypatch.setattr(fileops._Staged, "commit", commit)
    _dispatch(m, sid, s, delegate_edit.APPLY, args, ws)
    assert moved, "the directory was never moved"
    assert (moved[0] / "notes.md").read_bytes() == OLD, "the change followed the moved directory"
    assert (ws.root / "pages" / "notes.md").read_bytes() == OWNER
    assert (ws.root / "a" / "first.txt").read_bytes() == OLD, "the first file was not put back"


def test_a_rollback_does_not_follow_a_directory_moved_after_its_file_went_in(harness, monkeypatch):  # noqa: F811
    """A delegated edit of two files in two directories: once the first file is renamed in, its directory moves out of
    the workspace, and the second file can't go in. The first file is not put back through the moved directory, and
    the failure says it could not be put back."""
    m, sid, ws = harness
    for folder in ("pages", "z"):
        (ws.root / folder).mkdir()
    (ws.root / "pages" / "notes.md").write_bytes(OLD)
    (ws.root / "z" / "last.txt").write_bytes(OLD)
    edits = [{"path": path, "old_text": "old", "new_text": "approved"} for path in ("pages/notes.md", "z/last.txt")]
    patch_id, proposal = delegate_edit.new_proposal({"pages/notes.md": "old\n", "z/last.txt": "old\n"}, edits, "k",
                                                    "both")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, run={**s["run"], "delegate_proposals": {patch_id: proposal}})
    s = m.db.sessions.get_session(sid)
    args = {"patch_id": patch_id}
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, delegate_edit.APPLY, args, ws, "asks"))
    assert error is None, error
    _approve(m, sid, "c1", delegate_edit.APPLY, args, detail, binding)
    real, moved = fileops._Staged.commit, []

    def commit(self):
        if self.rel == "z/last.txt":  # the first file is in: its directory moves, and this one can't go in
            moved.append(_move_pages(ws.root, "outside"))
            raise OSError("disk full")
        return real(self)
    monkeypatch.setattr(fileops._Staged, "commit", commit)
    call = {"id": "c1", "type": "function", "function": {"name": delegate_edit.APPLY, "arguments": "{}"}}
    with pytest.raises(Exception, match="Could not put back: pages/notes.md"):
        asyncio.run(m.runner._dispatch(sid, s, call, delegate_edit.APPLY, args, ws, None))
    assert moved, "the second file never came to its rename"
    assert (moved[0] / "notes.md").read_bytes() == b"approved\n", "the rollback wrote through the moved directory"
    assert sorted(moved[0].glob(".*.tmp")) == []
    assert (ws.root / "pages" / "notes.md").read_bytes() == OWNER
    assert (ws.root / "z" / "last.txt").read_bytes() == OLD
