"""An approved file change is made to the file its card named, never through a link.

A link inside the workspace can point one name at another file with the same contents, so the card for one file
would read the same as the card for the other. An approved change therefore refuses a target that is a link or
sits under a linked directory, whether the link was there when the card was made or appeared after."""
from __future__ import annotations

import asyncio
import os

import pytest

from harness import delegate_edit
from harness.llm import Completion
from harness.manager import Manager
from harness.tools import Workspace
from test_daemon import Script, call, make_cfg, wait_status, needs_pinned_dirs

pytestmark = [pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="needs POSIX symlinks"), needs_pinned_dirs]

RULES = [{"tool": name, "action": "ask", "reason": "test"} for name in ("write_file", "edit_file")]
SAME = "value=old\n"
CALLS = {"write_file": {"path": "notes.txt", "content": "value=new\n"},
         "edit_file": {"path": "notes.txt", "old_text": "value=old", "new_text": "value=new"}}


def _workspace(m, sid) -> Workspace:
    ws = m.runner.workspace(m.db.sessions.get_session(sid))
    assert isinstance(ws, Workspace)
    ws.root.mkdir(parents=True, exist_ok=True)
    return ws


@pytest.fixture
def idle(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    sid = m.create("edit the notes", project="scratch")["id"]
    ws = _workspace(m, sid)
    (ws.root / "settings.txt").write_text(SAME, encoding="utf-8")
    yield m, sid, ws
    m.db.close()


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_change_to_a_link_is_not_asked(idle, name):
    m, sid, ws = idle
    os.symlink("settings.txt", ws.root / "notes.txt")
    s = m.db.sessions.get_session(sid)
    detail, _, error = asyncio.run(m.runner._ask_details(s, name, CALLS[name], ws, "asks"))
    assert detail == "" and error is not None, "a card naming notes.txt would change settings.txt"


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_change_under_a_linked_directory_is_not_asked(idle, name):
    m, sid, ws = idle
    (ws.root / "real").mkdir()
    (ws.root / "real" / "notes.txt").write_text(SAME, encoding="utf-8")
    os.symlink("real", ws.root / "docs")
    s = m.db.sessions.get_session(sid)
    args = {**CALLS[name], "path": "docs/notes.txt"}
    detail, _, error = asyncio.run(m.runner._ask_details(s, name, args, ws, "asks"))
    assert detail == "" and error is not None, "a card naming docs/notes.txt would change real/notes.txt"


def test_a_delegated_edit_through_a_link_is_not_asked(idle):
    m, sid, ws = idle
    os.symlink("settings.txt", ws.root / "notes.txt")
    patch_id, proposal = delegate_edit.new_proposal({"notes.txt": SAME}, [{"path": "notes.txt", "old_text": SAME,
                                                                           "new_text": "value=new\n"}], "k", "x")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, run={**s["run"], "delegate_proposals": {patch_id: proposal}})
    s = m.db.sessions.get_session(sid)
    detail, _, error = asyncio.run(m.runner._ask_details(s, delegate_edit.APPLY, {"patch_id": patch_id}, ws, "asks"))
    assert detail == "" and error is not None


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_link_swapped_in_after_the_card_stops_the_approved_change(tmp_path, monkeypatch, name):
    original = Workspace.__init__
    seeded = []

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.root.mkdir(parents=True, exist_ok=True)
        if not seeded:
            for file in ("notes.txt", "settings.txt"):
                (self.root / file).write_text(SAME, encoding="utf-8")
            seeded.append(True)
    monkeypatch.setattr(Workspace, "__init__", init)
    m = Manager(make_cfg(tmp_path, rules=RULES),
                chat=Script([Completion(tool_calls=[call(name, 0, **CALLS[name])]), Completion(content="ok")]))

    async def body():
        await m.start()
        try:
            sid = m.create("edit the notes", project="guarded")["id"]
            await wait_status(m, sid, "waiting_approval")
            root = _workspace(m, sid).root
            (root / "notes.txt").unlink()
            os.symlink("settings.txt", root / "notes.txt")  # same contents, so the diff reads the same
            [approval] = m.db.sessions.pending_approvals(sid)
            m.decide(sid, approval["id"], approve=True)
            s = await wait_status(m, sid, "done")
            result = next(msg["content"] for msg in s["context"] if msg["role"] == "tool")
            assert "Nothing was written" in result, result
            assert (root / "settings.txt").read_text(encoding="utf-8") == SAME
            assert (root / "notes.txt").is_symlink()
        finally:
            await m.stop()
    asyncio.run(body())
