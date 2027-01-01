"""A cancel that is answered with `cancelled` stops the run, wherever the run is at that moment (#1369).

A run starts in two steps: its session is committed as `queued`, then a task works on it. A cancel can fall between the
two, or after the task was made and before its first step; a task that is cancelled then runs none of its code. Each
place that starts a run is held at these moments here, so no case depends on timing:

- a new session: recorded and given its task in one turn of the event loop, so only the second moment exists;
- a message to a finished session: both moments;
- a fork: both moments;
- a session that is taken up again after a start: both moments. Here the first one is long, as a look at each session
  comes before the tasks.

`Held` keeps the store's writer busy, so that a write which was asked for hasn't happened yet.
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import threading
from types import SimpleNamespace

import pytest

from harness import backend_state, cli_backends, cli_domains, member_keys, namespace_audit
from harness.accounts import AccountService
from harness.config import BackendConfig
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness.runner import ACTIVE, END_PENDING
from host_git import needs_host_git
from test_checkpoints import started
from test_daemon import events, make_cfg, wait_status
from test_end_and_restart_records import Cli, hosted, no_docker, works  # noqa: F401 - a fixture
from test_leftover_card_deadline import _until
from waits import scaled

KINDS = ["native", "hosted"]


class Model:
    """Answers every call, and keeps what it was asked. Also the factory of the hosted CLI, which it refuses to start."""

    def __init__(self):
        self.requests, self.clis, self.docker = [], [], []

    async def __call__(self, model, messages, tools, *_args, **_kwargs):
        self.requests.append([m["content"] for m in messages if m["role"] == "user"])
        return Completion(content="answered")

    def cli(self, **kwargs):
        self.clis.append(kwargs["session_id"])
        raise cli_backends.CliBackendError("no CLI here")

    def asked(self) -> int:
        return len(self.requests) + len(self.clis)


class Held:
    """The writer of session `sid`'s store, busy until `go_on`. `asked` has the writes that wait behind it."""

    def __init__(self, m, sid, monkeypatch):
        db, self.go, self.asked = m.db.for_session(sid), threading.Event(), []
        real = db._submit
        real(self.go.wait, scaled(30))

        def submit(*args, **kwargs):
            job = real(*args, **kwargs)
            self.asked.append(job)
            return job
        monkeypatch.setattr(db, "_submit", submit)

    async def until_asked(self, *tasks) -> None:
        while not self.asked and not any(task.done() for task in tasks):
            await asyncio.sleep(0)

    def go_on(self) -> None:
        self.go.set()


@pytest.fixture
def model(monkeypatch):
    model = Model()

    async def docker(cmd, **_kwargs):
        model.docker.append(cmd)
        return 0, "", ""
    monkeypatch.setattr(cli_backends, "run_cmd", docker)
    return model


def config(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.backends["codex"] = BackendConfig(enabled=True)
    return cfg


@contextlib.asynccontextmanager
async def server(cfg, model):
    m = Manager(cfg, chat=model)
    m.runner.codex_factory = model.cli
    await m.start(maintenance=False)
    try:
        yield m
    finally:
        await m.stop()


def recorded(m, monkeypatch, kind: str, status: str) -> str:
    """A session in the store with `status`, and nothing that works on it."""
    with monkeypatch.context() as patch:
        patch.setattr(m, "_spawn", lambda *args, **kwargs: None)
        sid = m.create("order two", backend="codex" if kind == "hosted" else "local")["id"]
    m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, status=status))
    return sid


def hold_the_first_step(m, monkeypatch) -> asyncio.Event:
    """Runs get their task, and none of their code runs. The event is set when a task is there."""
    there = asyncio.Event()

    async def run(sid, recovered=False):
        there.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(m.runner, "run", run)
    return there


async def over(m, sid) -> None:
    """Whatever works on the session has ended."""
    while task := m.tasks.get(sid):
        await asyncio.wait([task], timeout=scaled(30))
        assert task.done()
        await asyncio.sleep(0)


