"""What is recorded at the end and at the restart of a session says what happened (#1376).

- A job's result is the one of its scheduled run, whatever the session is used for later.
- The status of a hosted session follows its open cards as soon as its CLI works again after a restart.
- A rerun on the same backend keeps the effort.
- The list of sessions and the session name the same failure.
- The answer given with `finish` is there when the server stops before the run has ended.

Each moment is held by a stand-in of the step at that moment, so no case depends on timing.
"""
from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from fastapi.testclient import TestClient

from harness import cli_backends, projects, runner
from harness.api import create_app
from harness.backends.events import PermissionRequest, RateLimits, Result
from harness.config import BackendConfig
from harness.llm import Completion, LLMError
from harness.manager import Manager
from harness_modules.jobs.routes import job_view
from test_backend_override import started
from test_daemon import call, events, make_cfg, wait_status
from test_late_message import Model, daemon, finish
from test_leftover_card_deadline import WorkingCli, _time_is_over, _until
from test_phase7 import add_job, jobs_cfg
from waits import scaled


# --- 1: the result of a scheduled job ---------------------------------------------------------------------------------

@contextlib.asynccontextmanager
async def after_a_scheduled_run(tmp_path, *later):
    """A server, its job, and the job's session after the scheduled run, which ended with `STATUS: OK`."""
    m = Manager(jobs_cfg(tmp_path), chat=Model(Completion(content="All fine.\nSTATUS: OK"), *later))
    await m.start(maintenance=False)
    try:
        job = add_job(m, name="checks")
        [sid] = m.jobs.tick(job["next_run_at"] + 1)
        assert (await wait_status(m, sid, "done"))["job_status"] == "ok"
        yield m, job, sid
    finally:
        await m.stop()


def built(m, sid: str) -> list[dict | None]:
    """The notification of each ended run of a session."""
    notes = m.modules.get("notifications").service
    return [notes.build(e) for e in m.db.sessions.events(sid) if e["type"] == "run_finished"]


def shown(m, job: dict) -> tuple:
    [run] = job_view(m, job)["recent"]
    return run["job_status"], run["status"], run["stop_reason"], run["answer"]


SCHEDULED = ("ok", "done", "final_message", "All fine.\nSTATUS: OK")


@pytest.mark.parametrize("answer", ["Since Monday.", "As I said.\nSTATUS: ATTENTION: the disk is full"],
                         ids=["no status line", "another status line"])
def test_a_later_answer_does_not_replace_the_result_of_the_job(tmp_path, answer):
    async def body():
        async with after_a_scheduled_run(tmp_path, Completion(content=answer)) as (m, job, sid):
            assert shown(m, job) == SCHEDULED
            for _ in range(2):      # the second one is a later run too
                await m.send(sid, "since when?")
                s = await wait_status(m, sid, "done")
                assert (s["job_status"], s["answer"]) == ("ok", answer)
                assert shown(m, job) == SCHEDULED
            first, *later = events(m, sid, "run_finished")
            assert (first["job_id"], first["job_status"]) == (job["id"], "ok") and len(later) == 2
            assert not any(key.startswith("job_") for e in later for key in e)
            scheduled, *notes = built(m, sid)
            assert scheduled["title"] == "OK: checks"
            assert [(n["title"], n["message"]) for n in notes] == [(f"Done: {s['title']}", " ".join(answer.split()))] * 2
    asyncio.run(body())


def test_a_later_run_that_fails_does_not_fail_the_job(tmp_path):
    async def fails():
        raise LLMError("made up")

    async def body():
        async with after_a_scheduled_run(tmp_path, fails) as (m, job, sid):
            await m.send(sid, "since when?")
            s = await wait_status(m, sid, "failed")
            assert s["job_status"] == "ok" and shown(m, job) == SCHEDULED
            assert built(m, sid)[-1]["title"] == f"Failed: {s['title']}"
    asyncio.run(body())


