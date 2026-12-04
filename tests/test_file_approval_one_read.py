"""An approval card's diff and its binding come from one read of the file, on the host that writes it.

If the card were worked out from one read and the binding from others, a file changed for the card's read and put
back for the others would get a card showing one change while its binding approved another: the restored bytes,
which the card never showed, would be written over."""
from __future__ import annotations

import asyncio
import os

import pytest

from harness import fileops
from harness.manager import Manager
from harness.tools import Workspace
from harness_modules.runners.service import RemoteWorkspace
from test_daemon import make_cfg, needs_pinned_dirs
from test_file_approval_atomic import InProcessRunner
from test_phase4 import executor

pytestmark = [needs_pinned_dirs, pytest.mark.skipif(os.name == "nt", reason="needs POSIX file semantics")]

OWNER = b"important owner data\n"
ARGS = {"path": "notes.md", "content": "approved\n"}


def _swap_for_the_preview(monkeypatch, target):
    """Whatever reads the file for the card's diff sees `temporary`; the file is put back right after."""
    real = fileops.FileOps.preview_diff

    def preview_diff(self, name, args):
        saved = target.read_bytes()
        target.write_bytes(b"temporary\n")
        try:
            return real(self, name, args)
        finally:
            target.write_bytes(saved)
    monkeypatch.setattr(fileops.FileOps, "preview_diff", preview_diff)


@pytest.fixture
def manager(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    yield m
    m.db.close()


def test_the_card_shows_the_bytes_its_binding_approves(manager, monkeypatch):
    s = manager.create("write the notes", project="scratch")
    ws = manager.runner.workspace(s)
    assert isinstance(ws, Workspace)
    ws.root.mkdir(parents=True, exist_ok=True)
    (ws.root / "notes.md").write_bytes(OWNER)
    _swap_for_the_preview(monkeypatch, ws.root / "notes.md")
    detail, _, error, binding = asyncio.run(manager.runner._ask_card(s, "write_file", ARGS, ws, "asks"))
    assert error is None
    assert "-important owner data" in detail and "temporary" not in detail, detail


def test_a_runner_card_shows_the_bytes_its_binding_approves(manager, monkeypatch, tmp_path):
    s = manager.create("write the notes", project="scratch")
    ex = executor(tmp_path / "mac", [tmp_path / "mac"])
    root = ex.workspace("abc123def0", create=True)
    (root / "notes.md").write_bytes(OWNER)
    hub = InProcessRunner(ex)
    ws = RemoteWorkspace(hub, "macbook", "abc123def0", 4096)  # type: ignore[arg-type]
    _swap_for_the_preview(monkeypatch, root / "notes.md")
    detail, _, error, binding = asyncio.run(manager.runner._ask_card(s, "write_file", ARGS, ws, "asks"))  # type: ignore[arg-type]
    assert error is None, error
    assert "-important owner data" in detail and "temporary" not in detail, detail