async def stays_cancelled(m, sid, answer, model, asked: int = 0) -> None:
    await over(m, sid)
    s = m.db.sessions.get_session(sid)
    assert (answer["status"], s["status"], s["stop_reason"]) == ("cancelled", "cancelled", "cancelled")
    assert model.asked() == asked
    said = [e["status"] for e in events(m, sid, "status")]
    assert said[-1] == "cancelled" and "running" not in said
    assert sid not in m.runner.user_cancelled and m.scheduler.holder is None


async def the_next_message_starts_a_run(m, sid, model, asked: int = 0) -> None:
    await m.send(sid, "don't order")
    s = await wait_status(m, sid, "done", "failed")
    assert model.asked() == asked + 1 and s["status"] == ("done" if model.requests else "failed")
    assert len(events(m, sid, "run_finished")) >= 1


async def after_a_restart(cfg, sid, model, asked: int = 0) -> None:
    async with server(cfg, model) as m:
        await over(m, sid)
        assert m.db.sessions.get_session(sid)["status"] == "cancelled" and model.asked() == asked
        await the_next_message_starts_a_run(m, sid, model, asked)


# --- before the run has a task ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_a_cancel_between_the_commit_of_a_message_and_its_run(tmp_path, monkeypatch, model, kind):
    cfg = config(tmp_path)

    async def body():
        async with server(cfg, model) as m:
            sid = recorded(m, monkeypatch, kind, "done")
            real, later = m.db.after_commit, []
            with monkeypatch.context() as patch:
                patch.setattr(m.db, "after_commit", lambda call: real(lambda: later.append(call)))
                await m.send(sid, "order three")
            assert m.db.sessions.get_session(sid)["status"] == "queued" and sid not in m.tasks
            with monkeypatch.context() as patch:
                held = Held(m, sid, patch)
                cancel = asyncio.create_task(m.cancel(sid))
                await held.until_asked(cancel)
                for call in later:              # what the commit of the message started: its run among it
                    call()
                while sid not in m.runner._unended:
                    await asyncio.sleep(0)
                held.go_on()
                answer = await cancel
            await stays_cancelled(m, sid, answer, model)
        await after_a_restart(cfg, sid, model)
    asyncio.run(body())


@needs_host_git
def test_a_cancel_between_the_commit_of_a_fork_and_its_run(tmp_path, monkeypatch, model):
    async def body():
        m, parent = await started(tmp_path)
        m.runner.chat = model
        real, recorded_, go_on = m._fork, asyncio.Event(), asyncio.Event()
        ids = []

        async def fork(*args):
            ids.append(await real(*args))
            recorded_.set()
            await go_on.wait()
            return ids[0]
        monkeypatch.setattr(m, "_fork", fork)
        forking = asyncio.create_task(m.fork(parent["id"], 1, "order three"))
        await recorded_.wait()
        with monkeypatch.context() as patch:
            held = Held(m, ids[0], patch)
            cancel = asyncio.create_task(m.cancel(ids[0]))
            await held.until_asked(cancel)
            go_on.set()
            while ids[0] not in m.runner._unended:
                await asyncio.sleep(0)
            held.go_on()
            answer = await cancel
        await forking
        await stays_cancelled(m, ids[0], answer, model)
        await the_next_message_starts_a_run(m, ids[0], model)
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("kind", KINDS)
def test_a_message_after_the_cancel_of_a_session_that_is_taken_up_has_one_run(tmp_path, monkeypatch, model, kind):
    """The start looks at each session first. One that is cancelled and used again meanwhile has its run already."""
    async def body():
        async with server(config(tmp_path), model) as m:
            sid = recorded(m, monkeypatch, kind, "queued")
            looks, go_on = asyncio.Event(), asyncio.Event()

            async def look(_s):
                looks.set()
                await go_on.wait()
            monkeypatch.setattr(m.runner, "mark_recovered_place", look)
            resuming = asyncio.create_task(m._resume_sessions())
            await looks.wait()
            answer = await m.cancel(sid)
            await stays_cancelled(m, sid, answer, model)
            with monkeypatch.context() as patch:
                hold_the_first_step(m, patch)
                await m.send(sid, "don't order")
                run = m.tasks[sid]
                go_on.set()
                await resuming
                assert m.tasks[sid] is run and not run.done()
                await m.cancel(sid)
    asyncio.run(body())