def test_a_scheduled_run_that_a_restart_interrupts_sets_the_result(tmp_path):
    """Also one that an earlier version of the server started: nothing marks it."""
    cfg = jobs_cfg(tmp_path)

    async def body():
        asked = asyncio.Event()

        async def never():
            asked.set()
            await asyncio.Event().wait()
        m = Manager(cfg, chat=Model(never))
        await m.start(maintenance=False)
        job = add_job(m)
        [sid] = m.jobs.tick(job["next_run_at"] + 1)
        await asyncio.wait_for(asked.wait(), scaled(30))
        await m.stop()
        m = Manager(cfg, chat=Model(Completion(content="STATUS: ATTENTION: the disk is full")))
        await m.start(maintenance=False)
        try:
            assert (await wait_status(m, sid, "done"))["job_status"] == "attention"
            [e] = events(m, sid, "run_finished")
            assert (e["job_id"], e["job_reason"]) == (job["id"], "the disk is full")
        finally:
            await m.stop()
    asyncio.run(body())


def test_a_message_during_the_scheduled_run_belongs_to_it(tmp_path):
    async def body():
        async def first():
            await m.send(sid, "look at the disk too")
            return Completion(content="All fine.\nSTATUS: OK")
        m = Manager(jobs_cfg(tmp_path), chat=Model(first, Completion(content="STATUS: ATTENTION: the disk is full")))
        await m.start(maintenance=False)
        try:
            job = add_job(m)
            [sid] = m.jobs.tick(job["next_run_at"] + 1)
            assert (await wait_status(m, sid, "done"))["job_status"] == "attention"
            [e] = events(m, sid, "run_finished")
            assert e["job_id"] == job["id"]
        finally:
            await m.stop()
    asyncio.run(body())


# --- 2: the status of a hosted session after a restart ----------------------------------------------------------------

COMMAND = {"command": "make test"}


def asks(request_id: str, **args) -> PermissionRequest:
    return PermissionRequest(request_id, "Bash", args or COMMAND, call_id=f"toolu-{request_id}")


class Cli(WorkingCli):
    """A CLI in this process. `at_start` is called while it starts."""
    backend_session_id, continue_followups = "theirs", False

    def __init__(self, *says, at_start=lambda: None):
        super().__init__()
        self.at_start, self.stopped = at_start, False
        for event in says:
            self.says.put_nowait(event)

    async def start(self) -> None:
        self.at_start()

    async def initialize(self, _prompt) -> None:
        """It has nothing to ask the server."""

    async def stop(self) -> None:
        self.stopped = True


@contextlib.asynccontextmanager
async def hosted(tmp_path, cli: Cli, before_the_cli=lambda m: None):
    """A server whose hosted sessions run `cli`. `before_the_cli` is called when a run is on its way to start it."""
    cfg = make_cfg(tmp_path, rules=[{"tool": "*", "action": "ask", "reason": "needs a person"}])
    cfg.backends["claude"] = BackendConfig(enabled=True, model="m")
    m = Manager(cfg)
    m.runner.cli_factory = lambda **_kwargs: cli
    gate = m.runner._memory_gate

    async def on_its_way(*args):
        before_the_cli(m)
        await gate(*args)
    m.runner._memory_gate = on_its_way
    await m.start(maintenance=False)
    try:
        yield m
    finally:
        await m.stop()
        m.db.close()


@pytest.fixture
def no_docker(monkeypatch):
    async def docker(_cmd, **_kwargs):
        return 0, "", ""
    monkeypatch.setattr(cli_backends, "run_cmd", docker)


async def stopped_with_open_cards(tmp_path, *requests: PermissionRequest) -> str:
    """A hosted session whose server stopped while cards for `requests` were open."""
    cli = Cli(*requests)
    async with hosted(tmp_path, cli) as m:
        sid = m.create("run it", backend="claude")["id"]
        await _until(lambda: m.runner.approval_events, 30)
        for event in requests[1:]:      # one is read at a time; a CLI with calls at once has several open
            m.db.sessions.insert_approval({"id": f"a-{event.request_id}", "session_id": sid, "tool": event.tool,
                                           "tool_call_id": event.call_id, "args": event.args, "reason": "", "detail": ""})
    return sid


def works(m, sid: str) -> bool:
    """The server reads what the CLI of the session says."""
    return sid in m.runner._read_clis


def clock_runs(m, sid: str) -> bool:
    return m.runner._clocks[sid].since is not None


