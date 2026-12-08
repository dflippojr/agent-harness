"""An approved file change is refused when its file changes before the last look at it.

The new contents wait in a file beside the target. Before any file is renamed into place, each target is looked at
once more: it must still be the very file that was read (or still be missing), with the size and timestamps it had
then. Each test changes the target after its new contents are staged and before that look, as another process in the
workspace could: nothing is written, the other change stays, and no staged file is left behind."""
from __future__ import annotations

import asyncio
import os

import pytest

from harness import delegate_edit, fileops
from test_file_approval_atomic import CALLS, OLD, OUTSIDE, _approve, harness  # noqa: F401 (harness is a fixture)
from test_file_approval_atomic import pytestmark  # noqa: F401 (the same platforms as the checked write's tests)


def _rewrite(path):
    path.write_bytes(OUTSIDE)  # the same file, other bytes of another length


def _replace(path):
    other = path.with_name("other-writer")
    other.write_bytes(OUTSIDE)
    os.replace(other, path)  # another file under the name


def _replace_with_same_bytes(path):
    other = path.with_name("other-writer")
    other.write_bytes(path.read_bytes())
    os.replace(other, path)


def _remove(path):
    path.unlink()


def _before_the_last_look(monkeypatch, path, change):
    """Run change(path) once: after the new contents are staged, just before the target is looked at again."""
    real = fileops._Staged.unchanged
    hit = []

    def change_then_look(self):
        if not hit:
            assert self.tmp is not None, "the look came before the new contents were staged"
            hit.append(True)
            change(path)
        return real(self)
    monkeypatch.setattr(fileops._Staged, "unchanged", change_then_look)
    return hit


def _dispatch(m, sid, s, name, args, ws):
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, name, args, ws, None))


def _staged_files(root) -> list:
    return sorted(root.glob(".*.tmp"))


@pytest.mark.parametrize("name", sorted(CALLS))
@pytest.mark.parametrize("change", [_rewrite, _replace, _replace_with_same_bytes, _remove])
def test_a_change_before_the_last_look_stops_an_approved_write(harness, monkeypatch, name, change):  # noqa: F811
    m, sid, ws = harness
    target = ws.root / "notes.md"
    target.write_bytes(OLD)
    args = CALLS[name]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, name, args, ws, "asks"))
    assert error is None
    _approve(m, sid, "c1", name, args, detail, binding)
    hit = _before_the_last_look(monkeypatch, target, change)
    _dispatch(m, sid, s, name, args, ws)
    assert hit, "the file was never looked at again"
    after = {_rewrite: OUTSIDE, _replace: OUTSIDE, _replace_with_same_bytes: OLD, _remove: None}[change]
    assert (target.read_bytes() if target.exists() else None) == after
    assert _staged_files(ws.root) == []


def test_a_file_created_before_the_last_look_stops_an_approved_new_file(harness, monkeypatch):  # noqa: F811
    m, sid, ws = harness
    target = ws.root / "notes.md"
    args = CALLS["write_file"]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, "write_file", args, ws, "asks"))
    assert error is None and binding["notes.md"]["exists"] is False
    _approve(m, sid, "c1", "write_file", args, detail, binding)
    hit = _before_the_last_look(monkeypatch, target, _rewrite)
    _dispatch(m, sid, s, "write_file", args, ws)
    assert hit, "the file was never looked at again"
    assert target.read_bytes() == OUTSIDE
    assert _staged_files(ws.root) == []


def test_a_change_before_the_last_look_stops_a_whole_delegated_edit(harness, monkeypatch):  # noqa: F811
    m, sid, ws = harness
    for file in ("a.txt", "b.txt"):
        (ws.root / file).write_bytes(OLD)
    edits = [{"path": file, "old_text": "old", "new_text": "approved"} for file in ("a.txt", "b.txt")]
    patch_id, proposal = delegate_edit.new_proposal({"a.txt": "old\n", "b.txt": "old\n"}, edits, "k", "both")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, run={**s["run"], "delegate_proposals": {patch_id: proposal}})
    s = m.db.sessions.get_session(sid)
    args = {"patch_id": patch_id}
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, delegate_edit.APPLY, args, ws, "asks"))
    assert error is None
    _approve(m, sid, "c1", delegate_edit.APPLY, args, detail, binding)
    # Both files' new contents are staged; the second file changes before either is looked at again.
    hit = _before_the_last_look(monkeypatch, ws.root / "b.txt", _replace)
    _dispatch(m, sid, s, delegate_edit.APPLY, args, ws)
    assert hit, "the files were never looked at again"
    assert (ws.root / "a.txt").read_bytes() == OLD, "part of the approved edit was written"
    assert (ws.root / "b.txt").read_bytes() == OUTSIDE
    assert _staged_files(ws.root) == []