@pytest.mark.parametrize("kind", KINDS)
def test_a_session_that_is_cancelled_before_it_is_taken_up_is_not_run(tmp_path, monkeypatch, model, kind):
    cfg = config(tmp_path)

    async def body():
        async with server(cfg, model) as m:
            sid = recorded(m, monkeypatch, kind, "queued")
            looks, go_on = asyncio.Event(), asyncio.Event()

            async def look(_s):
                looks.set()
                await go_on.wait()
            monkeypatch.setattr(m.runner, "mark_recovered_place", look)
            resuming = asyncio.create_task(m._resume_sessions())
            await looks.wait()
            answer = await m.cancel(sid)
            go_on.set()
            await resuming
            await stays_cancelled(m, sid, answer, model)
        await after_a_restart(cfg, sid, model)
    asyncio.run(body())


# --- the run has a task that took no step yet -------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("starts", ["a new session", "a message", "a restart"])
def test_a_cancel_before_the_first_step_of_a_run(tmp_path, monkeypatch, model, kind, starts):
    cfg = config(tmp_path)

    async def body():
        async with server(cfg, model) as m:
            with monkeypatch.context() as patch:
                there = hold_the_first_step(m, patch)
                if starts == "a new session":
                    sid = m.create("order two", backend="codex" if kind == "hosted" else "local")["id"]
                elif starts == "a message":
                    sid = recorded(m, monkeypatch, kind, "done")
                    await m.send(sid, "order three")
                else:
                    sid = recorded(m, monkeypatch, kind, "running")
                    await m._resume_sessions()
                await there.wait()
                answer = await m.cancel(sid)
            await stays_cancelled(m, sid, answer, model)
        await after_a_restart(cfg, sid, model)
    asyncio.run(body())


@needs_host_git
def test_a_cancel_before_the_first_step_of_a_fork(tmp_path, monkeypatch, model):
    async def body():
        m, parent = await started(tmp_path)
        m.runner.chat = model
        with monkeypatch.context() as patch:
            there = hold_the_first_step(m, patch)
            sid = (await m.fork(parent["id"], 1, "order three"))["id"]
            await there.wait()
            answer = await m.cancel(sid)
        await stays_cancelled(m, sid, answer, model)
        await the_next_message_starts_a_run(m, sid, model)
        await m.stop()
    asyncio.run(body())


def test_a_cancel_in_the_same_turn_of_the_event_loop(tmp_path, model):
    """Nothing is held here: no step of the run can come between the two lines."""
    async def body():
        async with server(config(tmp_path), model) as m:
            sid = m.create("order two")["id"]
            await stays_cancelled(m, sid, await m.cancel(sid), model)
            await the_next_message_starts_a_run(m, sid, model)
    asyncio.run(body())


# --- the answer, and what comes after it ------------------------------------------------------------------------------

def test_the_answer_names_the_end_also_when_a_message_comes_before_it(tmp_path, monkeypatch, model):
    """The message is taken as soon as the run is over, which can be before the cancel is answered."""
    async def body():
        async with server(config(tmp_path), model) as m:
            sid = recorded(m, monkeypatch, "native", "running")
            real, sent = m._settled_thread, []

            async def settled(fn, *args, **kwargs):
                if fn is namespace_audit.record:        # the cancel's own last step
                    with monkeypatch.context() as patch:
                        jobs, submit = [], m.db.for_session(sid)._submit
                        patch.setattr(m.db.for_session(sid), "_submit", lambda *a, **k: jobs.append(submit(*a, **k)) or jobs[-1])
                        sent.append(asyncio.create_task(m.send(sid, "don't order")))
                        while not (jobs and jobs[0].done()):
                            await asyncio.sleep(0)
                return await real(fn, *args, **kwargs)
            monkeypatch.setattr(m, "_settled_thread", settled)
            answer = await m.cancel(sid)
            assert answer["status"] not in ACTIVE and answer["status"] == "cancelled"
            await sent[0]
            assert (await wait_status(m, sid, "done"))["answer"] == "answered" and model.asked() == 1
    asyncio.run(body())


