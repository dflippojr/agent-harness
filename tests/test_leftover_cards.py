"""An open card whose request does not come back after a restart, and a denial that nothing has asked about yet.

A card closes only when no request can match it any more: at once when it has the former form and its call was asked
again, and otherwise when the CLI's turn is over. Until then the model can make the same call again, so the card stays.
A denial holds until it has answered a request, through any number of restarts."""
from __future__ import annotations

import asyncio
import dataclasses

import pytest

from harness.backends.events import PermissionRequest, Result
from harness.config import BackendConfig
from harness.manager import Manager
from test_approval_asked_again import BASH, CALLS, ENV, _insert, _statuses, _store
from test_approval_asked_again import eager as eager  # the fixture
from test_claude_approval_card import _claude
from test_codex_approval_card import COMMAND, _command, _restart
from test_codex_approval_ids import FakeCli, _ask, _drop, _session
from test_daemon import make_cfg, wait_status
from test_phase8 import _claude_manager
from waits import scaled

OVER = "The turn is over, so nothing waits for this decision any more."
REFUSED = "Asked again and refused, with no new card."
UNKNOWN = {"newField": 1}  # a card cannot show it, so its request is declined


def _open(m: Manager, sid: str, aid: str, event: PermissionRequest) -> None:
    """A card in today's form, asked for `event` before the restart."""
    _insert(m, sid, aid, f"earlier-{aid}", event.tool, event.args, event.description)


async def _restart_again(m: Manager, sid: str) -> None:
    """One more restart: what the runner kept in memory is gone."""
    m.runner._recovery_unanswered.pop(sid)
    await _restart(m, sid)


def _closed(m: Manager, sid: str) -> list[dict]:
    return [e["data"] for e in m.db.sessions.events(sid) if e["type"] == "approval_decided"]


def _end_turn(m: Manager, sid: str) -> None:
    m.cfg.backends[m.runner._live(sid)["backend"]] = BackendConfig(enabled=True, model="m")
    m.runner._finish_cli_result(sid, Result(answer="done", turns=1, subtype="success"))


def _bash(description: str, request_id: str = "r-2") -> PermissionRequest:
    return _claude("Bash", {**BASH, "description": description}, request_id, f"toolu-{request_id}")


# --- a request that is declined before the policy sees it -------------------------------------------------------

def test_a_declined_request_closes_the_former_card_of_its_call(eager):
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    _insert(m, sid, "a-old", "earlier", "exec_command", COMMAND, "make test")

    async def body():
        await _restart(m, sid)
        await _ask(m, sid, cli, _command(2, **COMMAND, **ENV, **UNKNOWN), recovered=True)
        assert cli.answers == [(2, "deny")]
        [card] = m.db.sessions.approvals(sid)
        assert (card["status"], card["note"]) == ("cancelled", REFUSED)
        assert _closed(m, sid) == [{"id": "a-old", "status": "cancelled", "note": REFUSED}]
        assert m.db.sessions.get_session(sid)["status"] == "running"
        await _restart_again(m, sid)  # and through another restart, the call is still one for a person
        task = await _ask(m, sid, cli, _command(3, **COMMAND, **ENV), recovered=True)
        assert cli.answers == [(2, "deny")] and _statuses(m, sid) == ["cancelled", "pending"]
        await _drop(task)

    asyncio.run(body())


def _kept(m: Manager, sid: str) -> list[str]:
    return m.db.sessions.get_session(sid)["run"]["unanswered_approvals"]


async def _former_card_closed(m: Manager, sid: str, cli: FakeCli) -> None:
    """A restart leaves a card in the former form, and a declined request closes it."""
    _insert(m, sid, "a-old", "earlier", "exec_command", COMMAND, "make test")
    await _restart(m, sid)
    await _ask(m, sid, cli, _command(2, **COMMAND, **ENV, **UNKNOWN), recovered=True)
    assert cli.answers == [(2, "deny")] and _statuses(m, sid) == ["cancelled"] and _kept(m, sid) == ["a-old"]


def test_a_person_decides_the_call_when_the_server_stops_before_its_new_card_is_stored(eager, monkeypatch):
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    checks, asked = m.runner.policy_checks, asyncio.Event()
    decide = checks.decide

    async def never(*_args):
        asked.set()
        await asyncio.Event().wait()

    async def body():
        await _former_card_closed(m, sid, cli)
        monkeypatch.setattr(checks, "decide", never)
        event = _command(3, **COMMAND, **ENV)
        task = asyncio.create_task(m.runner._permission_request(sid, cli, event, recovered=True))
        await asyncio.wait_for(asked.wait(), scaled(30))
        await _drop(task)
        monkeypatch.setattr(checks, "decide", decide)
        await _restart_again(m, sid)
        task = await _ask(m, sid, cli, _command(4, **COMMAND, **ENV), recovered=True)
        assert cli.answers == [(2, "deny")] and _statuses(m, sid) == ["cancelled", "pending"]
        await _drop(task)

    asyncio.run(body())


