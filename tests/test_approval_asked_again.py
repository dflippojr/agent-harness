"""A hosted CLI asks again about a call that has a card already, and the new card reads differently.

A denial still holds. An open card in the former form is replaced by the new one, so the owner sees one, and a person
decides it."""
from __future__ import annotations

import asyncio
import time

import pytest

from harness.backends.codex import CodexTranslator
from harness.manager import Manager
from harness.smart_approvals import Review
from harness_modules.notifications.service import Notifier
from harness_modules.search.service import compact_transcript
from test_claude_approval_card import _claude
from test_codex_approval_card import COMMAND, FIELD, _change, _command, _elicitation, _file, _network, _restart
from test_codex_approval_ids import FakeCli, _ask, _drop, _permission, _session, manager  # noqa: F401 (a fixture)
from test_daemon import make_cfg
from waits import scaled

BASH = {"command": "make test"}
ENV = {"environmentId": "local"}  # every Codex command request names one
REPLACED = "Asked again on a new card."
# Per call: the backend, the approval as it was stored in the former form (tool, arguments, text), and the request that
# asks for the same call today.
CALLS = {
    "Claude command": ("claude", "Bash", BASH, "Run the tests",
                       lambda: _claude("Bash", BASH, "r-2", description="Run the tests")),
    "Codex command": ("codex", "exec_command", COMMAND, "make test", lambda: _command(2, **COMMAND, **ENV)),
    "Codex command with a reason": ("codex", "exec_command", COMMAND, f"{FIELD}Run the tests",
                                    lambda: _command(2, **COMMAND, **ENV, reason=f"{FIELD}Run the tests")),
    "Codex command with a reason like a card": (
        "codex", "exec_command", COMMAND, f"{FIELD}Command: make\n{FIELD}Folder: /workspace",
        lambda: _command(2, **COMMAND, **ENV)),
    "Claude command with words like a card": (
        "claude", "Bash", BASH, f"{FIELD}Tool: Bash\n{FIELD}Command: make", lambda: _claude("Bash", BASH, "r-2")),
    "command of its item": ("codex", "exec_command", COMMAND, "", lambda: _command(2, item=COMMAND, **ENV)),
    "Codex file change": ("codex", "apply_patch", {
        "file_paths": ["/etc/a"], "changes": [{"path": "/etc/a", "kind": "update", "diff_lines": 4}],
        "patch": "@@ -1 +1 @@\n-a\n+b\n"}, "", lambda: _file(_change("/etc/a"), request_id=2)),
    "MCP call": ("codex", "mcp__docs__rm", {"path": "/x"}, "Allow it?",
                 lambda: _elicitation(2, calls=(("rm", {"path": "/x"}),))),
    "network": ("codex", "exec_command",
                {"command": "", "cwd": "", "network": True, "host": "one.example", "protocol": "https"},
                "Network request: https one.example port unknown",
                lambda: _permission(CodexTranslator(), _network(2, **ENV))),
}


@pytest.fixture(params=["reviewer", "policy"])
def eager(request, tmp_path, monkeypatch):
    """A server where no person is needed for a new request: the smart reviewer approves it, or the policy allows it."""
    action = "ask" if request.param == "reviewer" else "allow"
    m = Manager(make_cfg(tmp_path, rules=[{"tool": "*", "action": action, "reason": "needs a person"}]))
    policy = m.runner.policy

    def with_docs(s):
        found = policy(s)
        found.mcp_servers = frozenset({"docs"})
        return found

    async def consider(*_args, **_kwargs):
        return "eligible", Review("approve", 0.99, "ok", [], mode="auto", provider="p", model="m")
    monkeypatch.setattr(m.runner, "policy", with_docs)
    monkeypatch.setattr(m.runner.smart, "consider", consider)
    monkeypatch.setattr(m.runner.smart, "should_auto_approve", lambda _review: True)
    yield m
    m.db.close()


def _store(m: Manager, name: str, same_id: bool = False) -> tuple[str, object]:
    """A session with the stored approval, and the event that asks about its call again."""
    backend, tool, args, detail, build = CALLS[name]
    sid, event = _session(m, backend), build()
    _insert(m, sid, "a-old", event.call_id if same_id else "earlier", tool, args, detail)
    return sid, event


def _insert(m: Manager, sid: str, aid: str, call_id: str, tool: str, args: dict, detail: str) -> None:
    m.db.sessions.insert_approval({"id": aid, "session_id": sid, "tool_call_id": call_id, "tool": tool, "args": args,
                                   "reason": "", "detail": detail})


def _statuses(m: Manager, sid: str) -> list[str]:
    return [card["status"] for card in m.db.sessions.approvals(sid)]


def test_a_new_request_needs_no_person_here(eager):
    """What the tests below rely on."""
    sid, cli = _session(eager, "claude"), FakeCli()
    asyncio.run(asyncio.wait_for(eager.runner._permission_request(sid, cli, _claude("Bash", BASH), True), scaled(5)))
    assert cli.answers == [("r-1", "allow")]