@pytest.mark.parametrize("run", ["works", "has no task"])
def test_a_message_during_a_cancel_has_a_run_of_its_own(tmp_path, monkeypatch, model, run):
    """Also while the session is still active: the run that the message would join is the one that ends."""
    async def body():
        async with server(config(tmp_path), model) as m:
            works, cancelling, go_on = asyncio.Event(), asyncio.Event(), asyncio.Event()
            if run == "works":
                async def never(*_args, **_kwargs):
                    works.set()
                    await asyncio.Event().wait()
                with monkeypatch.context() as patch:
                    patch.setattr(m.runner, "chat", never)
                    sid = m.create("order two")["id"]
                    await asyncio.wait_for(works.wait(), scaled(30))
            else:
                sid = recorded(m, monkeypatch, "native", "queued")
            m.runner.chat, real = model, m.runner._record_cancel

            async def hold(sid):
                cancelling.set()
                await go_on.wait()
                await real(sid)
            monkeypatch.setattr(m.runner, "_record_cancel", hold)
            cancel = asyncio.create_task(m.cancel(sid))
            await cancelling.wait()
            looked, look = threading.Event(), m._refuse_ended
            monkeypatch.setattr(m, "_refuse_ended", lambda s: (looked.set(), look(s))[1])     # in the write of a message
            sending = asyncio.create_task(m.send(sid, "don't order"))
            await asyncio.to_thread(looked.wait, scaled(30))
            await m.db.for_session(sid).awrite(lambda: None)        # the message's write is over
            inbox = m.db.sessions.get_session(sid)["inbox"]
            go_on.set()
            assert inbox == []
            assert (await cancel)["status"] == "cancelled"
            await sending
            s = await wait_status(m, sid, "done")
            assert (s["answer"], s["inbox"]) == ("answered", []) and model.asked() == 1
    asyncio.run(body())


@pytest.mark.parametrize("status", ["cancelled", "waiting_app", "waiting_approval"])
def test_no_late_call_of_a_hosted_cli_replaces_cancelled(tmp_path, monkeypatch, model, status):
    """The CLI's calls come in requests of their own, so one can write while the cancel is being written. Each late write
    here is asked for after the cancel's, so it comes after it."""
    async def body():
        async with server(config(tmp_path), model) as m:
            sid = recorded(m, monkeypatch, "hosted", "running")
            s = m.db.sessions.get_session(sid)
            held = Held(m, sid, monkeypatch)

            async def call(_s, _call_id, _name, _args, on_wait, on_resume):
                on_wait()
                return "late"
            monkeypatch.setattr(m.runner, "app_tools", SimpleNamespace(
                names=lambda _s: {"order"}, call=call, cut_off=lambda _sid: False))
            cancel = asyncio.create_task(m.cancel(sid))
            await held.until_asked(cancel)
            held.go_on()
            if status == "waiting_app":
                assert await m.runner._dispatch_mcp(s, "c1", "order", {}) == "late"
            elif status == "waiting_approval":
                m.runner._persist_ask(sid, {"id": "late", "session_id": sid, "tool_call_id": "c1", "tool": "Bash",
                                            "args": {"command": "x"}, "reason": "", "detail": ""}, {})
            answer = await cancel
            await stays_cancelled(m, sid, answer, model)
    asyncio.run(body())


# --- more than one, and failures --------------------------------------------------------------------------------------

