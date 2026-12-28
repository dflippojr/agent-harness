"""The deadline of a card that a restart left open (`approval_timeout_seconds`).

A card that a request waits for is denied at its deadline and its run ends. One that nothing waits for closes with a note
and the run goes on; if its call comes back, a person decides it on a new card."""
from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

from harness.backends.codex import CodexSession
from harness.backends.events import PermissionRequest
from harness.cli_backends import ClaudeSession
from harness.config import BackendConfig, SandboxConfig
from harness.hosted_runs import _HeldSlot
from harness.manager import Manager
from harness.policy import Decision
from harness.runner import RunClock
from test_approval_asked_again import BASH, _insert, _statuses
from test_approval_asked_again import eager as eager  # the fixture
from test_claude_approval_card import _claude
from test_codex_approval_card import _restart
from test_codex_approval_ids import FakeCli, _ask, _drop, _session
from test_daemon import wait_status
from test_leftover_cards import _bash, _closed, _kept, _open, _restart_again
from test_phase8 import _claude_manager
from waits import scaled

LEFT = "Nobody decided it in time and nothing waits for it, so the run goes on without it."
EXPIRED = "Expired: nobody decided it in time."
TOOL = "mcp__harness__web_search"
OTHER = _claude("Bash", {"command": "make lint"}, "r-other", "toolu-other")


class WorkingCli(FakeCli):
    """A CLI that the runner reads: it says nothing until `says` holds a request. `held_back`: records that wait to be
    read, whatever the runner has read."""

    def __init__(self):
        super().__init__()
        self.says: asyncio.Queue[PermissionRequest] = asyncio.Queue()
        self.held_back = 0
        self.translator = SimpleNamespace(translate=lambda record: [record])

    @property
    def unread(self) -> int:
        return self.says.qsize() + self.held_back

    async def receive(self, timeout: float) -> PermissionRequest | None:
        with contextlib.suppress(asyncio.TimeoutError):
            return await asyncio.wait_for(self.says.get(), timeout)
        return None


async def _until(what, seconds: float = 5) -> None:
    """5 s at scale 4 is less than the 30 s after which the watch of the deadlines looks by itself."""
    deadline = time.monotonic() + scaled(seconds)
    while not what():
        assert time.monotonic() < deadline, "it did not happen in time"
        await asyncio.sleep(0.01)


def _time_is_over(m: Manager, aid: str) -> None:
    m.cfg.approval_timeout_seconds = 60
    web = m.db.web
    assert web.write(lambda: web.conn.execute("UPDATE approvals SET created_at = ? WHERE id = ?",
                                              (time.time() - 61, aid)).rowcount) == 1
    m.runner.deadlines_changed()


@contextlib.asynccontextmanager
async def _working(m: Manager, sid: str, cli: WorkingCli):
    """The runner reading a recovered CLI, on a backend slot, beside the watch of its deadlines."""
    r = m.runner
    async with _HeldSlot(asyncio.Semaphore(1)) as held:
        r._held_slots[sid], r._clocks[sid] = held, RunClock()
        run = asyncio.create_task(r._pump_cli(sid, cli, {"assignment_id": ""}, False, True))
        watch = asyncio.create_task(r._watch_deadlines(sid, run, None))
        await asyncio.sleep(0.05)
        try:
            yield run
        finally:
            await _drop(watch)
            await _drop(run)
            r._held_slots.pop(sid, None)
            r._clocks.pop(sid, None)


async def _close_at_deadline(m: Manager, sid: str, aid: str) -> None:
    async with _working(m, sid, WorkingCli()) as run:
        _time_is_over(m, aid)
        await _until(lambda: m.db.sessions.get_approval(aid)["status"] != "pending")
        assert not run.done() and sid not in m.runner._deadline_hit
    card = m.db.sessions.get_approval(aid)
    assert (card["status"], card["note"]) == ("cancelled", LEFT)


def _ask_a_person(m: Manager, monkeypatch) -> None:
    """From now on neither the policy nor the reviewer allows a call."""
    async def ask(*_args):
        return Decision("ask", "needs a person")
    monkeypatch.setattr(m.runner.policy_checks, "decide", ask)
    monkeypatch.setattr(m.runner.smart, "should_auto_approve", lambda _review: False)