@pytest.mark.parametrize("approve", [True, False], ids=["approved", "denied"])
@pytest.mark.parametrize("answered", ["before the CLI starts", "while the CLI starts", "while the CLI works"])
def test_a_session_whose_card_is_answered_after_a_restart_runs(tmp_path, no_docker, answered, approve):
    """The CLI doesn't ask for the call again."""
    async def body():
        sid = await stopped_with_open_cards(tmp_path, asks("r-1"))
        servers = []

        def answer(moment: str) -> None:
            if moment == answered:
                servers[0].decide(sid, None, approve=approve)

        def before_the_cli(m) -> None:
            servers.append(m)
            answer("before the CLI starts")
        cli = Cli(at_start=lambda: answer("while the CLI starts"))
        async with hosted(tmp_path, cli, before_the_cli) as m:
            await _until(lambda: works(m, sid), 30)
            answer("while the CLI works")
            assert m.db.sessions.pending_approvals(sid) == []
            assert m.db.sessions.get_session(sid)["status"] == "running" and clock_runs(m, sid)
            cli.says.put_nowait(Result(answer="done", turns=1, subtype="success"))
            await wait_status(m, sid, "done")
    asyncio.run(body())


def test_a_card_that_is_still_open_keeps_the_session_waiting(tmp_path, no_docker):
    """Until the last one is answered."""
    async def body():
        sid = await stopped_with_open_cards(tmp_path, asks("r-1"), asks("r-2", command="make lint"))
        cli = Cli()
        async with hosted(tmp_path, cli) as m:
            await _until(lambda: works(m, sid), 30)
            first, second = m.db.sessions.pending_approvals(sid)
            assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
            m.decide(sid, first["id"], approve=True)
            assert m.db.sessions.get_session(sid)["status"] == "waiting_approval" and not clock_runs(m, sid)
            m.decide(sid, second["id"], approve=True)
            assert m.db.sessions.get_session(sid)["status"] == "running" and clock_runs(m, sid)
    asyncio.run(body())


@pytest.mark.parametrize("approve", [True, False], ids=["approved", "denied"])
@pytest.mark.parametrize("answered", ["before the CLI starts", "while the CLI works"])
def test_an_answer_after_a_restart_still_holds_for_the_same_call(tmp_path, no_docker, answered, approve):
    """Nobody is asked twice, though the session no longer reads as waiting."""
    async def body():
        sid = await stopped_with_open_cards(tmp_path, asks("r-1"))

        def before_the_cli(m) -> None:
            if answered == "before the CLI starts":
                m.decide(sid, None, approve=approve)
        cli = Cli()
        async with hosted(tmp_path, cli, before_the_cli) as m:
            await _until(lambda: works(m, sid), 30)
            if answered == "while the CLI works":
                m.decide(sid, None, approve=approve)
            cli.says.put_nowait(asks("r-2"))
            await _until(lambda: cli.answers, 30)
            assert cli.answers == [("r-2", "allow" if approve else "deny")]
            assert len(m.db.sessions.approvals(sid)) == 1
            assert m.db.sessions.get_session(sid)["status"] == "running"
    asyncio.run(body())


@contextlib.asynccontextmanager
async def taken_up(tmp_path, *cards: PermissionRequest):
    """The server after a restart with open `cards`, once it reads the CLI again, and the ids of the cards."""
    sid = await stopped_with_open_cards(tmp_path, *cards)
    cli = Cli()
    async with hosted(tmp_path, cli) as m:
        await _until(lambda: works(m, sid), 30)
        yield m, sid, cli, [card["id"] for card in m.db.sessions.pending_approvals(sid)]


def waits_on_a_card(m, sid: str, event: PermissionRequest) -> str:
    """The open card that was made for this request and that it waits for."""
    return next((card["id"] for card in m.db.sessions.pending_approvals(sid)
                 if card["tool_call_id"] == event.call_id and card["id"] in m.runner.approval_events), "")


async def asked_for(m, sid: str, cli: Cli, event: PermissionRequest) -> str:
    """What the CLI gets for its request: `allow`, `deny`, or `a new card`, which a person then approves."""
    cli.says.put_nowait(event)
    await _until(lambda: dict(cli.answers).get(event.request_id) or waits_on_a_card(m, sid, event), 30)
    if card := waits_on_a_card(m, sid, event):
        m.decide(sid, card, approve=True)
        await _until(lambda: dict(cli.answers).get(event.request_id) == "allow", 30)
        return "a new card"
    return dict(cli.answers)[event.request_id]


