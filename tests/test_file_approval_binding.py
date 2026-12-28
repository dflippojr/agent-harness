"""An approved write_file or edit_file applies only while its diff is still the one its card showed.

The diff is worked out again just before the write, against the file as it is then: if the file changed after the
card was made (so the card no longer shows what the write would do), nothing is written and the agent proposes it
again. A change whose diff can't be shown is not asked at all. The same holds over MCP in split mode."""
from __future__ import annotations

import asyncio

from harness.cli_backends import CliBackendError
from harness.config import BackendConfig
from harness.llm import Completion
from harness.manager import Manager
from harness.tools import Workspace
from test_daemon import Script, call, make_cfg, wait_status, needs_pinned_dirs
from waits import scaled

pytestmark = needs_pinned_dirs

RULES = [{"tool": name, "action": "ask", "reason": "test"}
         for name in ("write_file", "edit_file", "mcp__harness__write_file")]
PATH = "notes.md"
CHANGED = "Error: notes.md changed after this change was approved"


def _old(lines: int = 40) -> str:
    return "".join(f"line {n:03d}: unchanged\n" for n in range(lines))


def _manager(tmp_path, steps) -> tuple[Manager, Script]:
    script = Script(steps + [Completion(content="ok")])
    return Manager(make_cfg(tmp_path, rules=RULES), chat=script), script


def _workspace(m: Manager, sid: str) -> Workspace:
    ws = m.runner.workspace(m.db.sessions.get_session(sid))
    assert isinstance(ws, Workspace)
    return ws


def _tool_result(m: Manager, sid: str) -> str:
    s = m.db.sessions.get_session(sid)
    return next(msg["content"] for msg in s["context"] if msg["role"] == "tool")


def _run_with_outside_edit(tmp_path, tool_call, outside):
    """Ask for `tool_call`; while its card waits, someone edits the file (`outside`); then the user approves."""
    m, _ = _manager(tmp_path, [Completion(tool_calls=[tool_call])])

    async def body():
        await m.start()
        try:
            sid = m.create("update the notes", project="guarded")["id"]
            await wait_status(m, sid, "waiting_approval")
            ws = _workspace(m, sid)
            target = ws.root / PATH
            target.write_text(outside(target.read_text(encoding="utf-8")), encoding="utf-8")
            edited = target.read_text(encoding="utf-8")
            [approval] = m.db.sessions.pending_approvals(sid)
            m.decide(sid, approval["id"], approve=True)
            await wait_status(m, sid, "done")
            return _tool_result(m, sid), target.read_text(encoding="utf-8"), edited
        finally:
            await m.stop()
    return asyncio.run(body())


def test_an_approved_write_file_is_not_applied_over_a_file_changed_since_its_card(tmp_path, monkeypatch):
    _seed_on_start(monkeypatch)
    result, text, edited = _run_with_outside_edit(
        tmp_path, call("write_file", 0, path=PATH, content="a short replacement\n"),
        lambda old: old.replace("line 020: unchanged", "line 020: CHANGED!"))
    assert result.startswith(CHANGED), result
    assert text == edited  # the edit made meanwhile is kept


def test_an_approved_edit_file_is_not_applied_when_its_lines_changed_since_its_card(tmp_path, monkeypatch):
    _seed_on_start(monkeypatch)
    result, text, edited = _run_with_outside_edit(
        tmp_path, call("edit_file", 0, path=PATH, old_text="line 020: unchanged\n", new_text="line 020: edited\n"),
        lambda old: old.replace("line 021: unchanged", "line 021: CHANGED!"))  # inside the card's context lines
    assert result.startswith(CHANGED), result
    assert text == edited


def test_an_approved_write_file_applies_while_the_file_is_unchanged(tmp_path, monkeypatch):
    _seed_on_start(monkeypatch)
    result, text, _ = _run_with_outside_edit(tmp_path, call("write_file", 0, path=PATH, content="replaced\n"),
                                             lambda old: old)
    assert not result.startswith("Error"), result
    assert text == "replaced\n"


def _seed_on_start(monkeypatch) -> None:
    """Put the notes file in each session's workspace when its run prepares it, before the first tool call."""
    original = Workspace.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / PATH).exists():
            (self.root / PATH).write_text(_old(), encoding="utf-8")
    monkeypatch.setattr(Workspace, "__init__", init)


def test_a_file_change_whose_diff_cannot_be_shown_is_not_asked(tmp_path, monkeypatch):
    """A preview that comes back empty (a Mac runner's that failed, say) would be a card that shows nothing."""
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    s = m.create("overwrite it", project="scratch")
    ws = m.runner.workspace(s)
    assert isinstance(ws, Workspace)

    async def no_diff(_name, _args):
        return "", {}
    monkeypatch.setattr(ws, "approval_card", no_diff)
    try:
        for name, args in (("write_file", {"path": PATH, "content": "x\n"}),
                           ("edit_file", {"path": PATH, "old_text": "a", "new_text": "b"})):
            detail, _, error = asyncio.run(m.runner._ask_details(s, name, args, ws, "asks"))
            assert detail == ""
            assert error is not None and "diff" in error, error
    finally:
        m.db.close()


class FakeCli:
    def __init__(self):
        self.answers = []

    async def respond_permission(self, request_id, behavior, _args, _message=""):
        self.answers.append((request_id, behavior))


def test_a_split_mode_write_file_card_shows_its_diff_and_binds_the_write(tmp_path):
    cfg = make_cfg(tmp_path, rules=RULES)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", tool_mode="split")
    m = Manager(cfg)
    m.runner.cli_factory = lambda **kw: (_ for _ in ()).throw(CliBackendError("stop here"))
    write = {"path": PATH, "content": "a short replacement\n"}

    async def body():
        await m.start()
        try:
            sid = m.create("x", backend="claude", project="guarded")["id"]
            await wait_status(m, sid, "failed")
            await asyncio.gather(*m.tasks.values())
            s = m.db.sessions.get_session(sid)
            target = m.runner.split_workspace(s).root / PATH
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_old(), encoding="utf-8")
            cli = FakeCli()
            request = {"tool_name": "mcp__harness__write_file", "input": write, "tool_use_id": "toolu-1"}
            task = asyncio.create_task(m.runner._authorize_cli(sid, cli, "r1", request))  # type: ignore[arg-type]
            for _ in range(500):
                if m.db.sessions.pending_approvals(sid) or task.done():
                    break
                await asyncio.sleep(0.01)
            [approval] = m.db.sessions.pending_approvals(sid)
            assert "+a short replacement" in approval["detail"]
            target.write_text(_old().replace("line 020: unchanged", "line 020: CHANGED!"), encoding="utf-8")
            m.decide(sid, approval["id"], approve=True)
            await asyncio.wait_for(task, scaled(5))
            assert cli.answers == [("r1", "allow")]
            text, ok = await m.runner.mcp_call(sid, "write_file", write, "toolu-1")
            assert not ok and text.startswith(CHANGED), text
            assert "CHANGED!" in target.read_text(encoding="utf-8")
        finally:
            await m.stop()
    asyncio.run(body())
