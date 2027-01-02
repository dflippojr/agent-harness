"""A cancel (#1369) and the end of a run (#1376) beside what a sleeping Mac still owes (#1365).

When the Mac is back, a task of its own takes the late answer (`Manager._settle`). A message that comes meanwhile is queued,
and that task starts its run: one more place where a run starts, and where a cancel can come before its first step."""
from __future__ import annotations

import asyncio

import pytest

from harness.llm import Completion
from host_git import needs_host_git
from test_daemon import call, events
from test_phase4 import needs_bash
from test_sleeping_mac import WRITE, World, a_late_request_goes_on, kept_id, play, quick  # noqa: F401 - a fixture

pytestmark = [needs_bash, needs_host_git]

DONE = Completion(content="done")


def asked(w: World) -> list[str]:
    """From now on: the last message of the person, for each call of the model."""
    seen, real = [], w.m.runner.chat

    async def chat(model, messages, *args, **kwargs):
        seen.append([m["content"] for m in messages if m["role"] == "user"][-1])
        return await real(model, messages, *args, **kwargs)
    w.m.runner.chat = w.chat = chat
    return seen


@pytest.mark.parametrize("turns", [-1, 0, 1, 2, 3, 5, 8])
def test_a_cancel_as_the_late_answers_task_starts_the_run(tmp_path, turns):
    """That many turns of the event loop after the start; -1: asked for just before it."""
    async def body(w):
        sid = await a_late_request_goes_on(w, "save_branch")
        await w.soon(w.m.send(sid, "go on"))
        seen, spawn, cancels = asked(w), w.m._spawn, []

        async def cancel():
            for _ in range(turns):
                await asyncio.sleep(0)
            return await w.m.cancel(sid)

        def spawn_beside_a_cancel(sid, **kwargs):
            if turns < 0:
                cancels.append(asyncio.ensure_future(cancel()))
            spawn(sid, **kwargs)
            if turns >= 0:
                cancels.append(asyncio.ensure_future(cancel()))
        w.m._spawn = spawn_beside_a_cancel
        w.mac.go_on()
        await w.until(lambda: cancels)
        w.m._spawn = spawn
        assert (await w.soon(cancels[0]))["status"] == "cancelled"
        await w.until(lambda: sid not in w.m.tasks)
        assert w.status(sid) == "cancelled" and sid not in w.m.runner.user_cancelled
        await w.restart_the_server()
        await w.online()
        await w.until(lambda: not w.m.tasks)
        assert w.status(sid) == "cancelled" and "go on" not in seen and kept_id(w, sid) is None
        await w.soon(w.m.send(sid, "and now?"))
        await w.ended(sid)
        assert seen[-1] == "and now?"
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, DONE])


def test_a_message_during_the_cancel_does_not_wait_for_the_late_clone(tmp_path, monkeypatch):
    """The cancel gives the late clone to a new task before it is answered. A message that the cancel holds up hears of that
    only after the new task is there, and must not wait for it: the clone can take minutes."""
    async def body(w):
        sid = await a_late_request_goes_on(w, "prepare")
        await w.soon(w.m.send(sid, "go on"))
        db, taken, sent = w.m.db.for_session(sid), asyncio.Event(), []
        awrite, take, cancel_idle = db.awrite, w.m._take_late_answer, w.m.runner.cancel_idle

        async def heard_late(fn, *args, **kwargs):
            try:
                return await awrite(fn, *args, **kwargs)
            except Exception:
                await taken.wait()
                raise

        def take_late_answer(sid):
            take(sid)
            taken.set()

        async def as_a_message_comes(sid):
            sent.append(asyncio.ensure_future(w.m.send(sid, "more")))
            await asyncio.sleep(0)      # it has looked at the session, which is active still
            await cancel_idle(sid)
        monkeypatch.setattr(db, "awrite", heard_late)
        w.m._take_late_answer, w.m.runner.cancel_idle = take_late_answer, as_a_message_comes
        assert (await w.soon(w.m.cancel(sid)))["status"] == "cancelled"
        await w.soon(sent[0], 3)
        assert w.status(sid) == "queued" and w.mac.ops("prepare") == ["prepare"] and kept_id(w, sid)
        w.mac.go_on()
        await w.ended(sid)
        s = w.m.db.sessions.get_session(sid)
        assert [m["content"] for m in s["context"] if m["role"] == "user"] == ["work", "go on", "more"]
        assert len(events(w.m, sid, "workspace_ready")) == 1 and kept_id(w, sid) is None
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, DONE])


def test_the_answer_of_finish_needs_no_mac_after_a_restart(tmp_path):
    """Only the end of the run is left, so it ends while the Mac sleeps, and its branch is saved when the Mac is back."""
    async def body(w):
        reached, join = asyncio.Event(), w.m.runner._join_checkpoint

        async def hold(sid):
            if "finish_answer" in w.m.db.sessions.get_session(sid)["run"]:
                reached.set()
                await asyncio.Event().wait()
            await join(sid)
        w.m.runner._join_checkpoint = hold
        sid = w.start()
        await w.soon(reached.wait())
        w.mac.nap()
        await w.until(lambda: not w.m.hub.online("macbook"))
        seen = asked(w)
        await w.restart_the_server()
        s = await w.ended(sid)
        await w.until(lambda: sid not in w.m.tasks)
        assert (s["answer"], s["stop_reason"], seen) == ("the answer", "finished", [])
        assert kept_id(w, sid)["op"] == "save_branch"
        w.mac.wake()
        await w.until(lambda: kept_id(w, sid) is None and sid not in w.m.tasks)
        assert w.saved("new.py", sid) == "NEW = 1" and len(events(w.m, sid, "run_finished")) == 1
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, Completion(tool_calls=[call("finish", 1, answer="the answer")])])
