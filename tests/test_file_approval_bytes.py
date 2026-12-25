"""An approved file change binds the file's bytes, existence and mode, not only the diff a person reads.

The card shows a normalized text diff (CRLF read as LF, missing read as empty). A change the card can't show, made
after the card, still stops the write: line endings changed, an empty file created where none was, the file's
mode changed. A file whose bytes the card can't show (not UTF-8) is not asked about at all."""
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import subprocess

import pytest

from harness.fileops import FileOps
from harness.llm import Completion
from harness.manager import Manager
from harness.tools import Workspace
from harness_modules.memory_library.service import MemoryLibrary
from test_daemon import Script, call, make_cfg, wait_status, needs_pinned_dirs
from test_phase7 import git, library_remote

# So never on Windows, which also keeps only a read-only flag rather than mode bits, and whose core.autocrlf checks
# out LF and CRLF blobs as the same bytes.
pytestmark = needs_pinned_dirs

RULES = [{"tool": name, "action": "ask", "reason": "test"} for name in ("write_file", "edit_file")]
PATH = "notes.md"
OLD = b"line 1\nline 2\nline 3\n"


def _run(tmp_path, monkeypatch, tool_call, seed: bytes | None, outside) -> tuple[str, bytes | None]:
    """Seed the workspace file (or leave it missing), ask for `tool_call`, run `outside(path)` while the card waits,
    approve, and return the tool's result and the file's bytes afterwards."""
    original = Workspace.__init__
    seeded = []

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.root.mkdir(parents=True, exist_ok=True)
        if seed is not None and not seeded:  # once: a later Workspace must not put back what `outside` removed
            (self.root / PATH).write_bytes(seed)
            seeded.append(True)
    monkeypatch.setattr(Workspace, "__init__", init)
    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script([Completion(tool_calls=[tool_call]),
                                                              Completion(content="ok")]))

    async def body():
        await m.start()
        try:
            sid = m.create("update the notes", project="guarded")["id"]
            await wait_status(m, sid, "waiting_approval")
            ws = m.runner.workspace(m.db.sessions.get_session(sid))
            assert isinstance(ws, Workspace)
            target = ws.root / PATH
            outside(target)
            [approval] = m.db.sessions.pending_approvals(sid)
            m.decide(sid, approval["id"], approve=True)
            s = await wait_status(m, sid, "done")
            result = next(msg["content"] for msg in s["context"] if msg["role"] == "tool")
            return result, (target.read_bytes() if target.exists() else None)
        finally:
            await m.stop()
    return asyncio.run(body())


def test_a_line_ending_change_after_the_card_stops_an_approved_write(tmp_path, monkeypatch):
    result, data = _run(tmp_path, monkeypatch, call("write_file", 0, path=PATH, content="replaced\n"), OLD,
                        lambda p: p.write_bytes(OLD.replace(b"line 2\n", b"line 2\r\n")))
    assert "changed after this change was approved" in result, result
    assert data == OLD.replace(b"line 2\n", b"line 2\r\n")


@pytest.mark.parametrize("tool_call, new", [
    (call("write_file", 0, path=PATH, content="replaced\n"), b"replaced\n"),
    (call("edit_file", 0, path=PATH, old_text="line 2", new_text="line two"), b"line 1\nline two\nline 3\n"),
], ids=["write_file", "edit_file"])
@pytest.mark.parametrize("mode", [0o4755, 0o2755, 0o2644, 0o6711])
def test_an_approved_change_to_a_setuid_or_setgid_file_is_made_without_those_bits(tmp_path, monkeypatch, tool_call,
                                                                                  new, mode):
    """The kernel clears the bits when the new contents are written: that is not another writer's change."""
    original = Workspace.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / PATH
        if not path.exists():
            path.write_bytes(OLD)
            path.chmod(mode)
            assert stat.S_IMODE(path.stat().st_mode) == mode, "this file system keeps no such bits"
    monkeypatch.setattr(Workspace, "__init__", init)
    left = []
    monkeypatch.setattr(Manager, "stop", _then(Manager.stop, lambda m: left.append(
        stat.S_IMODE((m.runner.workspace(m.db.sessions.sessions_with_status("done")[0]).root / PATH).stat().st_mode))))
    result, data = _run(tmp_path, monkeypatch, tool_call, None, lambda _path: None)
    assert not result.startswith("Error"), result
    assert data == new and left == [mode & 0o1777]


def _then(stop, look):
    """`stop`, with `look` called on the manager just before it."""
    async def looked(self, *args, **kwargs):
        look(self)
        return await stop(self, *args, **kwargs)
    return looked


@pytest.mark.parametrize("path", ["pkg/__init__.py", "empty.txt"])
def test_an_approved_write_file_can_create_an_empty_file(tmp_path, monkeypatch, path):
    """An empty file has no diff, so its card says in words what the write does."""
    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script([
        Completion(tool_calls=[call("write_file", 0, path=path, content="")]), Completion(content="ok")]))

    async def body():
        await m.start()
        try:
            sid = m.create("make a package", project="guarded")["id"]
            await wait_status(m, sid, "waiting_approval", "done")
            [approval] = m.db.sessions.pending_approvals(sid)
            assert approval["detail"] == f"Creates the empty file {path}."
            target = m.runner.workspace(m.db.sessions.get_session(sid)).root / path
            assert not target.exists()
            m.decide(sid, approval["id"], approve=True)
            await wait_status(m, sid, "done")
            assert target.read_bytes() == b""
        finally:
            await m.stop()
    asyncio.run(body())