def test_a_former_card_is_forgotten_once_its_new_card_is_stored(eager):
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()

    async def body():
        await _former_card_closed(m, sid, cli)
        task = await _ask(m, sid, cli, _command(3, **COMMAND, **ENV), recovered=True)
        new = m.db.sessions.approvals(sid)[-1]["id"]
        assert _kept(m, sid) == [new]
        m.decide(sid, new, approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers == [(2, "deny"), (3, "allow")] and _kept(m, sid) == []

    asyncio.run(body())


def test_a_former_card_is_forgotten_once_the_policy_refused_its_call(tmp_path):
    m = Manager(make_cfg(tmp_path, rules=[{"tool": "exec_command", "action": "deny", "reason": "read only"}]))
    sid, cli = _session(m, "codex"), FakeCli()

    async def body():
        await _former_card_closed(m, sid, cli)
        await _ask(m, sid, cli, _command(3, **COMMAND, **ENV), recovered=True)
        assert cli.answers == [(2, "deny"), (3, "deny")] and _kept(m, sid) == []

    try:
        asyncio.run(body())
    finally:
        m.db.close()


def test_a_declined_request_leaves_a_card_that_a_later_request_can_match(eager):
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    _open(m, sid, "a-old", _command(**COMMAND))

    async def body():
        await _restart(m, sid)
        await _ask(m, sid, cli, _command(2, **COMMAND, **UNKNOWN), recovered=True)
        assert cli.answers == [(2, "deny")] and _statuses(m, sid) == ["pending"]
        task = await _ask(m, sid, cli, _command(3, **COMMAND), recovered=True)
        assert _statuses(m, sid) == ["pending"]
        m.decide(sid, "a-old", approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers == [(2, "deny"), (3, "allow")]

    asyncio.run(body())


def test_a_declined_request_leaves_the_card_of_a_harness_tool(eager):
    """Its card is the tool's own preview, and a request matches it by its arguments."""
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    tool, args = "mcp__harness__write_file", {"path": "a", "content": "x"}
    _insert(m, sid, "a-old", "earlier", tool, args, "+x")

    async def body():
        await _restart(m, sid)
        await _ask(m, sid, cli, PermissionRequest(2, tool, args, "mcp_0", "why", decidable=False), recovered=True)
        assert cli.answers == [(2, "deny")] and _statuses(m, sid) == ["pending"]

    asyncio.run(body())


def test_a_declined_request_does_not_use_up_a_denial(eager):
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    _open(m, sid, "a-old", _command(**COMMAND))

    async def body():
        await _restart(m, sid, "denied")
        await _ask(m, sid, cli, _command(2, **COMMAND, **UNKNOWN), recovered=True)
        await _ask(m, sid, cli, _command(3, **COMMAND), recovered=True)
        assert cli.answers == [(2, "deny"), (3, "deny")] and _statuses(m, sid) == ["denied"]

    asyncio.run(body())


# --- a card that a later request can still match, until the turn is over ----------------------------------------

def _leftovers(m: Manager, name: str) -> tuple[str, PermissionRequest, PermissionRequest, str]:
    """The session, the request that comes back, a later one that matches the card left open, and that card."""
    if name == "another description":
        sid = _session(m, "claude")
        _open(m, sid, "a-0", _bash("Run the tests"))
        return sid, _bash("Try the tests"), _bash("Run the tests", "r-3"), "a-0"
    sid = _session(m, "codex")
    _open(m, sid, "a-0", _command(**COMMAND, reason="one"))
    if name == "two cards":
        _open(m, sid, "a-1", _command(**COMMAND, reason="two"))
        return sid, _command(2, **COMMAND, reason="three"), _command(3, **COMMAND, reason="two"), "a-1"
    return sid, _command(2, **COMMAND, reason="other"), _command(3, **COMMAND, reason="one"), "a-0"


LEFT = ["another reason", "two cards", "another description"]


async def _come_back(m: Manager, name: str, sid: str, cli: FakeCli, event: PermissionRequest) -> None:
    """The restart, and the request about the call: denied by the other of two cards, else approved on its own."""
    await _restart(m, sid)
    if name == "two cards":
        m.decide(sid, "a-0", approve=False)
        await _ask(m, sid, cli, event, recovered=True)
        assert cli.answers == [(event.request_id, "deny")]
        return
    task = await _ask(m, sid, cli, event, recovered=True)
    assert cli.answers == [] and _statuses(m, sid) == ["pending", "pending"]  # a person decides the new card
    m.decide(sid, m.db.sessions.approvals(sid)[-1]["id"], approve=True)
    await asyncio.wait_for(task, scaled(5))
    assert cli.answers == [(event.request_id, "allow")]


@pytest.mark.parametrize("name", LEFT)
def test_a_card_left_open_still_answers_a_later_request(eager, name):
    m, cli = eager, FakeCli()
    sid, event, later, left = _leftovers(m, name)

    async def body():
        await _come_back(m, name, sid, cli, event)
        assert m.db.sessions.get_approval(left)["status"] == "pending"
        task = await _ask(m, sid, cli, later, recovered=True)
        assert len(cli.answers) == 1 and len(m.db.sessions.approvals(sid)) == 2
        m.decide(sid, left, approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers[1:] == [(later.request_id, "allow")]

    asyncio.run(body())


@pytest.mark.parametrize("name", LEFT)
def test_a_card_left_open_is_closed_with_a_note_when_the_turn_is_over(eager, name):
    m, cli = eager, FakeCli()
    sid, event, _later, left = _leftovers(m, name)

    async def body():
        await _come_back(m, name, sid, cli, event)
        _end_turn(m, sid)
        card = m.db.sessions.get_approval(left)
        assert (card["status"], card["note"]) == ("cancelled", OVER)
        assert _closed(m, sid)[-1] == {"id": left, "status": "cancelled", "note": OVER}
        assert m.db.sessions.get_session(sid)["status"] == "done"

    asyncio.run(body())


def test_the_end_of_a_turn_changes_no_decided_card(eager):
    m, sid = eager, _session(eager, "claude")
    for status in ("approved", "denied"):
        _open(m, sid, f"a-{status}", _bash(status))
        m.db.sessions.decide_approval(f"a-{status}", status, "by a person")
    _end_turn(m, sid)
    assert [(c["status"], c["note"]) for c in m.db.sessions.approvals(sid)] == [
        ("approved", "by a person"), ("denied", "by a person")]
    assert _closed(m, sid) == []


# --- a Bash call's description ----------------------------------------------------------------------------------

@pytest.mark.parametrize("words", [("Run the tests", "Try the tests"), ("Run the tests", None), (None, "Try them")],
                         ids=["other", "none now", "none before"])
def test_a_denied_command_stays_denied_with_another_description(eager, words):
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    before, now = [_claude("Bash", {**BASH, **({"description": text} if text else {})}, "r-2", "toolu-2")
                   for text in words]
    _open(m, sid, "a-old", before)

    async def body():
        await _restart(m, sid, "denied")
        await _drop(await _ask(m, sid, cli, now, recovered=True))
        assert cli.answers == [("r-2", "deny")] and _statuses(m, sid) == ["denied"]

    asyncio.run(body())


def test_a_denial_answers_one_request_with_another_description(eager):
    """The next one is a new request, handled as any other, with no restart in between."""
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid, "denied")
        await _drop(await _ask(m, sid, cli, _bash("Try the tests"), recovered=True))
        assert cli.answers == [("r-2", "deny")]
        await _drop(await _ask(m, sid, cli, _bash("Try them again", "r-3"), recovered=True))
        assert cli.answers == [("r-2", "deny"), ("r-3", "allow")]

    asyncio.run(body())


def test_an_approval_does_not_answer_the_command_with_another_description(eager):
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid, "approved")
        task = await _ask(m, sid, cli, _bash("Try the tests"), recovered=True)
        assert cli.answers == [] and _statuses(m, sid) == ["approved", "pending"]
        await _drop(task)

    asyncio.run(body())


@pytest.mark.parametrize("more", [{"command": "make test2"}, {"timeout": 5}, {"run_in_background": True},
                                  {"description": ["Run the tests"]}], ids=lambda more: next(iter(more)))
def test_a_denial_is_for_the_same_command_and_options(eager, more):
    """Only a description that is a text is left out: anything else is an argument like the others."""
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid, "denied")
        args = {**BASH, "description": "Run the tests", **more}
        await _drop(await _ask(m, sid, cli, _claude("Bash", args, "r-2", "toolu-2"), recovered=True))
        assert cli.answers == [("r-2", "allow")]  # a new request, handled as any other

    asyncio.run(body())