@pytest.mark.parametrize("same_id", [True, False], ids=["call id", "recovery"])
@pytest.mark.parametrize("name", CALLS)
def test_a_denied_call_stays_denied_when_its_card_reads_differently(eager, name, same_id):
    m, cli = eager, FakeCli()
    sid, event = _store(m, name, same_id)

    async def body():
        await _restart(m, sid, "denied")
        task = await _ask(m, sid, cli, event, recovered=True)
        if name == "network" and not same_id:  # another request for the host: the person decides that one too
            assert cli.answers == [] and _statuses(m, sid) == ["denied", "pending"]
        else:
            assert cli.answers == [(event.request_id, "deny")] and _statuses(m, sid) == ["denied"]
        await _drop(task)

    asyncio.run(body())


@pytest.mark.parametrize("same_id", [True, False], ids=["call id", "recovery"])
@pytest.mark.parametrize("name", CALLS)
def test_an_open_card_in_the_former_form_is_replaced_and_a_person_decides(eager, name, same_id):
    m, cli = eager, FakeCli()
    sid, event = _store(m, name, same_id)

    async def body():
        await _restart(m, sid)
        task = await _ask(m, sid, cli, event, recovered=True)
        assert cli.answers == []
        old, new = m.db.sessions.approvals(sid)
        assert (old["status"], old["note"], new["status"]) == ("cancelled", REPLACED, "pending")
        assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
        asked, closed = [e for e in m.db.sessions.events(sid) if e["type"].startswith("approval_")]
        assert (asked["type"], asked["data"]["id"]) == ("approval_requested", new["id"])
        assert (closed["type"], closed["data"]) == ("approval_decided",
                                                    {"id": "a-old", "status": "cancelled", "note": REPLACED})
        m.decide(sid, new["id"], approve=True)
        await asyncio.wait_for(task, scaled(5))
        assert cli.answers == [(event.request_id, "allow")]
        assert m.db.sessions.get_session(sid)["status"] == "running"  # so its clock goes on

    asyncio.run(body())