def no_longer(m, command: str) -> None:
    """A rule denies this command from now on."""
    m.cfg.projects["scratch"].rules.append({"tool": "Bash", "args": {"command": f"^{command}$"}, "action": "deny",
                                            "reason": "not any more"})


OTHER = {
    "a card": (asks("r-2", command="make lint"), "a new card"),
    "allowed by the policy": (PermissionRequest("r-2", "Read", {"file_path": "/workspace/a"}, call_id="toolu-r-2"), "allow"),
    "denied by the policy": (asks("r-2", command="make deploy"), "deny"),
    "refused without a card": (PermissionRequest("r-2", "Bash", {"command": "x"}, call_id="toolu-r-2", decidable=False), "deny"),
}


@pytest.mark.parametrize("denied_by_now", [False, True], ids=["", "a rule denies it by now"])
@pytest.mark.parametrize("approved", ["before the other request", "after the other request"])
@pytest.mark.parametrize("other", OTHER)
def test_an_approval_from_before_ends_with_another_request(tmp_path, no_docker, other, approved, denied_by_now):
    """Once the CLI has asked for something that no left-over card is about, it is past the call that the restart cut off.
    The same call is a new one then: the policy is asked, and a person."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            no_longer(m, "make deploy")
            if approved == "before the other request":
                m.decide(sid, card, approve=True)
            event, answer = OTHER[other]
            assert await asked_for(m, sid, cli, event) == answer
            if approved == "after the other request":
                m.decide(sid, card, approve=True)
            if denied_by_now:
                no_longer(m, "make test")
            assert await asked_for(m, sid, cli, asks("r-3")) == ("deny" if denied_by_now else "a new card")
            assert m.db.sessions.get_approval(card)["used_at"] is None
            assert m.db.sessions.get_session(sid)["status"] == "running"
    asyncio.run(body())


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["as asked", "the other way round"])
def test_left_over_cards_that_are_asked_again_one_after_the_other_all_hold(tmp_path, no_docker, order):
    async def body():
        commands = [COMMAND, {"command": "make lint"}]
        async with taken_up(tmp_path, asks("r-1"), asks("r-2", **commands[1])) as (m, sid, cli, cards):
            for card in cards:
                m.decide(sid, card, approve=True)
            for n in order:
                assert await asked_for(m, sid, cli, asks(f"again-{n}", **commands[n])) == "allow"
            assert len(m.db.sessions.approvals(sid)) == 2
            assert await asked_for(m, sid, cli, asks("r-3")) == "a new card"      # each holds once
    asyncio.run(body())


def test_an_approval_from_before_holds_past_a_card_that_closed_at_its_deadline(tmp_path, no_docker):
    """The CLI has asked for nothing else."""
    async def body():
        async with taken_up(tmp_path, asks("r-1"), asks("r-2", command="make lint")) as (m, sid, cli, [card, late]):
            m.decide(sid, card, approve=True)
            _time_is_over(m, late)
            await _until(lambda: m.db.sessions.get_approval(late)["status"] == "cancelled", 30)
            assert m.db.sessions.get_session(sid)["status"] == "running"
            assert await asked_for(m, sid, cli, asks("r-3")) == "allow"
    asyncio.run(body())


def test_the_call_of_a_card_that_closed_at_its_deadline_is_another_request(tmp_path, no_docker):
    """No left-over card answers it, so the approval of the other one ends."""
    async def body():
        async with taken_up(tmp_path, asks("r-1"), asks("r-2", command="make lint")) as (m, sid, cli, [card, late]):
            m.decide(sid, card, approve=True)
            _time_is_over(m, late)
            await _until(lambda: m.db.sessions.get_approval(late)["status"] == "cancelled", 30)
            assert await asked_for(m, sid, cli, asks("r-3", command="make lint")) == "a new card"
            assert await asked_for(m, sid, cli, asks("r-4")) == "a new card"
    asyncio.run(body())


def test_a_left_over_card_that_is_still_open_is_taken_by_its_call_after_another_request(tmp_path, no_docker):
    """The person sees what the CLI waits for and decides it then, on the card that is there."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            assert await asked_for(m, sid, cli, OTHER["a card"][0]) == "a new card"
            cli.says.put_nowait(asks("r-3"))
            await _until(lambda: card in m.runner.approval_events, 30)
            m.decide(sid, card, approve=True)
            await _until(lambda: dict(cli.answers).get("r-3") == "allow", 30)
            assert len(m.db.sessions.approvals(sid)) == 2
    asyncio.run(body())