# --- the deadline -----------------------------------------------------------------------------------------------

def test_a_leftover_card_closes_at_its_deadline_and_the_run_goes_on(tmp_path, monkeypatch):
    """The whole way, with a CLI process that works on something else after the restart."""
    async def body():
        m1, _, state = _claude_manager(tmp_path, "ask")
        await m1.start()
        sid = m1.create("run it", backend="claude")["id"]
        await wait_status(m1, sid, "waiting_approval")
        aid = m1.db.sessions.pending_approvals(sid)[0]["id"]
        await m1.stop()
        m1.db.close()

        m2, _, _ = _claude_manager(tmp_path, "inbox", state=state)
        reads, send = [], m2.runner._send_cli_inbox

        async def reading(sid, cli):  # the runner's first step before each record
            reads.append(1)
            await send(sid, cli)
        monkeypatch.setattr(m2.runner, "_send_cli_inbox", reading)
        await m2.start()
        await _until(lambda: len(reads) > 1, 15)
        assert m2.db.sessions.get_session(sid)["status"] == "waiting_approval"
        _time_is_over(m2, aid)
        await wait_status(m2, sid, "running", "done", "failed")
        s = m2.db.sessions.get_session(sid)
        assert (s["status"], s["stop_reason"]) == ("running", "")
        card = m2.db.sessions.get_approval(aid)
        assert (card["status"], card["note"]) == ("cancelled", LEFT)
        assert _closed(m2, sid) == [{"id": aid, "status": "cancelled", "note": LEFT}]
        assert m2.runner._clocks[sid].since is not None  # its time counts again
        await m2.send(sid, "go on")
        s = await wait_status(m2, sid, "done", "failed")
        assert (s["status"], s["stop_reason"], s["answer"]) == ("done", "final_message", "go on")
        await m2.stop()
        m2.db.close()

    asyncio.run(body())


def test_a_leftover_card_closes_beside_a_card_that_a_request_waits_for(eager, monkeypatch):
    m, sid, cli = eager, _session(eager, "claude"), WorkingCli()
    _ask_a_person(m, monkeypatch)
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid)
        async with _working(m, sid, cli) as run:
            cli.says.put_nowait(OTHER)
            await _until(lambda: m.runner.approval_events)
            _time_is_over(m, "a-old")
            await _until(lambda: _statuses(m, sid) != ["pending", "pending"])
            assert _statuses(m, sid) == ["cancelled", "pending"] and not run.done()
            assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
            m.decide(sid, m.db.sessions.approvals(sid)[-1]["id"], approve=True)
            await _until(lambda: cli.answers)
            assert cli.answers == [("r-other", "allow")]
            assert m.db.sessions.get_session(sid)["status"] == "running"

    asyncio.run(body())


def test_a_card_counts_as_waited_for_while_the_cli_has_said_something_unread(eager, monkeypatch):
    """The runner waits on a person for one request. What the CLI said after it may ask for the other card."""
    m, sid, cli = eager, _session(eager, "claude"), WorkingCli()
    _ask_a_person(m, monkeypatch)
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid)
        async with _working(m, sid, cli):
            cli.says.put_nowait(OTHER)
            await _until(lambda: m.runner.approval_events)
            cli.says.put_nowait(_bash("Run the tests"))
            _time_is_over(m, "a-old")
            await _until(lambda: _statuses(m, sid) != ["pending", "pending"])
            card = m.db.sessions.get_approval("a-old")
            assert (card["status"], card["note"]) == ("denied", EXPIRED)
            await _until(lambda: m.runner._deadline_hit.get(sid) == "approval_expired")

    asyncio.run(body())