# --- a denial through restarts ----------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [name for name in CALLS if name != "network"])  # each network request is its own
def test_a_denial_holds_through_more_restarts(eager, name):
    m, cli = eager, FakeCli()
    sid, event = _store(m, name)

    async def body():
        await _restart(m, sid, "denied")
        await _restart_again(m, sid)
        await _restart_again(m, sid)
        await _drop(await _ask(m, sid, cli, event, recovered=True))
        assert cli.answers == [(event.request_id, "deny")] and _statuses(m, sid) == ["denied"]

    asyncio.run(body())


@pytest.mark.parametrize("tool", ["Bash", "mcp__harness__web_search"])
@pytest.mark.parametrize("restarts", [1, 2])
def test_a_denial_holds_when_another_call_comes_first(eager, monkeypatch, tool, restarts):
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    monkeypatch.setattr(m.runner, "mcp_tool_schemas", lambda _sid: [{"function": {"name": "web_search"}}])
    args = {"command": "make test"} if tool == "Bash" else {"query": "q"}
    _open(m, sid, "a-old", _claude(tool, args))

    async def body():
        await _restart(m, sid, "denied")
        for _ in range(restarts - 1):
            await _restart_again(m, sid)
        await _ask(m, sid, cli, _claude("Bash", {"command": "ls"}, "r-2", "toolu-2"), recovered=True)
        await _drop(await _ask(m, sid, cli, _claude(tool, args, "r-3", "toolu-3"), recovered=True))
        assert cli.answers == [("r-2", "allow"), ("r-3", "deny")]

    asyncio.run(body())