def test_a_denial_from_before_holds_past_another_request(tmp_path, no_docker):
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            m.decide(sid, card, approve=False)
            assert await asked_for(m, sid, cli, OTHER["a card"][0]) == "a new card"
            assert await asked_for(m, sid, cli, asks("r-3")) == "deny"
    asyncio.run(body())


@pytest.mark.parametrize("first", ["the left-over call", "the other call"])
def test_two_requests_at_the_same_time_after_a_restart(tmp_path, no_docker, first):
    """One is what the left-over card was for, the other isn't. Which of them comes first says whether the answer holds."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            m.decide(sid, card, approve=True)
            again, other = asks("again"), asks("other", command="make lint")
            events_ = [again, other] if first == "the left-over call" else [other, again]
            requests = [asyncio.create_task(m.runner._permission_request(sid, cli, event, recovered=True)) for event in events_]
            if first == "the left-over call":
                await _until(lambda: cli.answers and waits_on_a_card(m, sid, other), 30)
                assert cli.answers == [("again", "allow")] and m.db.sessions.get_approval(card)["used_at"]
            else:
                await _until(lambda: waits_on_a_card(m, sid, other) and waits_on_a_card(m, sid, again), 30)
                assert cli.answers == [] and m.db.sessions.get_approval(card)["used_at"] is None
            for waiting in m.db.sessions.pending_approvals(sid):
                m.decide(sid, waiting["id"], approve=True)
            await asyncio.gather(*requests)
            assert sorted(cli.answers) == [("again", "allow"), ("other", "allow")]
    asyncio.run(body())


@pytest.mark.parametrize("approved", ["before the second restart", "after the second restart"])
def test_an_approval_and_a_second_restart(tmp_path, no_docker, approved):
    """Another request came between the two restarts. A card still open then is left over from the second one too, whose
    CLI starts anew with that call. An approval that no call has used isn't kept over a restart."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            assert await asked_for(m, sid, cli, OTHER["a card"][0]) == "a new card"
            if approved == "before the second restart":
                m.decide(sid, card, approve=True)
        cli = Cli()
        async with hosted(tmp_path, cli) as m:
            await _until(lambda: works(m, sid), 30)
            if approved == "after the second restart":
                m.decide(sid, card, approve=True)
            assert await asked_for(m, sid, cli, asks("r-3")) == (
                "allow" if approved == "after the second restart" else "a new card")
    asyncio.run(body())


async def started_again(m, sid: str, cli: Cli, way: str, tmp_path, meanwhile=lambda: None) -> Cli:
    """The CLI comes to its usage limit, and this server starts it again: after the wait, or at once with the API key.
    `meanwhile` is called before that. The new CLI, once the server reads it."""
    again, gate, waited = Cli(), m.runner._memory_gate, []

    async def no_wait(*_args) -> None:
        waited.append(m.db.sessions.get_session(sid)["status"])

    async def on_its_way(*args) -> None:
        meanwhile()
        await gate(*args)
    m.runner._wait_for_limit, m.runner._memory_gate = no_wait, on_its_way
    m.runner.cli_factory = lambda **_kwargs: again
    if way == "with the API key":
        key = tmp_path / "made-up-key"
        key.write_text("made-up", encoding="utf-8")
        backend = m.cfg.backends["claude"]
        backend.auth, backend.api_key_file = "subscription_then_api_key", str(key)
    cli.says.put_nowait(RateLimits({"status": "rejected"}, limit_reached=True))
    await _until(lambda: m.runner._read_clis.get(sid) is again, 30)
    m.runner._memory_gate = gate
    assert cli.stopped and waited == (["waiting_limit"] if way == "after the wait" else [])
    assert m.db.sessions.get_session(sid)["run"]["billing_mode"] == ("api_key" if way == "with the API key" else "subscription")
    return again


LIMIT = pytest.mark.parametrize("way", ["after the wait", "with the API key"])


