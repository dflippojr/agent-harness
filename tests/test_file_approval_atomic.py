"""An approved file change is checked and written as one step.

The check that the file is still as its card was made and the write itself happen together, under the same lock as
every other harness write to that file, and the write goes in only if the file is unchanged, at one last look, since
the check read it. Each test changes the file after that read, while the new contents are being written beside it:
before the last look, which refuses the write. A change another process makes between the last look and the rename
is outside what the step can see (docs/app-api.md, "What an approved file change is checked against")."""
from __future__ import annotations

import asyncio
import os
import stat

import pytest

from harness import delegate_edit, fileops
from harness.manager import Manager
from harness.runner_contract import RunnerError
from harness.tools import Workspace
from harness_modules.runners.service import RemoteWorkspace
from test_daemon import make_cfg, needs_pinned_dirs
from test_phase4 import executor

pytestmark = needs_pinned_dirs  # so never on Windows, where the last-moment change would also need other file semantics

OLD = b"old\n"
OUTSIDE = b"new owner data\n"
CALLS = {"write_file": {"path": "notes.md", "content": "approved\n"},
         "edit_file": {"path": "notes.md", "old_text": "old", "new_text": "approved"}}


@pytest.fixture
def harness(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    sid = m.create("change the notes", project="scratch")["id"]
    ws = m.runner.workspace(m.db.sessions.get_session(sid))
    assert isinstance(ws, Workspace)
    ws.root.mkdir(parents=True, exist_ok=True)
    yield m, sid, ws
    m.db.close()


def _change_while_staging(monkeypatch, path, data: bytes = OUTSIDE):
    """Change the file at `path` the first time new contents are written to disk: after the check has read it and
    before it is looked at for the last time."""
    real = fileops._write_all
    done = []

    def write_all(fd, payload):
        if not done:
            done.append(True)
            path.write_bytes(data)
        real(fd, payload)
    monkeypatch.setattr(fileops, "_write_all", write_all)
    return done


def _approve(m, sid, call_id, name, args, detail, binding):
    m.db.sessions.insert_approval({"id": "a-" + call_id, "session_id": sid, "tool_call_id": call_id, "tool": name,
                                   "args": args, "reason": "asks", "detail": detail, "binding": binding,
                                   "status": "approved"})


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_change_while_the_new_contents_are_staged_stops_an_approved_write(harness, monkeypatch, name):
    m, sid, ws = harness
    target = ws.root / "notes.md"
    target.write_bytes(OLD)
    args = CALLS[name]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, name, args, ws, "asks"))
    assert error is None
    _approve(m, sid, "c1", name, args, detail, binding)
    hit = _change_while_staging(monkeypatch, target)
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, name, args, ws, None))
    assert hit, "the write never reached the disk"
    assert target.read_bytes() == OUTSIDE


def test_a_change_while_the_new_contents_are_staged_stops_a_whole_delegated_edit(harness, monkeypatch):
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
    # The second file changes while the first one's new contents are written.
    _change_while_staging(monkeypatch, ws.root / "b.txt")
    call = {"id": "c1", "type": "function", "function": {"name": delegate_edit.APPLY, "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, delegate_edit.APPLY, args, ws, None))
    assert (ws.root / "a.txt").read_bytes() == OLD, "part of the approved edit was written"
    assert (ws.root / "b.txt").read_bytes() == OUTSIDE


class InProcessRunner:
    """A runner hub whose runner is a Mac runner Executor in this process."""

    def __init__(self, ex):
        self.ex = ex
        self.ops: list[str] = []

    async def call(self, _target, op, params, timeout=None):
        self.ops.append(op)
        try:
            return await asyncio.to_thread(self.ex.handle, "r1", op, params)
        except Exception as e:  # the hub reports a runner's failure as a RunnerError of its kind
            raise RunnerError(str(e), getattr(e, "kind", "internal")) from None

    def online(self, _target):
        return True


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_runner_checks_and_writes_an_approved_change_as_one_step(harness, monkeypatch, tmp_path, name):
    m, sid, _ = harness
    ex = executor(tmp_path / "mac", [tmp_path / "mac"])
    runner_sid = "abc123def0"
    root = ex.workspace(runner_sid, create=True)
    (root / "notes.md").write_bytes(OLD)
    hub = InProcessRunner(ex)
    ws = RemoteWorkspace(hub, "macbook", runner_sid, 4096)  # type: ignore[arg-type]
    args = CALLS[name]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, name, args, ws, "asks"))  # type: ignore[arg-type]
    assert error is None, error
    _approve(m, sid, "c1", name, args, detail, binding)
    _change_while_staging(monkeypatch, root / "notes.md")
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, name, args, ws, None))  # type: ignore[arg-type]
    assert (root / "notes.md").read_bytes() == OUTSIDE
    assert "file" not in hub.ops, "the write went to the runner without the state it was approved in"


