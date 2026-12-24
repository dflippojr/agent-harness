"""A message sent while a native run's last model call is in flight is answered (#1195).

`Manager.send` puts a message for an active run in the session's `inbox`, and the loop reads the inbox before each
model call. A run that ends has no next call, so the write that ends it with an answer looks at the inbox itself: a
message waiting there keeps the run going. Every other ending stays an ending; the message waits for the next one,
which puts both into the context in the order sent.

The orders of events covered: a message before, during and after the write that ends the run; two messages; a message
on the run's last turn; and a cancel with a message waiting, before the write and during it. The scripted model sends
the message from inside its own call, so no case depends on timing.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading

import pytest

from harness.config import BackendConfig
from harness.llm import Completion, LLMError
from harness.manager import Manager
from test_daemon import call, events, make_cfg, wait_status
from waits import scaled


class Model:
    """Answers call N with step N (the last one from then on). A step may be an async function that does something
    while the call is in flight and returns the reply."""

    def __init__(self, *steps):
        self.steps, self.requests = steps, []

    async def __call__(self, model, messages, tools, *_args, **_kwargs):
        self.requests.append([dict(m) for m in messages])
        step = self.steps[min(len(self.requests), len(self.steps)) - 1]
        return await step() if callable(step) else step


@contextlib.asynccontextmanager
async def daemon(tmp_path, chat=None, **settings):
    cfg = make_cfg(tmp_path)
    for name, value in settings.items():
        setattr(cfg, name, value)
    m = Manager(cfg, chat=chat)
    await m.start(maintenance=False)
    try:
        yield m
    finally:
        await m.stop()


def said(messages: list[dict]) -> list[tuple[str, str]]:
    """The conversation after the first prompt, without the system prompt."""
    turns = [(m["role"], m["content"]) for m in messages if m["role"] != "system"]
    return turns[1:]


def statuses(m: Manager, sid: str) -> list[str]:
    return [e["status"] for e in events(m, sid, "status")]


def ended_once(m: Manager, sid: str, answer: str, stop_reason: str) -> None:
    """One `done`, one `run_finished`, both with the last answer, and no `done` before the last model turn."""
    done = [e for e in events(m, sid, "status") if e["status"] == "done"]
    assert done == [{"status": "done", "stop_reason": stop_reason, "answer": answer}]
    assert [e["answer"] for e in events(m, sid, "run_finished")] == [answer]
    order = [(e["type"], e["data"].get("status")) for e in m.db.sessions.events(sid)]
    last_reply = max(i for i, (kind, _) in enumerate(order) if kind == "assistant")
    assert order.index(("status", "done")) > last_reply
    s = m.db.sessions.get_session(sid)
    assert (s["status"], s["answer"], s["stop_reason"], s["inbox"]) == ("done", answer, stop_reason, [])


def finish(answer: str, *before: dict) -> Completion:
    return Completion(tool_calls=[*before, call("finish", 9, answer=answer)])


# --- before the write: the run goes on --------------------------------------------------------------------------------

@pytest.mark.parametrize("late", [["and the second thing?"], ["and the second thing?", "and a third?"]],
                         ids=["one-message", "two-messages"])
def test_a_message_during_the_final_answer_is_answered_by_the_same_run(tmp_path, late):
    async def body():
        async def first():
            for content in late:
                await m.send(sid, content)
            return Completion(content="first answer")
        model = Model(first, Completion(content="last answer"))
        async with daemon(tmp_path, model) as m:
            sid = m.create("do the first thing")["id"]
            run_id = m.db.sessions.get_session(sid)["run"]["run_id"]
            s = await wait_status(m, sid, "done")
            assert len(model.requests) == 2, f"the message was never answered: inbox {s['inbox']}"
            assert said(model.requests[1]) == [("assistant", "first answer"), *(("user", c) for c in late)]
            assert s["run"]["run_id"] == run_id and s["run"]["turns"] == 2
            ended_once(m, sid, "last answer", "final_message")
    asyncio.run(body())


def test_a_message_during_each_answer_keeps_the_run_going_each_time(tmp_path):
    async def body():
        def answering(answer, late):
            async def step():
                await m.send(sid, late)
                return Completion(content=answer)
            return step
        model = Model(answering("one", "more"), answering("two", "and more"), Completion(content="three"))
        async with daemon(tmp_path, model) as m:
            sid = m.create("start")["id"]
            await wait_status(m, sid, "done")
            assert said(model.requests[-1]) == [("assistant", "one"), ("user", "more"),
                                                ("assistant", "two"), ("user", "and more")]
            ended_once(m, sid, "three", "final_message")
    asyncio.run(body())


@pytest.mark.parametrize("sent_during", ["the model call", "an earlier tool call", "the wait for the checkpoint"])
def test_a_message_before_finish_is_answered_by_the_same_run(tmp_path, sent_during):
    async def body():
        sent = []

        async def send_once():
            if not sent:
                sent.append(True)
                await m.send(sid, "one more thing")

        async def first():
            if sent_during == "the model call":
                await send_once()
            return finish("first answer", call("list_files", 0))
        model = Model(first, finish("last answer"))
        async with daemon(tmp_path, model) as m:
            execute, join = m.runner._execute, m.runner._join_checkpoint

            async def during_a_tool(*args, **kwargs):
                if sent_during == "an earlier tool call":
                    await send_once()
                return await execute(*args, **kwargs)

            async def during_the_wait(s_id):  # after `finish` has its result, before the write that ends the run
                finished = any(c.get("content") == "Task finished." for c in m.db.sessions.get_session(s_id)["context"])
                if sent_during == "the wait for the checkpoint" and finished:
                    await send_once()
                return await join(s_id)
            m.runner._execute, m.runner._join_checkpoint = during_a_tool, during_the_wait
            sid = m.create("do the first thing")["id"]
            s = await wait_status(m, sid, "done")
            assert sent
            assert len(model.requests) == 2, f"the message was never answered: inbox {s['inbox']}"
            assert said(model.requests[1])[-2:] == [("tool", "Task finished."), ("user", "one more thing")]
            ended_once(m, sid, "last answer", "finished")
    asyncio.run(body())


# --- during and after the write: a new run ----------------------------------------------------------------------------

@pytest.mark.parametrize("when", ["during the write", "after the write"])
def test_a_message_that_misses_the_ending_write_starts_a_new_run(tmp_path, when):
    async def body():
        model = Model(Completion(content="first answer"), Completion(content="second answer"))
        async with daemon(tmp_path, model) as m:
            loop, emit, sends, delivered = asyncio.get_running_loop(), m.bus.emit, [], threading.Event()

            def start_send() -> None:  # the send runs up to its own write, which queues behind the one in progress
                assert m.db.sessions.get_session(sid)["status"] == "running"  # it has not committed
                sends.append(asyncio.create_task(m.send(sid, "too late")))
                loop.call_soon(delivered.set)

            def during_the_write(s_id, type_, data, *args, **kwargs):  # on the writer thread, inside its transaction
                if when == "during the write" and type_ == "status" and data["status"] == "done" and not sends:
                    loop.call_soon_threadsafe(start_send)
                    assert delivered.wait(scaled(10))
                return emit(s_id, type_, data, *args, **kwargs)
            m.bus.emit = during_the_write
            sid = m.create("do the first thing")["id"]
            first_run = m.db.sessions.get_session(sid)["run"]["run_id"]
            if when == "after the write":
                await wait_status(m, sid, "done")
                sends.append(asyncio.create_task(m.send(sid, "too late")))
            async with asyncio.timeout(scaled(30)):
                while not sends:
                    await asyncio.sleep(0.01)
                await sends[0]
            s = await wait_status(m, sid, "done")
            assert s["run"]["run_id"] != first_run and s["run"]["turns"] == 1
            assert said(s["context"]) == [("assistant", "first answer"), ("user", "too late"),
                                          ("assistant", "second answer")]
            assert [e["answer"] for e in events(m, sid, "run_finished")] == ["first answer", "second answer"]
            assert (s["answer"], s["inbox"]) == ("second answer", [])
    asyncio.run(body())


# --- the other endings: the next message brings the waiting one along -------------------------------------------------

ENDINGS = {  # how the run ends with a message waiting: its final status and stop reason
    "budget_turns": ("done", "budget_turns"),
    "budget_time": ("done", "budget_time"),
    "empty_replies": ("done", "empty_replies"),
    "failure": ("failed", "model_error: the model went away"),
    "cancel": ("cancelled", "cancelled"),
}


@pytest.mark.parametrize("ending", sorted(ENDINGS))
def test_a_message_left_by_an_ended_run_comes_before_the_next_one(tmp_path, ending):
    async def body():
        stops = []

        async def last_call():
            if ending != "budget_turns":
                await m.send(sid, "left waiting")
            if ending == "failure":
                raise LLMError("the model went away")
            if ending == "cancel":
                stops.append(asyncio.create_task(m.cancel(sid)))
                await asyncio.Event().wait()
            if ending == "budget_time":
                m.runner._stop_on_deadline(sid, m.tasks[sid], "budget_time")
                await asyncio.Event().wait()
            return Completion() if ending == "empty_replies" else Completion(tool_calls=[call("list_files", 0)])
        before = [Completion(), Completion()] if ending == "empty_replies" else []
        model = Model(*before, last_call, Completion(content="answer to both"))
        async with daemon(tmp_path, model, max_turns=1 if ending == "budget_turns" else 20) as m:
            set_status = m.runner.aset_status

            async def out_of_turns(s_id, status, **fields):  # the loop looked at the inbox just before this
                if fields.get("stop_reason") == "budget_turns":
                    await m.send(s_id, "left waiting")
                await set_status(s_id, status, **fields)
            m.runner.aset_status = out_of_turns
            sid = m.create("do it")["id"]
            status, stop_reason = ENDINGS[ending]
            s = await wait_status(m, sid, "done", "failed", "cancelled")
            await asyncio.gather(*stops)
            assert (s["status"], s["stop_reason"]) == (status, stop_reason)
            assert s["inbox"] == ["left waiting"], "the ended run neither answers nor drops it"
            asked = len(model.requests)

            await m.send(sid, "the next one")
            s = await wait_status(m, sid, "done")
            assert len(model.requests) == asked + 1
            for messages in (model.requests[-1], s["context"]):
                users = [c for role, c in said(messages) if role == "user" and c in ("left waiting", "the next one")]
                assert users == ["left waiting", "the next one"]
            assert (s["answer"], s["inbox"]) == ("answer to both", [])
    asyncio.run(body())


@pytest.mark.parametrize("reply, stop_reason", [
    (Completion(content="the answer"), "final_message"), (finish("the answer"), "finished"),
], ids=["final-answer", "finish"])
def test_a_run_on_its_last_turn_keeps_its_answer_and_leaves_the_message(tmp_path, reply, stop_reason):
    """No turn is left to answer the message, so the run ends as it would have, with its answer."""
    async def body():
        async def last_turn():
            await m.send(sid, "left waiting")
            return reply
        model = Model(last_turn, Completion(content="answer to both"))
        async with daemon(tmp_path, model, max_turns=1) as m:
            sid = m.create("do it")["id"]
            s = await wait_status(m, sid, "done")
            assert (s["answer"], s["stop_reason"], s["inbox"]) == ("the answer", stop_reason, ["left waiting"])
            await m.send(sid, "the next one")
            s = await wait_status(m, sid, "done")
            assert said(model.requests[-1])[-2:] == [("user", "left waiting"), ("user", "the next one")]
            assert (s["answer"], s["inbox"]) == ("answer to both", [])
    asyncio.run(body())


def test_a_cancel_during_the_write_that_keeps_the_run_going_ends_it_cancelled(tmp_path):
    """The write has moved the message into the context, so the next message follows it there."""
    async def body():
        async def first():
            await m.send(sid, "one more thing")
            return Completion(content="first answer")
        model = Model(first, Completion(content="answer to both"))
        async with daemon(tmp_path, model) as m:
            loop, emit, cancels, cancelling = asyncio.get_running_loop(), m.bus.emit, [], threading.Event()

            def start_cancel() -> None:
                cancels.append(asyncio.create_task(m.cancel(sid)))
                loop.call_soon(cancelling.set)

            def during_the_write(s_id, type_, data, *args, **kwargs):
                if type_ == "assistant" and not cancels:
                    loop.call_soon_threadsafe(start_cancel)
                    assert cancelling.wait(scaled(10))
                return emit(s_id, type_, data, *args, **kwargs)
            m.bus.emit = during_the_write
            sid = m.create("do it")["id"]
            s = await wait_status(m, sid, "cancelled", "done")
            await asyncio.gather(*cancels)
            assert (s["status"], s["answer"], s["inbox"]) == ("cancelled", "", [])
            assert statuses(m, sid)[-1] == "cancelled" and "done" not in statuses(m, sid)
            assert len(model.requests) == 1

            await m.send(sid, "the next one")
            await wait_status(m, sid, "done")
            assert said(model.requests[-1]) == [("assistant", "first answer"), ("user", "one more thing"),
                                                ("user", "the next one")]
    asyncio.run(body())


def test_a_hosted_sessions_waiting_message_stays_in_its_inbox(tmp_path):
    """A hosted run sends the inbox to its CLI itself: moved into the context as well, a message would be there twice."""
    async def body():
        cfg = make_cfg(tmp_path)
        cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5")
        m = Manager(cfg)
        m._spawn = lambda *_args, **_kwargs: None  # no CLI starts
        try:
            sid = m.create("do it", backend="claude")["id"]
            m.db.sessions.update_session(sid, status="done", inbox=["left waiting"])
            s = await m.send(sid, "the next one")
            assert (s["status"], s["inbox"]) == ("queued", ["left waiting"])
            assert said(s["context"]) == [("user", "the next one")]
        finally:
            m.db.close()
    asyncio.run(body())