@pytest.mark.parametrize("denied_by_now", [False, True], ids=["", "a rule denies it by now"])
@pytest.mark.parametrize("approved", ["before the CLI starts again", "after it"])
@pytest.mark.parametrize("other", [False, True], ids=["nothing else", "another request before"])
@LIMIT
def test_an_approval_from_before_ends_with_a_usage_limit(tmp_path, no_docker, way, other, approved, denied_by_now):
    """A CLI that this server starts again after a limit is no CLI that the restart of the server cut off. The policy is
    asked about its call, and a person."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            if other:
                assert await asked_for(m, sid, cli, OTHER["a card"][0]) == "a new card"

            def approve(moment: str) -> None:
                if moment == approved:
                    m.decide(sid, card, approve=True)
            cli = await started_again(m, sid, cli, way, tmp_path, lambda: approve("before the CLI starts again"))
            approve("after it")
            if denied_by_now:
                no_longer(m, "make test")
            assert await asked_for(m, sid, cli, asks("r-3")) == ("deny" if denied_by_now else "a new card")
            assert m.db.sessions.get_approval(card)["used_at"] is None
            assert m.db.sessions.get_session(sid)["status"] == "running"
    asyncio.run(body())


def test_an_approval_does_not_hold_after_a_second_usage_limit_either(tmp_path, no_docker):
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            for _ in range(2):
                cli = await started_again(m, sid, cli, "after the wait", tmp_path)
            m.decide(sid, card, approve=True)
            assert await asked_for(m, sid, cli, asks("r-3")) == "a new card"
    asyncio.run(body())


@LIMIT
def test_an_approval_from_before_the_limit_does_not_hold_after_it(tmp_path, no_docker, way):
    """Given while the CLI worked, before its limit."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            m.decide(sid, card, approve=True)
            cli = await started_again(m, sid, cli, way, tmp_path)
            assert await asked_for(m, sid, cli, asks("r-3")) == "a new card"
    asyncio.run(body())