def test_a_runner_too_old_for_approved_changes_writes_nothing(harness, monkeypatch, tmp_path):
    m, sid, _ = harness
    ex = executor(tmp_path / "mac", [tmp_path / "mac"])
    root = ex.workspace("abc123def0", create=True)
    (root / "notes.md").write_bytes(OLD)
    ws = RemoteWorkspace(InProcessRunner(ex), "macbook", "abc123def0", 4096)  # type: ignore[arg-type]
    args = CALLS["write_file"]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, "write_file", args, ws, "asks"))  # type: ignore[arg-type]
    assert error is None, error
    _approve(m, sid, "c1", "write_file", args, detail, binding)
    monkeypatch.delattr(type(ex), "op_file_bound")  # a runner deployed before approved changes were checked on it
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written: redeploy the runner"):
        asyncio.run(m.runner._dispatch(sid, s, call, "write_file", args, ws, None))  # type: ignore[arg-type]
    assert (root / "notes.md").read_bytes() == OLD


@pytest.mark.parametrize("how", ["rewritten", "swapped"])
def test_staged_contents_changed_before_the_rename_are_not_installed(harness, monkeypatch, how):
    """Another writer in the workspace changes the new contents waiting beside the target (in place, or by putting
    another file under the temporary name): the target is not replaced with them."""
    m, sid, ws = harness
    target = ws.root / "notes.md"
    target.write_bytes(OLD)
    args = CALLS["write_file"]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, "write_file", args, ws, "asks"))
    assert error is None
    _approve(m, sid, "c1", "write_file", args, detail, binding)
    real = fileops._Staged.unchanged
    hit = []

    def substitute_then_look(self):
        if self.tmp and not hit:
            hit.append(True)
            staged = self.path.parent / self.tmp
            if how == "rewritten":
                staged.write_bytes(b"substituted\n")
            else:
                other = self.path.parent / "other.tmp"
                other.write_bytes(b"substituted\n")
                os.replace(other, staged)
        return real(self)
    monkeypatch.setattr(fileops._Staged, "unchanged", substitute_then_look)
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, "write_file", args, ws, None))
    assert hit
    assert target.read_bytes() == OLD
    # Only a file the harness made is cleaned up: its own (rewritten in place) is removed, another writer's is not.
    left = [p.read_bytes() for p in ws.root.glob(".notes.md.*.tmp")]
    assert left == ([] if how == "rewritten" else [b"substituted\n"])


def _swap_name(staged, data: bytes = b"substituted\n"):
    """Put another file under the staged temporary name (a new inode), as another workspace writer could."""
    other = staged.with_name("other.tmp")
    other.write_bytes(data)
    os.replace(other, staged)