def test_two_cancels_at_once_are_both_answered(tmp_path, monkeypatch, model):
    async def body():
        async with server(config(tmp_path), model) as m:
            with monkeypatch.context() as patch:
                there = hold_the_first_step(m, patch)
                sid = m.create("order two")["id"]
                await there.wait()
                answers = await asyncio.gather(m.cancel(sid), m.cancel(sid))
            for answer in answers:
                await stays_cancelled(m, sid, answer, model)
            assert len(events(m, sid, "run_finished")) == 1
    asyncio.run(body())


def test_a_cancel_whose_client_goes_away_is_carried_out(tmp_path, monkeypatch, model):
    async def body():
        async with server(config(tmp_path), model) as m:
            with monkeypatch.context() as patch:
                there = hold_the_first_step(m, patch)
                sid = m.create("order two")["id"]
                await there.wait()
                request = asyncio.create_task(m.cancel(sid))
                await asyncio.sleep(0)
                request.cancel()
                await asyncio.wait([request], timeout=scaled(30))
            assert request.cancelled()
            await stays_cancelled(m, sid, {"status": "cancelled"}, model)
    asyncio.run(body())


def test_a_cancel_is_answered_when_a_later_step_of_the_end_fails(tmp_path, monkeypatch, model):
    """`cancelled` is committed by then. The next start ends the rest."""
    cfg = config(tmp_path)

    async def body():
        async with server(cfg, model) as m:
            sid = recorded(m, monkeypatch, "native", "queued")

            async def broken(_sid):
                raise OSError("made up")
            monkeypatch.setattr(m.runner, "save_branch", broken)
            await stays_cancelled(m, sid, await m.cancel(sid), model)
            assert END_PENDING in m.db.sessions.get_session(sid)["run"]
        async with server(cfg, model) as m:
            await over(m, sid)
            s = m.db.sessions.get_session(sid)
            assert s["status"] == "cancelled" and END_PENDING not in s["run"] and model.asked() == 0
    asyncio.run(body())


def test_a_cancel_that_can_not_be_written_is_no_success(tmp_path, monkeypatch, model):
    async def body():
        async with server(config(tmp_path), model) as m:
            sid = recorded(m, monkeypatch, "native", "queued")
            with monkeypatch.context() as patch:
                def no_room(*_args, **_kwargs):
                    raise OSError("made up")
                patch.setattr(m.runner, "_status_writer", lambda *_args: no_room)
                with pytest.raises(OSError, match="made up"):
                    await m.cancel(sid)
            assert m.db.sessions.get_session(sid)["status"] == "queued" and sid not in m.runner.user_cancelled
            await stays_cancelled(m, sid, await m.cancel(sid), model)
    asyncio.run(body())


def test_a_cancel_has_one_entry_in_the_audit_also_when_its_client_goes_away(tmp_path, monkeypatch, model):
    async def body():
        async with server(config(tmp_path), model) as m:
            sid = recorded(m, monkeypatch, "native", "queued")
            written = []
            monkeypatch.setattr(namespace_audit, "record", lambda _db, _s, _context, action, *, outcome="ok", **_more:
                                written.append((action, outcome)))
            held = Held(m, sid, monkeypatch)
            request = asyncio.create_task(m.cancel(sid))
            await held.until_asked(request)
            request.cancel()
            await asyncio.sleep(0)
            held.go_on()
            await asyncio.wait([request], timeout=scaled(30))
            assert request.cancelled() and m.db.sessions.get_session(sid)["status"] == "cancelled"
            assert written == [("session.cancel", "ok")]
            with pytest.raises(HarnessError):       # nothing is left to cancel
                await m.cancel(sid)
            assert written == [("session.cancel", "ok"), ("session.cancel", "failure")]
    asyncio.run(body())


# --- what an earlier process may have left ----------------------------------------------------------------------------