def test_open_cards_of_a_harness_tool_are_not_replaced(eager, monkeypatch):
    """Two cards with the tool's own preview for equal calls: a request binds to neither, and says nothing about them."""
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    monkeypatch.setattr(m.runner, "mcp_tool_schemas", lambda _sid: [{"function": {"name": "web_search"}}])
    tool, args = "mcp__harness__web_search", {"query": "q"}
    for n in (1, 2):
        _insert(m, sid, f"a-{n}", f"earlier-{n}", tool, args, "its preview")

    async def body():
        await _restart(m, sid)
        await _drop(await _ask(m, sid, cli, _claude(tool, args, "r-2", "toolu-2"), recovered=True))
        assert _statuses(m, sid)[:2] == ["pending", "pending"] and _closed(m, sid) == []

    asyncio.run(body())


def test_a_used_approval_says_nothing_about_the_same_call_asked_again(eager):
    """The call ran on it, so the request is a new one, handled as any other."""
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    event = _bash("Run the tests")
    _insert(m, sid, "a-old", event.call_id, event.tool, event.args, event.description)
    m.db.sessions.decide_approval("a-old", "approved")
    assert m.db.sessions.use_approval(sid, "a-old")

    async def body():
        await _drop(await _ask(m, sid, cli, event))
        assert cli.answers == [("r-2", "allow")]

    asyncio.run(body())


def test_a_denial_that_answered_its_request_is_history_after_a_restart(eager):
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid, "denied")
        await _ask(m, sid, cli, _bash("Run the tests"), recovered=True)
        assert cli.answers == [("r-2", "deny")]
        await _restart_again(m, sid)
        assert m.runner._recovery_unanswered[sid] == set()

    asyncio.run(body())


@pytest.mark.parametrize("words", ["Run the tests", "Try the tests"], ids=["same words", "other words"])
def test_a_denial_that_the_cli_never_heard_is_kept(eager, words):
    """The server stops while it answers a request with the same description or another."""
    m, sid = eager, _session(eager, "claude")
    _open(m, sid, "a-old", _bash("Run the tests"))

    class Gone(FakeCli):
        async def respond_permission(self, *_args):
            raise ConnectionError("gone")

    async def body():
        await _restart(m, sid, "denied")
        with pytest.raises(ConnectionError):
            await _ask(m, sid, Gone(), _bash(words), recovered=True)
        await _restart_again(m, sid)
        cli = FakeCli()
        await _drop(await _ask(m, sid, cli, _bash(words, "r-3"), recovered=True))
        assert cli.answers == [("r-3", "deny")]

    asyncio.run(body())