def test_a_card_waits_for_its_verdict_until_the_runner_has_read_what_the_cli_said(eager):
    """The runner reads on by itself here, so the run does not end for a moment's doubt."""
    m, sid, cli = eager, _session(eager, "claude"), WorkingCli()
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid)
        async with _working(m, sid, cli) as run:
            cli.held_back = 1
            _time_is_over(m, "a-old")
            await asyncio.sleep(0.5)
            assert _statuses(m, sid) == ["pending"] and not run.done()
            cli.held_back = 0
            await _until(lambda: _statuses(m, sid) == ["cancelled"])
            assert not run.done()

    asyncio.run(body())


@pytest.mark.parametrize("same_id", [True, False], ids=["same call id", "new call id"])
def test_a_card_that_its_request_waits_for_ends_the_run_at_its_deadline(eager, same_id):
    m, sid, cli = eager, _session(eager, "claude"), WorkingCli()
    event = _bash("Run the tests")
    _insert(m, sid, "a-old", event.call_id if same_id else "earlier", event.tool, event.args, event.description)

    async def body():
        await _restart(m, sid)
        async with _working(m, sid, cli) as run:
            cli.says.put_nowait(event)
            await _until(lambda: m.runner.approval_events)
            assert "a-old" not in m.runner._recovery_unanswered[sid]  # so the watch never takes it for a leftover
            _time_is_over(m, "a-old")
            m.runner.approval_events["a-old"].set()
            await asyncio.wait([run], timeout=scaled(5))
            assert type(run.exception()).__name__ == "ApprovalExpired"
            card = m.db.sessions.get_approval("a-old")
            assert (card["status"], card["note"], cli.answers) == ("denied", EXPIRED, [])

    asyncio.run(body())


@pytest.mark.parametrize("card", ["new", "old"])
def test_a_card_counts_as_waited_for_from_the_moment_a_request_has_it(eager, monkeypatch, card):
    """Its request has a card, a new one or the one from before the restart, and has yet to begin its wait."""
    m, sid, cli = eager, _session(eager, "claude"), WorkingCli()
    _ask_a_person(m, monkeypatch)
    if card == "old":
        _open(m, sid, "a-old", OTHER)
    has_it = asyncio.Event()

    async def held_up(_sid):
        has_it.set()
        await asyncio.Event().wait()

    async def body():
        await _restart(m, sid)
        monkeypatch.setattr(m.runner, "_await_approval_status", held_up)
        async with _working(m, sid, cli):
            cli.says.put_nowait(OTHER)
            await asyncio.wait_for(has_it.wait(), scaled(30))
            [waiting] = m.db.sessions.pending_approvals(sid)
            _time_is_over(m, waiting["id"])
            await _until(lambda: not m.db.sessions.pending_approvals(sid))
            assert m.db.sessions.get_approval(waiting["id"])["note"] == EXPIRED
            await _until(lambda: m.runner._deadline_hit.get(sid) == "approval_expired")

    asyncio.run(body())


def test_a_card_counts_as_waited_for_until_the_cli_works(eager):
    """The run is held before its CLI starts (a slot, a usage limit): the CLI has not had the chance to ask."""
    m, sid = eager, _session(eager, "claude")
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid)
        _time_is_over(m, "a-old")
        run = asyncio.create_task(asyncio.sleep(30))
        # It ends the run at its first look, not at the next one 30 s later.
        await asyncio.wait_for(m.runner._watch_deadlines(sid, run, None), scaled(5))
        await asyncio.gather(run, return_exceptions=True)
        assert run.cancelled() and m.runner._deadline_hit.pop(sid) == "approval_expired"
        assert m.db.sessions.get_approval("a-old")["note"] == EXPIRED

    asyncio.run(body())


@pytest.mark.parametrize("make", [ClaudeSession, CodexSession])
def test_a_cli_tells_how_much_of_it_is_unread(tmp_path, make):
    async def body():
        cli = make(session_id="s", workspace=tmp_path, backend=BackendConfig(enabled=True, model="m"),
                   sandbox=SandboxConfig(), system_prompt="")
        assert not cli.unread
        cli._events.put_nowait("{}\n")
        assert cli.unread
        await cli.receive(timeout=1)
        assert not cli.unread
        if make is CodexSession:  # what came while it started
            cli._pending.append({"method": "thread/started"})
            assert cli.unread

    asyncio.run(body())