def test_a_replaced_card_does_not_end_the_run_when_its_time_is_over(eager):
    m, cli = eager, FakeCli()
    m.cfg.approval_timeout_seconds = 60
    sid, event = _store(m, "Claude command")

    async def body():
        await _restart(m, sid)
        task = await _ask(m, sid, cli, event, recovered=True)
        m.decide(sid, m.db.sessions.approvals(sid)[-1]["id"], approve=True)
        await asyncio.wait_for(task, scaled(5))
        with m.db.lock:
            m.db.conn.execute("UPDATE approvals SET created_at = ? WHERE id = 'a-old'", (time.time() - 61,))
        run = asyncio.create_task(asyncio.sleep(30))
        watch = asyncio.create_task(m.runner._watch_deadlines(sid, run, None))
        await asyncio.wait([run, watch], timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
        ended = run.done() or run.cancelling() or watch.done()
        await _drop(watch)
        await _drop(run)
        assert not ended

    asyncio.run(body())


@pytest.mark.parametrize("approve", [True, False])
def test_a_decision_on_the_former_card_while_the_new_one_is_made(eager, monkeypatch, approve):
    """A denial counts. An approval does not: a person has to see the new card."""
    m, cli = eager, FakeCli()
    sid, event = _store(m, "Claude command")
    decide = m.runner.policy_checks.decide

    async def slow(*args):
        m.db.sessions.decide_approval("a-old", "approved" if approve else "denied")
        return await decide(*args)
    monkeypatch.setattr(m.runner.policy_checks, "decide", slow)

    async def body():
        await _restart(m, sid)
        task = await _ask(m, sid, cli, event, recovered=True)
        if approve:
            assert cli.answers == [] and _statuses(m, sid) == ["approved", "pending"]
        else:
            assert cli.answers == [("r-2", "deny")] and _statuses(m, sid) == ["denied"]
        await _drop(task)

    asyncio.run(body())


def test_a_call_that_the_policy_refuses_leaves_no_open_card(tmp_path):
    m = Manager(make_cfg(tmp_path, rules=[{"tool": "Bash", "action": "deny", "reason": "read only"}]))
    cli = FakeCli()
    sid, event = _store(m, "Claude command")

    async def body():
        await _restart(m, sid)
        await _drop(await _ask(m, sid, cli, event, recovered=True))
        assert cli.answers == [("r-2", "deny")]
        [card] = m.db.sessions.approvals(sid)
        assert (card["status"], card["note"]) == ("cancelled", "Asked again and refused, with no new card.")
        assert m.db.sessions.get_session(sid)["status"] == "running"

    try:
        asyncio.run(body())
    finally:
        m.db.close()


def test_two_cards_for_the_same_call_are_both_replaced_and_a_person_decides_each_request(eager):
    m, cli = eager, FakeCli()
    sid, event = _store(m, "Claude command")
    _insert(m, sid, "a-two", "two", "Bash", BASH, "Look again")

    async def body():
        await _restart(m, sid)
        first = await _ask(m, sid, cli, event, recovered=True)
        assert _statuses(m, sid) == ["cancelled", "cancelled", "pending"]
        m.decide(sid, m.db.sessions.approvals(sid)[-1]["id"], approve=True)
        await asyncio.wait_for(first, scaled(5))
        assert cli.answers == [("r-2", "allow")]
        second = await _ask(m, sid, cli, _claude("Bash", BASH, "r-3", "toolu-9"), recovered=True)
        assert _statuses(m, sid)[-1] == "pending" and cli.answers == [("r-2", "allow")]
        await _drop(second)

    asyncio.run(body())


def test_a_card_that_a_later_request_can_still_match_stays_open(eager):
    """Two cards in today's form, and a request whose card reads like neither."""
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    for n, reason in enumerate(("one", "two")):
        event = _command(**COMMAND, reason=reason)
        _insert(m, sid, f"a-{n}", f"call_{n}", event.tool, event.args, event.description)

    async def body():
        await _restart(m, sid)
        other = await _ask(m, sid, cli, _command(2, **COMMAND, reason="three"), recovered=True)
        assert _statuses(m, sid) == ["pending"] * 3 and cli.answers == []
        same = await _ask(m, sid, cli, _command(3, **COMMAND, reason="two"), recovered=True)
        assert _statuses(m, sid) == ["pending"] * 3
        m.decide(sid, "a-1", approve=True)
        await asyncio.wait_for(same, scaled(5))
        assert cli.answers == [(3, "allow")]
        await _drop(other)

    asyncio.run(body())


@pytest.mark.parametrize("state", ["denied", "pending"])
def test_a_reason_that_reads_like_the_whole_card_changes_nothing_for_the_policy(eager, state):
    """The stored text is what today's card of the stored arguments would be, and the request names more."""
    m, sid, cli = eager, _session(eager, "codex"), FakeCli()
    _insert(m, sid, "a-old", "earlier", "exec_command", COMMAND, _command(**COMMAND).description)

    async def body():
        await _restart(m, sid, "denied" if state == "denied" else "")
        task = await _ask(m, sid, cli, _command(2, **COMMAND, **ENV), recovered=True)
        assert cli.answers == ([(2, "deny")] if state == "denied" else [])
        await _drop(task)

    asyncio.run(body())


@pytest.mark.parametrize("args", [{"command": "ls"}, {**BASH, "environment": "x"}, {**BASH, "from_item": ["command"]}])
def test_a_card_for_another_call_stays_open(eager, args):
    m, cli = eager, FakeCli()
    sid, _event = _store(m, "Claude command")

    async def body():
        await _restart(m, sid)
        await _drop(await _ask(m, sid, cli, _claude("Bash", args, "r-2"), recovered=True))
        assert _statuses(m, sid)[0] == "pending"
        assert cli.answers == [("r-2", "allow")]  # a new request, handled as any other

    asyncio.run(body())


@pytest.mark.parametrize("decided", ["approved", "denied"])
@pytest.mark.parametrize("same_item", [True, False])
def test_a_network_decision_answers_the_request_with_its_item_id(manager, decided, same_item):  # noqa: F811
    """Another request for the same host, port and protocol is asked on a card of its own."""
    m, sid, cli = manager, _session(manager, "codex"), FakeCli()
    first = _permission(CodexTranslator(), _network())
    item = first.call_id if same_item else first.call_id[:-1] + ("0" if first.call_id[-1] != "0" else "1")
    _insert(m, sid, "a-old", first.call_id, first.tool, first.args, first.description)

    async def body():
        await _restart(m, sid, decided)
        second = _permission(CodexTranslator(), _network(2, itemId=item))
        assert second.args == first.args and second.args["port"] == 443
        task = await _ask(m, sid, cli, second, recovered=True)
        assert cli.answers == ([(2, "allow" if decided == "approved" else "deny")] if same_item else [])
        await _drop(task)

    asyncio.run(body())


def test_a_replaced_card_is_not_told_as_a_persons_decision(eager):
    m = eager
    sid, _event = _store(m, "Claude command")
    data = {"id": "a-old", "status": "cancelled", "note": REPLACED}
    note = Notifier(m.cfg, m.db).build({"type": "approval_decided", "session_id": sid, "data": data})
    assert note is not None and note["title"].startswith("Closed: ") and "actions" not in note
    assert note["message"] == REPLACED
    m.runner.bus.emit(sid, "approval_decided", data)
    text = compact_transcript(m.db, sid)
    assert f"- approval closed: {REPLACED}" in text and "user cancelled" not in text