@pytest.mark.parametrize("tool", ["Bash", "mcp__harness__web_search"])
def test_a_denial_of_a_new_card_that_the_cli_never_heard_is_kept(eager, monkeypatch, tool):
    """The card was asked in this run of the server, which stops after the denial and before its answer: that can take
    long, since the run waits for its backend slot first."""
    m, sid = eager, _session(eager, "claude")
    monkeypatch.setattr(m.runner, "mcp_tool_schemas", lambda _sid: [{"function": {"name": "web_search"}}])
    review = m.runner._review_ask

    async def by_a_person(*_args):
        return {"status": "pending", "smart": {}}

    class Gone(FakeCli):
        async def respond_permission(self, *_args):
            raise ConnectionError("gone")

    def asked(request_id: str) -> PermissionRequest:
        args = BASH if tool == "Bash" else {"query": "q"}
        return dataclasses.replace(_claude(tool, args, request_id, f"toolu-{request_id}"), always_asks=True)

    async def body():
        monkeypatch.setattr(m.runner, "_review_ask", by_a_person)  # the first request waits on a person
        task = await _ask(m, sid, Gone(), asked("r-1"))
        m.decide(sid, None, approve=False)
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(task, scaled(5))
        monkeypatch.setattr(m.runner, "_review_ask", review)
        await _restart(m, sid)
        cli = FakeCli()
        await _drop(await _ask(m, sid, cli, asked("r-2"), recovered=True))
        assert cli.answers == [("r-2", "deny")] and _statuses(m, sid) == ["denied"]

    asyncio.run(body())


@pytest.mark.parametrize("approve", [True, False])
def test_a_card_that_was_answered_is_kept_for_no_restart(eager, approve):
    m, sid, cli = eager, _session(eager, "claude"), FakeCli()
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid)
        task = await _ask(m, sid, cli, _bash("Run the tests"), recovered=True)
        assert m.db.sessions.get_session(sid)["run"]["unanswered_approvals"] == ["a-old"]
        m.decide(sid, "a-old", approve=approve)
        await asyncio.wait_for(task, scaled(5))
        assert m.db.sessions.get_session(sid)["run"]["unanswered_approvals"] == []

    asyncio.run(body())


def test_an_approval_that_was_not_used_is_asked_again_after_a_second_restart(eager):
    """Only denials are kept: nothing runs on an approval given two restarts ago."""
    m, sid = eager, _session(eager, "claude")
    _open(m, sid, "a-old", _bash("Run the tests"))

    async def body():
        await _restart(m, sid, "approved")
        await _restart_again(m, sid)
        assert m.runner._recovery_unanswered[sid] == set()

    asyncio.run(body())


def test_a_denied_command_does_not_run_after_two_restarts_of_the_server(tmp_path):
    async def body():
        m1, _, state = _claude_manager(tmp_path, "ask")
        await m1.start()
        sid = m1.create("run it", backend="claude")["id"]
        await wait_status(m1, sid, "waiting_approval")
        await m1.stop()
        m1.db.close()

        m2, _, _ = _claude_manager(tmp_path, "ask", state=state)  # stops again before its CLI has started
        await m2.runner.mark_recovered_place(m2.db.sessions.get_session(sid))
        m2.decide(sid, None, approve=False)
        m2.db.close()

        m3, _, _ = _claude_manager(tmp_path, "ask", state=state)
        await m3.start()
        try:
            for _ in range(500):  # it is parked until its CLI asks again
                s = m3.db.sessions.get_session(sid)
                if s["status"] == "done" or m3.db.sessions.pending_approvals(sid):
                    break
                await asyncio.sleep(0.02)
            assert (s["status"], s["answer"]) == ("done", "deny")
            assert _statuses(m3, sid) == ["denied"]
        finally:
            await m3.stop()
    asyncio.run(body())


def test_a_run_that_ends_after_a_restart_says_why_its_card_closed(tmp_path):
    async def body():
        m1, _, state = _claude_manager(tmp_path, "ask")
        await m1.start()
        sid = m1.create("run it", backend="claude")["id"]
        await wait_status(m1, sid, "waiting_approval")
        await m1.stop()
        m1.db.close()

        m2, _, _ = _claude_manager(tmp_path, "allow", state=state)  # its CLI asks for something else
        await m2.start()
        try:
            await wait_status(m2, sid, "done")
            [card] = m2.db.sessions.approvals(sid)
            assert (card["status"], card["note"]) == ("cancelled", OVER)
            assert _closed(m2, sid) == [{"id": card["id"], "status": "cancelled", "note": OVER}]
        finally:
            await m2.stop()
    asyncio.run(body())