def test_a_write_that_leaves_an_empty_file_empty_is_not_asked(tmp_path):
    files = FileOps(tmp_path, 65536)
    (tmp_path / PATH).write_bytes(b"")
    assert files.approval_card("write_file", {"path": PATH, "content": ""})[0] == ""


def test_an_empty_file_created_after_a_card_for_a_new_file_stops_the_write(tmp_path, monkeypatch):
    result, data = _run(tmp_path, monkeypatch, call("write_file", 0, path=PATH, content="new file\n"), None,
                        lambda p: p.write_bytes(b""))
    assert "changed after this change was approved" in result, result
    assert data == b""


def test_a_file_deleted_after_a_card_for_an_empty_file_stops_the_write(tmp_path, monkeypatch):
    result, data = _run(tmp_path, monkeypatch, call("write_file", 0, path=PATH, content="filled\n"), b"",
                        lambda p: p.unlink())
    assert "changed after this change was approved" in result, result
    assert data is None


def test_a_mode_change_after_the_card_stops_an_approved_edit(tmp_path, monkeypatch):
    result, data = _run(tmp_path, monkeypatch,
                        call("edit_file", 0, path=PATH, old_text="line 2\n", new_text="line two\n"), OLD,
                        lambda p: os.chmod(p, 0o600))
    assert "changed after this change was approved" in result, result
    assert data == OLD


def test_a_file_that_is_not_utf8_is_not_asked_about(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    s = m.create("overwrite it", project="scratch")
    ws = m.runner.workspace(s)
    assert isinstance(ws, Workspace)
    ws.root.mkdir(parents=True, exist_ok=True)
    (ws.root / PATH).write_bytes(b"\xff\n")
    try:
        detail, _, error = asyncio.run(m.runner._ask_details(s, "write_file", {"path": PATH, "content": "x\n"},
                                                             ws, "asks"))
        assert detail == ""
        assert error is not None, "a card that can't show the file's bytes was asked"
    finally:
        m.db.close()


class Approvals:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.sessions = self

    def approval_for_exact_call(self, _sid, call_id, tools, args):
        row = self.rows.get(call_id)
        return row if row is not None and row["tool"] in tools and row["args"] == args else None


def _push_bytes(tmp_path, bare, path: str, data: bytes) -> None:
    other = tmp_path / "other"
    if not other.exists():
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    git(other, "pull", "-q")
    (other / path).write_bytes(data)
    git(other, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", "add", "-A")
    git(other, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "meanwhile")
    git(other, "push", "-q")


def test_a_memory_file_line_ending_change_after_the_card_stops_the_write(tmp_path):
    bare, lib_cfg = library_remote(tmp_path)
    path = "categories/sport/memory.md"
    lib = MemoryLibrary(lib_cfg, db=None)
    approvals = Approvals()
    lib.db = approvals
    args = {"path": path, "content": "# Sport\n- rewritten\n", "summary": "Rewrite"}

    async def body():
        detail, _warning, binding = await lib.preview_bound("memory_write", args)
        before = (lib.root / path).read_bytes()
        _push_bytes(tmp_path, bare, path, before.replace(b"\n", b"\r\n"))
        # The store keeps the binding the preview returned with the card (the runner records it with the approval).
        approvals.rows["c1"] = {"status": "approved", "detail": detail, "tool": "memory_write", "args": args,
                                "binding": binding}
        with pytest.raises(Exception, match="changed after this change was proposed"):
            await lib.call("memory_write", args, session={"id": "s1"}, call_id="c1")
    asyncio.run(body())


def test_a_memory_file_that_is_not_utf8_is_not_asked_about(tmp_path):
    bare, lib_cfg = library_remote(tmp_path)
    path = "categories/sport/memory.md"
    _push_bytes(tmp_path, bare, path, b"# Sport\n\xff\n")
    lib = MemoryLibrary(lib_cfg, db=None)
    with pytest.raises(Exception, match="UTF-8"):
        asyncio.run(lib.preview("memory_write", {"path": path, "content": "# Sport\n", "summary": "Fix"}))


def test_a_mac_runner_reports_the_state_an_approval_binds(tmp_path):
    from test_phase4 import executor
    ex = executor(tmp_path, [tmp_path])
    ws = ex.workspace("abc123def0", create=True)
    (ws / PATH).write_bytes(OLD)
    os.chmod(ws / PATH, 0o640)
    args = {"path": PATH, "content": "replaced\n"}
    diff, state = ex.handle("r1", "card", {"session": "abc123def0", "name": "write_file", "args": args})
    assert "-line 1" in diff and "+replaced" in diff
    assert state == {PATH: {"path": PATH, "exists": True, "mode": 0o640,
                            "sha256": hashlib.sha256(OLD).hexdigest()}}
    _, missing = ex.handle("r2", "card", {"session": "abc123def0", "name": "write_file",
                                          "args": {"path": "new.md", "content": "x\n"}})
    assert missing == {"new.md": {"path": "new.md", "exists": False, "sha256": "", "mode": None}}