@pytest.mark.parametrize("ran_before", [True, False])
def test_a_cancel_looks_for_the_cli_of_an_earlier_run_only_if_there_was_one(tmp_path, monkeypatch, model, ran_before):
    """A message waits for its run, and the server starts anew. The run before may have left a CLI that could not be
    stopped, which only the session's end still looks for."""
    cfg = config(tmp_path)

    async def body():
        async with server(cfg, model) as m:
            if ran_before:
                sid = m.create("order two", backend="codex")["id"]
                await wait_status(m, sid, "failed")
                await over(m, sid)
                with monkeypatch.context() as patch:
                    patch.setattr(m, "_spawn", lambda *args, **kwargs: None)
                    await m.send(sid, "order three")
            else:
                sid = recorded(m, monkeypatch, "hosted", "queued")
        model.docker.clear()
        with monkeypatch.context() as patch:
            patch.setattr(Manager, "_spawn", lambda *args, **kwargs: None)
            async with server(cfg, model) as m:
                assert (await m.cancel(sid))["status"] == "cancelled"
                await over(m, sid)
        assert (f"harness-{sid}-codex" in [cmd[-1] for cmd in model.docker]) == ran_before
    asyncio.run(body())


# --- who waits for a run that ends -----------------------------------------------------------------------------------

WAITING = {"a message": lambda m, sid: m.send(sid, "order three"), "a rewind": lambda m, sid: m.rewind(sid, 1),
           "a review": lambda m, sid: m._review(sid, "merge"), "an erase": lambda m, sid: m._stop_run(sid)}


@pytest.mark.parametrize("who", [*WAITING, "a message during a cancel"])
def test_a_client_that_goes_away_leaves_the_end_of_the_run_alone(tmp_path, monkeypatch, model, who):
    """The run gives back the GPU last. A cancel of the one who waits for it must not reach it."""
    async def body():
        async with server(config(tmp_path), model) as m:
            ending, go_on, stop = asyncio.Event(), asyncio.Event(), m.runner._stop_cli

            async def hold(sid):
                ending.set()
                await go_on.wait()
                await stop(sid)
            monkeypatch.setattr(m.runner, "_stop_cli", hold)
            monkeypatch.setattr(m, "project_for_session", lambda _s: SimpleNamespace(repo="made up"))
            sid = m.create("order two")["id"]
            m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, branch="made-up"))
            run = m.tasks[sid]
            if who == "a message during a cancel":
                recorded_, cancelling, record = asyncio.Event(), asyncio.Event(), m.runner._record_cancel

                async def hold_the_record(sid):
                    cancelling.set()
                    await recorded_.wait()
                    await record(sid)
                monkeypatch.setattr(m.runner, "_record_cancel", hold_the_record)
                works = asyncio.Event()

                async def never(*_args, **_kwargs):
                    works.set()
                    await asyncio.Event().wait()
                monkeypatch.setattr(m.runner, "chat", never)
                await works.wait()
                cancel = asyncio.create_task(m.cancel(sid))
                await cancelling.wait()
                before = len(run._callbacks)
                client = asyncio.create_task(m.send(sid, "order three"))
                while len(run._callbacks) == before and not client.done():      # until it waits for the run
                    await asyncio.sleep(0)
                recorded_.set()
                await ending.wait()
            else:
                await ending.wait()
                before = len(run._callbacks)
                client = asyncio.create_task(WAITING[who](m, sid))
                while len(run._callbacks) == before and not client.done():
                    await asyncio.sleep(0)
            assert m.scheduler.holder == sid
            client.cancel()
            await asyncio.wait([client])
            assert client.cancelled()
            asked = run.cancelling()
            go_on.set()
            await asyncio.wait([run])
            assert asked == (who == "a message during a cancel") and m.scheduler.holder is None
            if who == "a message during a cancel":
                await cancel
            m.runner.chat = model
            await wait_status(m, m.create("another one")["id"], "done")
    asyncio.run(body())


# --- a stop that takes something away, and a message meanwhile --------------------------------------------------------

