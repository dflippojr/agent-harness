"""Applying a delegated edit is decided on a card that shows its change.

A proposal that no longer applies when the card is made would get an empty card; that is never asked. And an
approved apply writes only while the change worked out again is the one its card showed."""
from __future__ import annotations

import asyncio

import pytest

from harness import delegate_edit
from harness.manager import Manager
from harness.tools import Workspace
from test_daemon import make_cfg

PATH = "a.txt"


@pytest.fixture
def session(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    sid = m.create("edit a.txt", project="scratch")["id"]
    ws = m.runner.workspace(m.db.sessions.get_session(sid))
    assert isinstance(ws, Workspace)
    ws.root.mkdir(parents=True, exist_ok=True)
    (ws.root / PATH).write_text("old\n", encoding="utf-8")
    patch_id, proposal = delegate_edit.new_proposal({PATH: "old\n"}, [{"path": PATH, "old_text": "old\n",
                                                                      "new_text": "new\n"}], "k", "change it")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, run={**s["run"], "delegate_proposals": {patch_id: proposal}})
    yield m, sid, ws, {"patch_id": patch_id}
    m.db.close()


def test_a_delegated_edit_that_no_longer_applies_is_not_asked_with_an_empty_card(session):
    m, sid, ws, args = session
    (ws.root / PATH).write_text("temporary\n", encoding="utf-8")
    s = m.db.sessions.get_session(sid)
    detail, _, error = asyncio.run(m.runner._ask_details(s, delegate_edit.APPLY, args, ws, "asks"))
    assert detail == ""
    assert error is not None, "an empty card would have been asked"


def test_an_approved_delegated_edit_is_not_written_when_its_card_showed_another_change(session):
    m, sid, ws, args = session
    call = {"id": "c-apply", "type": "function", "function": {"name": delegate_edit.APPLY, "arguments": "{}"}}
    # The card was made while the file was stale (empty), and the file was put back before the approval.
    m.db.sessions.insert_approval({"id": "a-apply", "session_id": sid, "tool_call_id": "c-apply",
                                   "tool": delegate_edit.APPLY, "args": args, "reason": "asks", "detail": "",
                                   "status": "approved"})
    s = m.db.sessions.get_session(sid)
    with pytest.raises(Exception, match="changed"):
        asyncio.run(m.runner._dispatch(sid, s, call, delegate_edit.APPLY, args, ws, None))
    assert (ws.root / PATH).read_text(encoding="utf-8") == "old\n"