# --- the call comes back after its card was closed --------------------------------------------------------------

def _harness_tool(m: Manager, monkeypatch) -> PermissionRequest:
    monkeypatch.setattr(m.runner, "mcp_tool_schemas", lambda _sid: [{"function": {"name": "web_search"}}])
    return _claude(TOOL, {"query": "q"}, "r-2", "toolu-2")


@pytest.mark.parametrize("restart", [False, True], ids=["", "after another restart"])
@pytest.mark.parametrize("way", ["new call id", "same call id", "other words", "beside an open card",
                                 "beside an approved twin", "harness tool"])
def test_a_person_decides_a_call_that_comes_back_after_its_card_closed(eager, monkeypatch, way, restart):
    """The policy or the reviewer would allow each of these by itself, had there been no card."""
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    event = _harness_tool(m, monkeypatch) if way == "harness tool" else _bash("Try them" if way == "other words" else "Run the tests")
    first = _bash("Run the tests") if way == "other words" else event
    _insert(m, sid, "a-old", event.call_id if way == "same call id" else "earlier", first.tool, first.args,
            "its preview" if way == "harness tool" else first.description)
    if way.startswith("beside"):
        _open(m, sid, "a-open", OTHER)
    if way == "beside an approved twin":
        _open(m, sid, "a-twin", event)

    async def body():
        await _restart(m, sid)
        if way == "beside an approved twin":
            m.decide(sid, "a-twin", approve=True)
        await _close_at_deadline(m, sid, "a-old")
        if restart:
            waiting = m.db.sessions.pending_approvals(sid)
            await _restart_again(m, sid)
            m.db.sessions.update_session(sid, status="waiting_approval" if waiting else "running")
        before = _statuses(m, sid)
        task = await _ask(m, sid, cli, event, recovered=True)
        assert cli.answers == [] and _statuses(m, sid) == [*before, "pending"]
        new = m.db.sessions.approvals(sid)[-1]
        m.decide(sid, new["id"], approve=False)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers == [("r-2", "deny")]

    asyncio.run(body())


@pytest.mark.parametrize("tool", ["Bash", TOOL])
def test_a_closed_card_asks_for_a_person_once(eager, monkeypatch, tool):
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    event = _harness_tool(m, monkeypatch) if tool == TOOL else _bash("Run the tests")
    _insert(m, sid, "a-old", "earlier", event.tool, event.args, "its preview" if tool == TOOL else event.description)

    async def body():
        await _restart(m, sid)
        await _close_at_deadline(m, sid, "a-old")
        assert _kept(m, sid) == ["a-old"]
        task = await _ask(m, sid, cli, event, recovered=True)
        m.decide(sid, m.db.sessions.approvals(sid)[-1]["id"], approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert _kept(m, sid) == []
        again = _claude(event.tool, event.args if tool == TOOL else BASH, "r-3", "toolu-3")
        await _drop(await _ask(m, sid, cli, again, recovered=True))
        assert cli.answers == [("r-2", "allow"), ("r-3", "allow")]

    asyncio.run(body())


def test_a_request_that_is_being_decided_when_its_old_card_closes_still_gets_a_person(eager, monkeypatch):
    m, sid, cli = eager, _session(eager, "claude"), WorkingCli()
    checks, asked, go_on = m.runner.policy_checks, asyncio.Event(), asyncio.Event()
    decide = checks.decide
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def slow(*args):
        asked.set()
        await go_on.wait()
        return await decide(*args)

    async def body():
        await _restart(m, sid)
        monkeypatch.setattr(checks, "decide", slow)
        async with _working(m, sid, cli) as run:
            cli.says.put_nowait(_bash("Try the tests"))
            await asyncio.wait_for(asked.wait(), scaled(30))
            _time_is_over(m, "a-old")
            await _until(lambda: _statuses(m, sid) == ["cancelled"])
            go_on.set()
            await _until(lambda: m.runner.approval_events)
            assert cli.answers == [] and _statuses(m, sid) == ["cancelled", "pending"] and not run.done()

    asyncio.run(body())
