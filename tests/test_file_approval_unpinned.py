"""Where directories can't be pinned (no dir_fd support: Windows), approved file changes are refused.

An approved change is checked and written through directories opened from the workspace root without following
links. A platform that can't do that gets no path-based stand-in, which a directory swapped for a junction could
redirect: the change is not asked, and an approval already given writes nothing."""
from __future__ import annotations

import asyncio

import pytest

from harness import fileops
from harness.fileops import FileOps, ToolError, file_state, write_bound_within
from harness.manager import Manager
from harness.tools import Workspace
from harness_modules.memory_library.service import MemoryLibrary
from test_daemon import make_cfg
from test_phase7 import library_remote

ARGS = {"path": "docs/notes.md", "content": "approved\n"}
REFUSED = "can't be made safely on this platform"


@pytest.fixture
def unpinned(monkeypatch):
    monkeypatch.setattr(fileops, "_DIR_FD", False)


def test_an_approved_change_is_not_asked(tmp_path, unpinned):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    try:
        s = m.create("write the notes", project="scratch")
        ws = m.runner.workspace(s)
        assert isinstance(ws, Workspace)
        ws.root.mkdir(parents=True, exist_ok=True)
        detail, _, error = asyncio.run(m.runner._ask_details(s, "write_file", ARGS, ws, "asks"))
        assert detail == "" and error is not None and REFUSED in error
    finally:
        m.db.close()


def test_an_approval_already_given_writes_nothing(tmp_path, monkeypatch):
    files = FileOps(tmp_path, 8000)
    binding = {"docs/notes.md": file_state("docs/notes.md", None, None)}  # given where directories could be pinned
    monkeypatch.setattr(fileops, "_DIR_FD", False)
    with pytest.raises(ToolError, match=REFUSED):
        files.write_bound("write_file", ARGS, binding)
    with pytest.raises(ToolError, match=REFUSED):
        write_bound_within(tmp_path, "docs/notes.md", binding, b"x")
    assert not (tmp_path / "docs").exists()


def test_a_memory_library_change_is_not_asked(tmp_path, unpinned):
    _, lib_cfg = library_remote(tmp_path)
    lib = MemoryLibrary(lib_cfg, db=None)
    with pytest.raises(ToolError, match=REFUSED):
        asyncio.run(lib.preview_bound("memory_write", {"path": "categories/sport/memory.md",
                                                       "content": "# Sport\n- new\n", "summary": "Add"}))
