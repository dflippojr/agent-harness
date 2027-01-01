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

from harness import cli_backends
from harness.api import create_app
from harness.backends.events import PermissionRequest, Result
from harness.config import BackendConfig
from harness.llm import Completion, LLMError
from harness.manager import Manager
from harness_modules.jobs.routes import job_view
from test_backend_override import started
from test_daemon import call, events, make_cfg, wait_status
from test_late_message import Model, daemon, finish
from test_leftover_card_deadline import WorkingCli, _until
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
    asyncio.run(body())