def test_a_staged_name_swapped_during_the_final_check_is_not_installed(harness, monkeypatch):
    """The temporary name is swapped while the final check reads the staged bytes back through its descriptor (which
    still reads the original): the target is not replaced with the file now under that name."""
    m, sid, ws = harness
    target = ws.root / "notes.md"
    target.write_bytes(OLD)
    args = CALLS["write_file"]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, "write_file", args, ws, "asks"))
    assert error is None
    _approve(m, sid, "c1", "write_file", args, detail, binding)
    real, calls = os.pread, []

    def pread(fd, n, offset):
        calls.append(offset)
        if len(calls) == 3:  # the second integrity pass, inside commit, as it starts reading back
            [staged] = ws.root.glob(".notes.md.*.tmp")
            _swap_name(staged)
        return real(fd, n, offset)
    monkeypatch.setattr(fileops.os, "pread", pread)
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, "write_file", args, ws, None))
    assert len(calls) >= 3
    assert target.read_bytes() == OLD
    # Only what the harness owns is cleaned up: the file another writer put under the name is left alone.
    assert [p.read_bytes() for p in ws.root.glob(".notes.md.*.tmp")] == [b"substituted\n"]


def test_a_rollback_whose_staged_name_is_swapped_does_not_install_it(harness, monkeypatch):
    """A delegated edit's second file is refused after its first was renamed in; while the first is being put back,
    another writer swaps the rollback's temporary name: that file is not renamed over the first."""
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
    real_commit, real_write = fileops._Staged.commit, fileops._write_all
    restoring = []

    def commit(self):
        if self.rel == "b.txt":  # the second file can't go in: the first must be put back
            raise OSError("disk full")
        real_commit(self)

    def write_all(fd, payload):
        real_write(fd, payload)
        if payload == OLD and not restoring:  # the rollback's copy of a.txt is staged
            restoring.append(True)
            [staged] = [p for p in ws.root.glob(".a.txt.*.tmp")]
            _swap_name(staged)
    monkeypatch.setattr(fileops._Staged, "commit", commit)
    monkeypatch.setattr(fileops, "_write_all", write_all)
    call = {"id": "c1", "type": "function", "function": {"name": delegate_edit.APPLY, "arguments": "{}"}}
    with pytest.raises(Exception, match="disk full"):
        asyncio.run(m.runner._dispatch(sid, s, call, delegate_edit.APPLY, args, ws, None))
    assert restoring, "the rollback never ran"
    assert (ws.root / "a.txt").read_bytes() != b"substituted\n", "the swapped-in file was installed"


def _rewrite(staged, data: bytes) -> None:
    staged.write_bytes(data)  # the same file, other bytes


def _toggle_mode(staged) -> None:
    os.chmod(staged, stat.S_IMODE(staged.stat().st_mode) ^ stat.S_IROTH)


def _link_elsewhere(staged) -> None:
    os.link(staged, staged.with_name("kept-copy"))  # a second name, through which the put-back file could be changed


@pytest.mark.parametrize("target", ["existing", "new"])
def test_a_staged_file_whose_mode_changed_is_not_installed(harness, monkeypatch, target):
    """Another writer changes the permission bits of the new contents waiting beside the target (the same file and the
    same bytes): the target is not replaced with them, whether it was there (and the staged file has its bits) or is
    new (and the staged file has the bits it was created with)."""
    m, sid, ws = harness
    path = ws.root / "notes.md"
    if target == "existing":
        path.write_bytes(OLD)
    args = CALLS["write_file"]
    s = m.db.sessions.get_session(sid)
    detail, _, error, binding = asyncio.run(m.runner._ask_card(s, "write_file", args, ws, "asks"))
    assert error is None
    assert binding["notes.md"]["exists"] is (target == "existing")
    _approve(m, sid, "c1", "write_file", args, detail, binding)
    real, hit = fileops._Staged.unchanged, []

    def chmod_then_look(self):
        if self.tmp and not hit:
            hit.append(True)
            _toggle_mode(self.path.parent / self.tmp)
        return real(self)
    monkeypatch.setattr(fileops._Staged, "unchanged", chmod_then_look)
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    with pytest.raises(Exception, match="Nothing was written"):
        asyncio.run(m.runner._dispatch(sid, s, call, "write_file", args, ws, None))
    assert hit, "the new contents were never staged"
    assert (path.read_bytes() if path.exists() else None) == (OLD if target == "existing" else None)
    assert sorted(ws.root.glob(".notes.md.*.tmp")) == [], "the harness left its own staged file behind"