WHOSE = pytest.mark.parametrize("who", ["an end user", "a member"])


async def signed_in(m, monkeypatch, who: str) -> tuple:
    """A hosted session of an App's end user, or of a member with a key of their own, whose CLI works: its id, what takes
    the sign-in or the key away, and what makes one more session of that person. `m.taking` is set once the removal is done
    with the sessions, and it goes on with `m.taken`."""
    m.taking, m.taken = asyncio.Event(), asyncio.Event()

    async def take(*_args, **_kwargs):
        m.taking.set()
        await m.taken.wait()
    if who == "an end user":
        monkeypatch.setattr(backend_state, "_probe_subscription", lambda *_args, **_kwargs: True)
        monkeypatch.setattr(m.end_user_logins, "unlink", take)
        app = m.db.main.credentials.create_api_key("planner", "sessions", kind="app")[0]["id"]

        def create() -> str:
            return m.create("order two", backend="claude", app=m.db.credentials.get_api_key(app), end_user="dana")["id"]
        return create(), lambda: m.end_user_unlink(app, "dana", "claude"), create
    keys = {"claude": "made-up"}
    monkeypatch.setattr(m.member_keys, "open", lambda _user, backend: keys.get(backend, ""))
    monkeypatch.setattr(m.member_keys, "delete", lambda _user, backend, _ctx: keys.pop(backend))
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", take)
    m.cfg.allowed_logins = ["owner@example.com"]
    alice = AccountService(m).create("owner", "alice@example.com", "Alice")["user_id"]

    def create() -> str:
        sid = m.create("order two", backend="claude")["id"]
        m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, owner_id=alice,
                                                                         end_user=member_keys.end_user_id(alice)))
        return sid
    return create(), lambda: m.member_key_delete(alice, "claude"), create


@pytest.mark.parametrize("sent", ["while the run ends", "while the run ends, the audit is slow", "after the run"])
@WHOSE
def test_no_message_starts_a_run_while_its_sign_in_is_taken_away(tmp_path, monkeypatch, no_docker, who, sent):  # noqa: F811 - the fixture
    """Such a run would work with what is being removed, and the one who removes it would wait for the run's end. The
    message is refused and can be sent again."""
    async def body():
        clis = []

        def started(**_kwargs):
            clis.append(Cli())
            return clis[-1]
        async with hosted(tmp_path, Cli()) as m:
            m.runner.cli_factory = started
            sid, take_away, _ = await signed_in(m, monkeypatch, who)
            await _until(lambda: works(m, sid), 30)
            ends, go_on, record, settled = asyncio.Event(), asyncio.Event(), m.runner._record_cancel, m._settled_thread

            async def hold_the_record(sid):
                ends.set()
                await go_on.wait()
                await record(sid)
            monkeypatch.setattr(m.runner, "_record_cancel", hold_the_record)
            sends = []

            async def slow_audit(fn, *args, **kwargs):      # until the message has its answer
                if fn is namespace_audit.record and sent.endswith("slow"):
                    await asyncio.wait(sends, timeout=scaled(10))
                return await settled(fn, *args, **kwargs)
            monkeypatch.setattr(m, "_settled_thread", slow_audit)
            removal = asyncio.create_task(take_away())
            await asyncio.wait_for(ends.wait(), scaled(10))
            if sent != "after the run":
                sends.append(asyncio.create_task(m.send(sid, "order three")))
                await asyncio.sleep(0)
            go_on.set()
            await asyncio.wait_for(m.taking.wait(), scaled(10))
            if sent == "after the run":
                sends.append(asyncio.create_task(m.send(sid, "order three")))
            with pytest.raises(HarnessError, match="in progress; retry when it finishes") as refused:
                await asyncio.wait_for(sends[0], scaled(10))
            assert refused.value.status == 409
            assert m.db.sessions.get_session(sid)["status"] == "cancelled" and sid not in m.tasks and len(clis) == 1
            assert "order three" not in [e.get("content") for e in events(m, sid, "user_message")]
            m.taken.set()
            await asyncio.wait_for(removal, scaled(10))
            await m.send(sid, "order four")     # nothing holds the session any more
            await _until(lambda: len(clis) == 2 if who == "an end user" else
                         m.db.sessions.get_session(sid)["status"] == "failed", 30)
    asyncio.run(body())