@LIMIT
def test_an_open_card_is_taken_by_its_call_after_a_usage_limit(tmp_path, no_docker, way):
    """The person decides it then, on the card that is there."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            cli = await started_again(m, sid, cli, way, tmp_path)
            assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
            cli.says.put_nowait(asks("r-3"))
            await _until(lambda: card in m.runner.approval_events, 30)
            m.decide(sid, card, approve=True)
            await _until(lambda: dict(cli.answers).get("r-3") == "allow", 30)
            assert len(m.db.sessions.approvals(sid)) == 1
    asyncio.run(body())


@pytest.mark.parametrize("denied", ["before the CLI starts again", "after it"])
@LIMIT
def test_a_denial_from_before_holds_past_a_usage_limit(tmp_path, no_docker, way, denied):
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            def deny(moment: str) -> None:
                if moment == denied:
                    m.decide(sid, card, approve=False)
            cli = await started_again(m, sid, cli, way, tmp_path, lambda: deny("before the CLI starts again"))
            deny("after it")
            assert await asked_for(m, sid, cli, asks("r-3")) == "deny"
            assert len(m.db.sessions.approvals(sid)) == 1
    asyncio.run(body())


def test_an_open_card_after_a_usage_limit_and_another_restart(tmp_path, no_docker):
    """The restart of the server is the newest start then, so the approval given after it holds."""
    async def body():
        async with taken_up(tmp_path, asks("r-1")) as (m, sid, cli, [card]):
            await started_again(m, sid, cli, "after the wait", tmp_path)
        cli = Cli()
        async with hosted(tmp_path, cli) as m:
            await _until(lambda: works(m, sid), 30)
            m.decide(sid, card, approve=True)
            assert await asked_for(m, sid, cli, asks("r-3")) == "allow"
    asyncio.run(body())


# --- 3: the effort of a rerun -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("asked, effort", [({}, "low"), ({"backend": "claude"}, "low"), ({"model": "claude-sonnet-5"}, "low"),
                                           ({"backend": "codex"}, "medium"),
                                           ({"backend": "local"}, "")],
                         ids=["same", "same by name", "another model", "another backend", "local"])
def test_a_rerun_keeps_the_effort_on_the_same_backend_only(tmp_path, asked, effort):
    """As a fork does."""
    async def body():
        m, s = await started(tmp_path)      # Claude's default is `high`, Codex's `medium`
        m.db.sessions.update_session(s["id"], backend="claude", model="claude-opus-5", effort="low")
        try:
            assert (m.rerun(s["id"], **asked)["effort"] or "") == effort
            await asyncio.gather(*m.tasks.values(), return_exceptions=True)
        finally:
            await m.stop()
    asyncio.run(body())


# --- 4: the failure in the list and in the session --------------------------------------------------------------------

AUTH = {"code": "provider_auth_required", "provider": "claude", "message": "internal_error: log in", "retryable": False}
LIMIT = {"code": "provider_rate_limited", "provider": "claude", "message": "wait", "retryable": True}


@pytest.mark.parametrize("status, stop_reason, run, code, retryable", [
    ("failed", "internal_error: log in", {"failure": AUTH}, "provider_auth_required", False),
    ("failed", "internal_error: log in", {"provider_failure": AUTH}, "provider_auth_required", False),
    ("failed", "internal_error: log in", {"failure": AUTH, "provider_failure": LIMIT}, "provider_auth_required", False),
    ("failed", "internal_error: log in", {"failure": None, "provider_failure": AUTH}, "provider_auth_required", False),
    ("failed", "internal_error: x", {}, "internal_error", True),
    ("waiting_limit", "", {"provider_failure": LIMIT}, "provider_rate_limited", True),
    ("done", "final_message", {}, None, None),
], ids=["failure", "provider failure", "both", "null", "none stored", "not failed", "no failure"])
@pytest.mark.parametrize("store", ["web", "app"])
def test_the_list_and_the_session_name_the_same_failure(tmp_path, monkeypatch, store, status, stop_reason, run, code,
                                                        retryable):
    m = Manager(make_cfg(tmp_path))
    monkeypatch.setattr(m, "_spawn", lambda *args, **kwargs: None)
    app, token = m.db.credentials.create_api_key("builder", "sessions", "app") if store == "app" else (None, "")
    with TestClient(create_app(m)) as client:
        sid = m.create("x", app=app)["id"]
        s = m.db.sessions.get_session(sid)
        m.db.for_session(sid).write(lambda: m.db.sessions.update_session(
            sid, status=status, stop_reason=stop_reason, run={**s["run"], **run}))
        path, headers = ("/sessions", {}) if app is None else ("/api/v1/sessions", {"Authorization": f"Bearer {token}"})
        one = client.get(f"{path}/{sid}", headers=headers).json()
        [listed] = [row for row in client.get(path, headers=headers).json() if row["id"] == sid]
        for view in (one, listed):
            failure = view["failure"] or {}
            assert (failure.get("code"), failure.get("retryable")) == (code, retryable)
        assert one["failure"] == listed["failure"]
        assert "context" not in listed and not listed.get("run")      # the list doesn't read whole sessions


@pytest.mark.parametrize("run", ["", "{broken", "[]", "null", '{"failure": "x", "scheduled_run": "y"}'])
def test_a_damaged_row_takes_no_other_out_of_the_lists(tmp_path, monkeypatch, run):
    """Nor itself: both lists show the rest of it."""
    m = Manager(make_cfg(tmp_path))
    monkeypatch.setattr(m, "_spawn", lambda *args, **kwargs: None)
    with TestClient(create_app(m)) as client:
        good, bad = m.create("x")["id"], m.create("y")["id"]
        sessions = m.db.sessions
        m.db.web.write(lambda: [sessions.update_session(sid, status="failed", stop_reason="internal_error: x", job_id="j",
                                                         answer="read", run={"failure": AUTH}) for sid in (good, bad)])
        m.db.web.write(lambda: m.db.web.conn.execute("UPDATE sessions SET run = ? WHERE id = ?", (run, bad)))
        listed = {row["id"]: row["failure"]["code"] for row in client.get("/sessions").json()}
        assert listed == {good: "provider_auth_required", bad: "internal_error"}
        rows = {row["id"]: (row["status"], row["stop_reason"], row["answer"]) for row in sessions.job_sessions("j")}
        assert rows == dict.fromkeys((good, bad), ("failed", "internal_error: x", "read"))


# --- 5: a stop inside `finish` ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("message", [False, True], ids=["nothing else", "a message waits"])
@pytest.mark.parametrize("held", ["before the calls after it are closed", "before the run ends"])
def test_the_answer_of_finish_survives_a_stop_before_the_run_ends(tmp_path, held, message):
    async def body():
        reply = finish("the answer", call("list_files", 0))
        reply.tool_calls.append(call("write_file", 10, path="late.txt", content="x"))
        model = Model(reply)
        async with daemon(tmp_path, model) as m:
            reached, step = asyncio.Event(), "_skip_rest" if held.startswith("before the calls") else "_join_checkpoint"
            real = getattr(m.runner, step)

            async def hold(sid, *args):
                if any(c.get("content") == "Task finished." for c in m.db.sessions.get_session(sid)["context"]):
                    reached.set()
                    await asyncio.Event().wait()
                return await real(sid, *args)
            setattr(m.runner, step, hold)
            sid = m.create("go")["id"]
            await asyncio.wait_for(reached.wait(), scaled(30))
            if message:
                await m.send(sid, "one more thing")
        again = Model(Completion(content="the second answer"))
        async with daemon(tmp_path, again) as m:
            s = await wait_status(m, sid, "done")
            results = {c["tool_call_id"]: c["content"] for c in s["context"] if c["role"] == "tool"}
            assert results[reply.tool_calls[-1]["id"]] == "Not run: the task was already finished."
            assert s["answer"] == ("the second answer" if message else "the answer")
            assert s["stop_reason"] == ("final_message" if message else "finished")
            assert len(again.requests) == message
            assert [e["answer"] for e in events(m, sid, "run_finished")] == [s["answer"]]
            assert "the answer" not in json.dumps({k: v for k, v in s["run"].items() if k != "trace"})
            await m.send(sid, "and now?")       # a later run ends with its own answer
            s = await wait_status(m, sid, "done")
            assert (s["answer"], s["stop_reason"]) == ("the second answer", "final_message")
    asyncio.run(body())


def test_a_cancel_inside_finish_keeps_the_kept_answer_out_of_the_record_of_the_run(tmp_path):
    """The answer was never given, so the event of the run's end doesn't hold it either."""
    async def body():
        async with daemon(tmp_path, Model(finish("the answer"))) as m:
            reached, join = asyncio.Event(), m.runner._join_checkpoint

            async def hold(sid):
                if "finish_answer" in m.db.sessions.get_session(sid)["run"] and not reached.is_set():
                    reached.set()
                    await asyncio.Event().wait()
                return await join(sid)
            m.runner._join_checkpoint = hold
            sid = m.create("go")["id"]
            await asyncio.wait_for(reached.wait(), scaled(30))
            assert (await m.cancel(sid))["status"] == "cancelled"
            [ended] = events(m, sid, "run_finished")
            assert (ended["status"], ended["answer"]) == ("cancelled", "") and "finish_answer" not in ended["run"]
            assert "finish_answer" not in m.db.sessions.get_session(sid)["run"]
    asyncio.run(body())


@pytest.mark.parametrize("trouble", ["the run can't start", "its time is over", "its access has ended"])
def test_the_answer_of_finish_needs_nothing_that_a_run_needs(tmp_path, monkeypatch, trouble):
    """After the stop only the end is left to do, so what would fail a run or end it early doesn't cost the answer. An App
    or a member without access gets no answer any more."""
    async def body():
        async with daemon(tmp_path, Model(finish("the answer"))) as m:
            reached = asyncio.Event()

            async def hold(_sid):
                reached.set()
                await asyncio.Event().wait()
            m.runner._join_checkpoint = hold
            sid = m.create("go")["id"]
            await asyncio.wait_for(reached.wait(), scaled(30))

        async def broken(*_args):
            raise projects.GitError("made up")
        if trouble == "the run can't start":
            monkeypatch.setattr(runner.Runner, "_prepare_repo", broken)
        elif trouble == "its time is over":
            monkeypatch.setattr(runner.Runner, "_time_left", lambda *_args: 0.0)
        else:
            monkeypatch.setattr(runner, "access_ended", lambda *_args: True)
        async with daemon(tmp_path, Model(LLMError("not asked"))) as m:
            s = await wait_status(m, sid, "done", "failed", "cancelled")
            assert (s["status"], s["stop_reason"], s["answer"]) == (
                ("cancelled", "cancelled", "") if trouble == "its access has ended" else ("done", "finished", "the answer"))
            [ended] = events(m, sid, "run_finished")
            assert ended["answer"] == s["answer"]
    asyncio.run(body())