ROLLBACK_COPY_CHANGES = {
    "rewritten": lambda staged: _rewrite(staged, b"unapproved\n"),
    "rewritten at the same length": lambda staged: _rewrite(staged, b"bad\n"),  # caught only by its digest
    "mode changed": _toggle_mode,
    "linked elsewhere": _link_elsewhere,
}


@pytest.mark.parametrize("how", sorted(ROLLBACK_COPY_CHANGES))
def test_a_rollback_copy_changed_in_place_is_not_installed(harness, monkeypatch, how):
    """A delegated edit's second file is refused after its first was renamed in; while the first is being put back,
    another writer changes the rollback's copy in place, the same file under the same name: that copy is not renamed
    over the first, and the failure says the first could not be put back."""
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
    real_commit, real_write = fileops._Staged.commit, fileops._write_all
    restoring = []

    def commit(self):
        if self.rel == "b.txt":  # the second file can't go in: the first must be put back
            raise OSError("disk full")
        real_commit(self)

    def write_all(fd, payload):
        real_write(fd, payload)
        if payload == OLD and not restoring:  # the rollback's copy of a.txt is staged
            restoring.append(True)
            [staged] = ws.root.glob(".a.txt.*.tmp")
            ROLLBACK_COPY_CHANGES[how](staged)
    monkeypatch.setattr(fileops._Staged, "commit", commit)
    monkeypatch.setattr(fileops, "_write_all", write_all)
    call = {"id": "c1", "type": "function", "function": {"name": delegate_edit.APPLY, "arguments": "{}"}}
    with pytest.raises(Exception, match=r"disk full\. Could not put back: a\.txt"):
        asyncio.run(m.runner._dispatch(sid, s, call, delegate_edit.APPLY, args, ws, None))
    assert restoring, "the rollback never ran"
    assert (ws.root / "a.txt").read_bytes() == b"approved\n", "the changed copy was installed"
    assert (ws.root / "a.txt").stat().st_nlink == 1
    assert (ws.root / "b.txt").read_bytes() == OLD
    assert sorted(ws.root.glob(".a.txt.*.tmp")) == [], "the harness left its own copy behind"


def test_a_rollback_removes_a_new_file_only_while_it_is_the_one_renamed_in(tmp_path, monkeypatch):
    """A change of two files whose first is new: the second can't go in, and meanwhile another writer has put its own
    file under the new file's name. Undoing the first must not remove the other writer's file."""
    files = fileops.FileOps(tmp_path, 8000)
    (tmp_path / "b.txt").write_bytes(OLD)
    targets = {rel: (files.target(rel), rel) for rel in ("a-new.txt", "b.txt")}
    binding = {"a-new.txt": fileops.file_state("a-new.txt", None, None),
               "b.txt": fileops.file_state("b.txt", OLD, stat.S_IMODE((tmp_path / "b.txt").stat().st_mode))}
    real_commit = fileops._Staged.commit

    def commit(self):
        if self.rel == "b.txt":
            other = tmp_path / "other-writer"
            other.write_bytes(OUTSIDE)
            os.replace(other, tmp_path / "a-new.txt")  # another file under the new file's name
            raise OSError("disk full")
        real_commit(self)
    monkeypatch.setattr(fileops._Staged, "commit", commit)
    with pytest.raises(fileops.ToolError, match=r"disk full\. Could not put back: a-new\.txt"):
        files.replace_bound(targets, binding, lambda _datas: {"a-new.txt": b"new\n", "b.txt": b"approved\n"})
    assert (tmp_path / "a-new.txt").read_bytes() == OUTSIDE, "the other writer's file was removed"
    assert (tmp_path / "b.txt").read_bytes() == OLD