@contextlib.asynccontextmanager
async def one_ends_by_itself(tmp_path, monkeypatch, who: str, ended):
    """A sign-in or key is taken away from a person with two sessions. While the first of them is being stopped, the other
    one ends by itself, and `ended(m, sid)` is called for it. The server, the removal, and what was stopped."""
    async with hosted(tmp_path, Cli()) as m:
        m.runner.cli_factory = lambda **_kwargs: Cli()
        working, take_away, create = await signed_in(m, monkeypatch, who)
        await _until(lambda: works(m, working), 30)
        await m.cancel(working)
        await over(m, working)
        with monkeypatch.context() as patch:
            patch.setattr(m, "_spawn", lambda *_args, **_kwargs: None)
            pair = {create(), create()}
        stopped, stop = [], m._stop_run

        async def meanwhile(sid):
            stopped.append(sid)
            if len(stopped) == 1:
                [other] = pair - {sid}
                m.db.for_session(other).write(lambda: m.db.sessions.update_session(other, status="done"))
                ended(m, other)
            await stop(sid)
        monkeypatch.setattr(m, "_stop_run", meanwhile)
        yield m, asyncio.create_task(take_away()), stopped


@WHOSE
def test_a_session_that_ended_and_is_under_review_does_not_hold_up_the_removal_of_a_key(tmp_path, monkeypatch, no_docker, who):  # noqa: F811 - the fixture
    """Its run is over, and the review neither ends the removal nor makes it wait."""
    async def body():
        def review(m, sid) -> None:
            m.operations[sid] = "review"
        async with one_ends_by_itself(tmp_path, monkeypatch, who, review) as (m, removal, stopped):
            m.taken.set()
            await asyncio.wait_for(removal, scaled(10))
            assert len(stopped) == 1 and m.taking.is_set()
    asyncio.run(body())


@WHOSE
def test_a_removal_waits_for_a_run_that_ended_by_itself_and_is_not_over(tmp_path, monkeypatch, no_docker, who):  # noqa: F811 - the fixture
    """Its status is final, but its CLI can still use what is being removed."""
    async def body():
        go_on, waited_for = asyncio.Event(), []

        def last_steps(m, sid) -> None:
            m._spawn_task(sid, go_on.wait())
            waited_for.append(m.tasks[sid])
        async with one_ends_by_itself(tmp_path, monkeypatch, who, last_steps) as (m, removal, _stopped):
            m.taken.set()
            await _until(lambda: m.taking.is_set() or (waited_for and len(waited_for[0]._callbacks or ()) > 1), 10)
            assert not m.taking.is_set() and not waited_for[0].done()
            go_on.set()
            await asyncio.wait_for(removal, scaled(10))
            assert m.taking.is_set() and not waited_for[0].cancelled()
    asyncio.run(body())


def test_a_run_that_fails_while_someone_waits_for_it_leaves_no_unread_error(tmp_path, model):
    """asyncio logs an error that nobody has read, once its task is gone."""
    async def body():
        logged = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: logged.append(context["message"]))
        async with server(config(tmp_path), model) as m:
            async def fails():
                raise RuntimeError("made up")

            async def never():
                await asyncio.Event().wait()
            m._spawn_task("s-1", fails())
            await m._run_over("s-1")
            m._spawn_task("s-2", never())
            await asyncio.sleep(0)
            m.tasks["s-2"].cancel()
            await m._run_over("s-2")        # a cancelled run is no error of the one who waits for it
            await asyncio.sleep(0)
            gc.collect()
            assert m.tasks == {} and logged == []
    asyncio.run(body())
