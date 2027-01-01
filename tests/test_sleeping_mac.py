"""A Mac that falls asleep at the wrong moment holds up only its own session, and Cancel answers (#1365).

Five moments: the save of the branch at the end of a run, the first clone, the refresh before a follow-up, the card for a
file change, and the size check after a command. The Mac is made up (sleepy_mac.py)."""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from harness import runner as runner_mod
from harness.config import Project
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness_modules.runners import service as remote

from host_git import needs_host_git
from sleepy_mac import SleepyMac
from test_app_scope_toolkits import APP
from test_daemon import call, events, wait_status
from test_phase3 import make_repo, sh
from test_phase4 import executor, mac_cfg, needs_bash
from waits import scaled

pytestmark = [needs_bash, needs_host_git]

NOT_SAVED = "the macbook is offline, so the branch wasn't saved yet; review saves it when it's back"
# The Mac falls asleep before its work, after it, or before the request reaches it at all.
WHEN = pytest.mark.parametrize("when", ["before", "after", "unheard"])


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(remote, "ONLINE_SECONDS", scaled(0.8))
    monkeypatch.setattr(remote, "POLL_HOLD_SECONDS", 0.1)
    monkeypatch.setattr(remote, "REDELIVER_SECONDS", 0.3)
    monkeypatch.setattr(runner_mod, "TARGET_CHECK_SECONDS", 0.05, raising=False)


class Chat:
    """Step N of the session whose first message it is, for the Nth model call that its context shows."""

    def __init__(self, **steps):
        self.steps = steps

    async def __call__(self, model, messages, tools, on_delta=None, max_tokens=None, extra=None, timeout=0,
                       on_progress=None):
        first = next(m["content"] for m in messages if m["role"] == "user")
        steps = self.steps.get(first) or [Completion(content="ok")]
        return steps[min(sum(m["role"] == "assistant" for m in messages), len(steps) - 1)]


WRITE = Completion(tool_calls=[call("write_file", 0, path="new.py", content="NEW = 1\n")])
SHELL = Completion(tool_calls=[call("run_shell", 0, command="echo hi")])
AMEND = Completion(tool_calls=[call("run_shell", 1, command="echo MORE=2 >> new.py && git add -A && "
                                                           "git commit -q --amend -m amended")])

STEPS = {"write": [WRITE, Completion(content="done")], "shell": [SHELL, Completion(content="done")]}


class World:
    def __init__(self, tmp_path, chat):
        self.src = make_repo(tmp_path / "Projects" / "app")
        self.cfg, self.chat = mac_cfg(tmp_path, repo=str(self.src)), chat
        self.cfg.projects["asks"] = Project(name="asks", target="macbook", repo=str(self.src),
                                            rules=[{"tool": "write_file", "action": "ask", "reason": "test"}])
        self.tmp_path = tmp_path
        self.m = self.mac = None

    async def begin(self) -> World:
        self.m = Manager(self.cfg, chat=self.chat)
        self.mac = SleepyMac(self.m.hub, executor(self.tmp_path, [self.tmp_path / "Projects"])).start()
        await self.m.start(maintenance=False)
        await self.online()
        return self

    async def online(self) -> None:
        await self.until(lambda: self.m.hub.online("macbook"))

    async def restart_the_server(self) -> None:
        """As the Mac sleeps: an ordinary stop, and a new Server on the same data."""
        await self.soon(self.m.stop())
        self.m.db.close()
        self.m = Manager(self.cfg, chat=self.chat)
        self.mac.hub = self.m.hub
        await self.m.start(maintenance=False)

    async def until(self, holds, pause: float = 0.01) -> None:
        async with asyncio.timeout(scaled(15)):
            while not holds():
                await asyncio.sleep(pause)

    async def asleep(self) -> None:
        await asyncio.wait_for(self.mac.fell_asleep.wait(), scaled(15))

    @staticmethod
    async def soon(awaitable, seconds: float = 10):
        """What `awaitable` gives, or a failure: what hangs is not waited for (`wait_for` would, after its cancel)."""
        task = asyncio.ensure_future(awaitable)
        await asyncio.wait({task}, timeout=scaled(seconds))
        assert task.done(), "it did not return"
        return task.result()

    def status(self, sid: str) -> str:
        return self.m.db.sessions.get_session(sid)["status"]

    def start(self, prompt="work", project="mac", **options) -> str:
        return self.m.create(prompt, project=project, **options)["id"]

    async def ended(self, sid: str, status: str = "done") -> dict:
        s = await wait_status(self.m, sid, "done", "failed", "cancelled", timeout=20)
        assert s["status"] == status, s["stop_reason"]
        return s

    async def another_gets_the_gpu(self) -> None:
        """A local session that needs no Mac runs from start to end meanwhile."""
        await wait_status(self.m, self.start("other", project="scratch"), "done", timeout=10)

    def saved(self, path: str, sid: str) -> str:
        return sh(self.src, "show", f"agent/{sid}:{path}")

    def nothing_was_done_twice(self) -> None:
        assert len(set(self.mac.done)) == len(self.mac.done), self.mac.done


def play(tmp_path, body, **steps) -> None:
    async def whole():
        world = await World(tmp_path, Chat(**steps)).begin()
        try:
            await body(world)
        finally:
            world.mac.wake()
            world.mac.go_on()
            with contextlib.suppress(AssertionError):
                await world.soon(world.m.stop())
            await world.mac.stop()
    asyncio.run(whole())


async def waits_for_the_mac(w: World, sid: str) -> None:
    """The session says that it waits for its Mac, tells the person so, and others get the GPU."""
    await wait_status(w.m, sid, "waiting_target", timeout=10)
    assert w.m.scheduler.holder != sid
    assert events(w.m, sid, "target_waiting")[-1]["target"] == "macbook"
    await w.another_gets_the_gpu()
    assert w.status(sid) == "waiting_target"


# ---------------------------------------------------------------- 1. the save at the end of a run

async def asleep_in_the_save(w: World, when: str) -> str:
    w.mac.sleep_at("save_branch", when)
    sid = w.start()
    await w.asleep()
    return sid


@WHEN
def test_a_save_that_the_mac_sleeps_through_ends_with_a_message_and_frees_the_gpu(tmp_path, when):
    async def body(w):
        sid = await asleep_in_the_save(w, when)
        await w.another_gets_the_gpu()
        await w.ended(sid)
        assert [e["message"] for e in events(w.m, sid, "error")] == [NOT_SAVED]
        assert not events(w.m, sid, "branch_saved")
        with pytest.raises(HarnessError, match="nothing to cancel"):
            await w.soon(w.m.cancel(sid))
        await w.soon(w.m.stop())
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


@WHEN
@pytest.mark.parametrize("restart", [False, True], ids=["same-server", "restarted-server"])
def test_a_message_saves_the_branch_that_was_not_saved(tmp_path, when, restart):
    """Also when the agent then rewrites the commit that the Mac had saved without the Server hearing of it."""
    async def body(w):
        sid = await asleep_in_the_save(w, when)
        await w.ended(sid)
        if restart:
            await w.restart_the_server()
        await w.soon(w.m.send(sid, "go on"))    # as it still sleeps
        await wait_status(w.m, sid, "waiting_target", timeout=10)
        w.mac.wake()
        await w.ended(sid)
        assert [e["message"] for e in events(w.m, sid, "error")] == [NOT_SAVED]
        assert w.saved("new.py", sid) == "NEW = 1\nMORE=2"
        assert sh(w.src, "log", "--format=%s", f"main..agent/{sid}") == "amended"
        assert len(events(w.m, sid, "branch_saved")) == 2       # the one that was owed, and this run's own
        assert w.mac.ops("save_branch", "refresh_origin", "shell") == ["save_branch", "refresh_origin", "shell", "save_branch"]
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, Completion(content="done"), AMEND, Completion(content="done")])


@WHEN
def test_a_review_saves_the_branch_that_was_not_saved(tmp_path, when):
    async def body(w):
        sid = await asleep_in_the_save(w, when)
        await w.ended(sid)
        with pytest.raises(HarnessError) as asleep:
            await w.soon(w.m.review(sid, "merge"))
        assert asleep.value.status == 503
        assert not w.mac.ops("merge")
        w.mac.wake()
        await w.online()
        assert (await w.soon(w.m.review(sid, "merge")))["review"] == "merged"
        assert (w.src / "new.py").read_text() == "NEW = 1\n"
        assert len(events(w.m, sid, "branch_saved")) == 1
        assert w.mac.ops("save_branch", "merge") == ["save_branch", "merge"]
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


@pytest.mark.parametrize("when", ["before the save is asked for", "before", "after", "unheard"])
def test_the_branch_is_saved_by_itself_when_the_mac_is_back(tmp_path, when):
    async def body(w):
        if when.startswith("before the"):
            w.mac.hold("file")
            sid = w.start()
            await w.until(lambda: w.mac.ops("file"))
            real = w.m.runner.save_branch

            async def save_branch(sid):
                w.m.runner.save_branch = real
                w.mac.nap()
                await w.until(lambda: not w.m.hub.online("macbook"))
                await real(sid)
            w.m.runner.save_branch = save_branch
            w.mac.go_on()
        else:
            sid = await asleep_in_the_save(w, when)
        await w.ended(sid)
        assert [e["message"] for e in events(w.m, sid, "error")] == [NOT_SAVED]
        w.mac.wake()
        await w.until(lambda: events(w.m, sid, "branch_saved"))
        assert w.saved("new.py", sid) == "NEW = 1"
        await w.until(lambda: sid not in w.m.tasks)
        assert w.mac.ops("save_branch") == ["save_branch"]
        transcript = next((w.tmp_path / "data").rglob(f"{sid}.md")).read_text(encoding="utf-8")
        assert "saved yet" in transcript and transcript.index("saved yet") < transcript.rindex(f"agent/{sid}")
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


@pytest.mark.parametrize("ticks", range(0, 40, 4))
def test_a_message_as_the_mac_comes_back_starts_its_run(tmp_path, ticks):
    async def body(w):
        sid = await asleep_in_the_save(w, "after")
        await w.ended(sid)
        w.mac.wake()
        await w.until(lambda: w.m.hub.online("macbook"), pause=0)
        for _ in range(ticks):
            await asyncio.sleep(0)
        await w.soon(w.m.send(sid, "go on"))
        await w.ended(sid)
        assert w.m.db.sessions.get_session(sid)["context"][-2:] == [{"role": "user", "content": "go on"},
                                                                    {"role": "assistant", "content": "bye"}]
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, Completion(content="done"), Completion(content="bye")])


def test_a_message_that_found_the_late_answers_task_gets_its_run(tmp_path, monkeypatch):
    """It is written just before that task begins, and looks for a run just after: then the task starts it."""
    async def body(w):
        sid = await asleep_in_the_save(w, "after")
        await w.ended(sid)
        real = w.m.runner.settle

        async def settle(sid):
            await real(sid)
            s = w.m.db.sessions.get_session(sid)
            w.m.db.sessions.update_session(sid, context=[*s["context"], {"role": "user", "content": "go on"}],
                                           status="queued", run=runner_mod.new_run(carry=s["run"]), answer="")
        monkeypatch.setattr(w.m.runner, "settle", settle)
        w.mac.wake()
        await w.until(lambda: w.m.db.sessions.get_session(sid)["answer"] == "bye")
        await w.ended(sid)
    play(tmp_path, body, work=[WRITE, Completion(content="done"), Completion(content="bye")])


def test_cancel_ends_a_message_that_found_the_late_answers_task(tmp_path, monkeypatch):
    async def body(w):
        sid = await asleep_in_the_save(w, "after")
        await w.ended(sid)
        taking = asyncio.Event()

        async def settle(sid):
            w.m.db.sessions.update_session(sid, status="queued")
            taking.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(w.m.runner, "settle", settle)
        w.mac.wake()
        await asyncio.wait_for(taking.wait(), scaled(15))
        assert (await w.soon(w.m.cancel(sid)))["status"] == "cancelled"
        assert sid not in w.m.runner.user_cancelled
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


@pytest.mark.parametrize("action", ["merge", "discard"])
def test_a_review_that_comes_before_the_late_answer_waits_for_it(tmp_path, action):
    """It holds the session as the Mac comes back, so the answer isn't taken beside it."""
    async def body(w):
        sid = await asleep_in_the_save(w, "before")
        await w.ended(sid)
        w.m.hub.on_change = None
        w.mac.wake()
        await w.online()
        await w.soon(w.m.review(sid, action))
        assert w.mac.ops("save_branch", action) == ["save_branch", action]
        assert len(events(w.m, sid, "branch_saved")) == 1
        w.nothing_was_done_twice()
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


@WHEN
def test_a_session_cancelled_in_its_clone_goes_on_when_the_mac_has_forgotten_the_answer(tmp_path, when):
    async def body(w):
        sid = await asleep_in(w, "prepare", when)
        await w.soon(w.m.cancel(sid))
        w.mac.wake()
        await w.until(lambda: w.m.db.sessions.get_session(sid)["base_commit"])
        w.mac.forget()
        await w.soon(w.m.send(sid, "again"))
        await w.ended(sid)
        assert w.mac.ops("prepare") == ["prepare"]
    play(tmp_path, body)


def test_a_run_cancelled_in_its_fetch_asks_for_no_save_beside_it(tmp_path):
    """The Mac is back just as the run ends, and may still be at the fetch."""
    async def body(w):
        sid = await asleep_in(w, "refresh_origin", "before")
        await w.soon(w.m.cancel(sid))
        assert not events(w.m, sid, "error")
        w.mac.wake()
        await w.online()
        saves = w.mac.ops("save_branch")
        await w.soon(w.m.runner.save_branch(sid))
        assert w.mac.ops("save_branch") == saves and len(events(w.m, sid, "branch_saved")) == 1
        await w.soon(w.m.send(sid, "again"))
        await w.ended(sid)
        assert len(events(w.m, sid, "branch_saved")) == 2
    play(tmp_path, body)


def test_a_save_that_is_owed_holds_up_nothing_when_its_project_is_gone(tmp_path):
    async def body(w):
        sid = await asleep_in_the_save(w, "before")
        await w.ended(sid)
        del w.cfg.projects["mac"]
        w.mac.wake()
        await w.online()
        await w.soon(w.m.send(sid, "go on"))
        await w.ended(sid)
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


def test_a_discard_waits_for_the_save_so_no_branch_comes_back(tmp_path):
    async def body(w):
        sid = await asleep_in_the_save(w, "before")
        await w.ended(sid)
        w.mac.wake()
        await w.online()
        assert (await w.soon(w.m.review(sid, "discard")))["review"] == "discarded"
        assert sh(w.src, "branch", "--list", "agent/*") == ""
        assert w.mac.ops("save_branch", "discard") == ["save_branch", "discard"]
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


# ---------------------------------------------------------------- 2. and 3. the first clone, the refresh

async def asleep_in(w: World, op: str, when: str) -> str:
    """A session whose run waits for `op` of a Mac that sleeps."""
    if op == "prepare":
        w.mac.sleep_at(op, when)
        sid = w.start()
    else:
        sid = w.start()
        await w.ended(sid)
        w.mac.sleep_at(op, when)
        await w.soon(w.m.send(sid, "go on"))
    await w.asleep()
    return sid


SETUP = pytest.mark.parametrize("op", ["prepare", "refresh_origin"])


@SETUP
@WHEN
def test_a_setup_that_the_mac_sleeps_through_waits_for_it_and_goes_on(tmp_path, op, when):
    async def body(w):
        sid = await asleep_in(w, op, when)
        await waits_for_the_mac(w, sid)
        w.mac.wake()
        await w.ended(sid)
        assert events(w.m, sid, "target_online") and not events(w.m, sid, "error")
        assert w.mac.ops(op) == [op]
        states = [e["status"] for e in events(w.m, sid, "status")]
        assert states[states.index("waiting_target"):][:3] == ["waiting_target", "queued", "running"]
    play(tmp_path, body)


@SETUP
@WHEN
def test_cancel_returns_while_the_mac_sleeps_in_the_setup(tmp_path, op, when):
    async def body(w):
        sid = await asleep_in(w, op, when)
        s = await w.soon(w.m.cancel(sid))
        assert s["status"] == "cancelled" and sid not in w.m.tasks
        w.mac.wake()
        await w.online()
        if op == "prepare":     # the late answer: the clone is recorded
            await w.until(lambda: w.m.db.sessions.get_session(sid)["base_commit"] and sid not in w.m.tasks)
        await asyncio.sleep(0.5)        # and nothing else comes of it
        assert w.status(sid) == "cancelled" and sid not in w.m.tasks
        assert len(events(w.m, sid, "workspace_ready")) == 1 and not events(w.m, sid, "error")
        assert w.mac.ops(op) == ([] if (op, when) == ("refresh_origin", "unheard") else [op])
        w.nothing_was_done_twice()
    play(tmp_path, body)


@SETUP
@WHEN
@pytest.mark.parametrize("wake", ["first the message", "first the Mac"])
@pytest.mark.parametrize("restart", [False, True], ids=["same-server", "restarted-server"])
def test_a_message_after_a_cancel_goes_on_with_what_the_mac_had_begun(tmp_path, op, when, wake, restart):
    async def body(w):
        sid = await asleep_in(w, op, when)
        await w.soon(w.m.cancel(sid))
        if restart:
            await w.restart_the_server()
        if wake == "first the Mac":
            w.mac.wake()
            await w.online()
            if op == "prepare":
                await w.until(lambda: w.m.db.sessions.get_session(sid)["base_commit"])
        await w.soon(w.m.send(sid, "again"))
        if wake != "first the Mac":
            await wait_status(w.m, sid, "waiting_target", timeout=10)
            w.mac.wake()
        s = await w.ended(sid)
        assert s["base_commit"] and not events(w.m, sid, "error")      # also no word of a branch that wasn't saved
        assert "{base_branch}" not in s["context"][0]["content"]
        assert [m["content"] for m in s["context"] if m["role"] == "user"][-1] == "again"
        # The same clone. A fetch is made again once the old one is over: what it brought can be hours old by now.
        assert w.mac.ops(op) == ([op] if op == "prepare" else [op, op])
        assert len(events(w.m, sid, "workspace_ready")) == 1
        w.nothing_was_done_twice()
    play(tmp_path, body)


@SETUP
@WHEN
def test_a_stop_of_the_server_returns_and_the_next_start_goes_on(tmp_path, op, when):
    async def body(w):
        sid = await asleep_in(w, op, when)
        await w.restart_the_server()
        await wait_status(w.m, sid, "waiting_target", timeout=10)
        w.mac.wake()
        await w.ended(sid)
        assert not events(w.m, sid, "error")
        assert w.mac.ops("prepare") == ["prepare"]
        w.nothing_was_done_twice()
    play(tmp_path, body)


def test_a_late_failure_of_the_clone_is_not_the_next_runs_failure(tmp_path):
    async def body(w):
        sid = await asleep_in(w, "prepare", "before")
        await w.soon(w.m.cancel(sid))
        away = w.src.rename(w.src.with_name("away"))
        w.mac.wake()
        await w.online()
        await w.until(lambda: runner_mod.TARGET_REQUEST not in w.m.db.sessions.get_session(sid)["run"])     # it failed
        away.rename(w.src)
        await w.soon(w.m.send(sid, "again"))
        await w.ended(sid)
        assert w.mac.ops("prepare") == ["prepare", "prepare"]
        w.nothing_was_done_twice()
    play(tmp_path, body)


def test_a_clone_that_takes_too_long_is_not_begun_a_second_time(tmp_path, monkeypatch):
    async def body(w):
        real = w.m.hub.call
        w.mac.hold("prepare")
        with monkeypatch.context() as patch:
            patch.setattr(w.m.hub, "call", lambda *args, **kwargs: real(*args, **{**kwargs, "timeout": 0.1}))
            sid = w.start()
            s = await w.ended(sid, "failed")
            assert "didn't answer prepare" in s["stop_reason"]
            await w.soon(w.m.send(sid, "again"))
            await w.ended(sid, "failed")
        w.mac.go_on()
        await w.soon(w.m.send(sid, "again"))
        await w.ended(sid)
        assert w.mac.ops("prepare") == ["prepare"]
    play(tmp_path, body)


def test_cancel_still_waits_for_a_clone_on_a_mac_that_is_online(tmp_path):
    async def body(w):
        w.mac.hold("prepare")
        sid = w.start()
        await w.until(lambda: w.mac.ops("prepare"))
        cancel = asyncio.ensure_future(w.m.cancel(sid))
        await asyncio.wait({cancel}, timeout=3 * remote.ONLINE_SECONDS)
        assert not cancel.done()
        w.mac.go_on()
        s = await w.soon(cancel)
        assert s["status"] == "cancelled" and s["base_commit"]      # recorded, so a discard or a cleanup finds it (#203)
        assert events(w.m, sid, "workspace_ready") and not events(w.m, sid, "target_waiting")
    play(tmp_path, body)


@WHEN
def test_an_app_session_erased_meanwhile_stays_gone_and_its_clone_goes_once_the_mac_is_awake(tmp_path, when):
    async def body(w):
        sid = await asleep_in_an_apps_clone(w, when)
        await w.soon(w.m.cancel(sid))
        w.mac.wake()
        folder = w.tmp_path / "mac-workspaces" / sid
        await w.until(lambda: (folder / ".git").exists())
        assert await w.soon(w.m.erase_session(sid))
        assert not folder.exists()
    play(tmp_path, body)


@WHEN
@pytest.mark.parametrize("op", ["prepare", "save_branch"])
def test_an_erase_returns_while_the_mac_sleeps_and_the_late_request_leaves_nothing(tmp_path, op, when):
    async def body(w):
        w.mac.sleep_at(op, when)
        sid = w.start(app=APP)
        await w.asleep()
        assert await w.soon(w.m.erase_session(sid))
        w.mac.wake()
        await w.until(lambda: w.mac.ops("cleanup_workspace", "discard") and not w.m._late_discards)
        assert w.m.db.sessions.get_session(sid) is None and w.m.db.sessions.events(sid) == []
        assert not (w.tmp_path / "mac-workspaces" / sid).exists()
        assert sh(w.src, "branch", "--list", "agent/*") == ""
        w.nothing_was_done_twice()
        await w.another_gets_the_gpu()
    play(tmp_path, body, work=[WRITE, Completion(content="done")])


async def asleep_in_an_apps_clone(w: World, when: str) -> str:
    w.mac.sleep_at("prepare", when)
    sid = w.start(app=APP)
    await w.asleep()
    return sid


# ---------------------------------------------------------------- 4. and 5. the card, the size check

async def asleep_in_a_turn(w: World, op: str, when: str) -> str:
    w.mac.sleep_at(op, when)
    sid = w.start("write" if op == "card" else "shell", project="asks")
    await w.asleep()
    return sid


TURN = pytest.mark.parametrize("op", ["card", "size"])


@TURN
@WHEN
def test_a_card_or_size_check_that_the_mac_sleeps_through_gives_up_the_gpu(tmp_path, op, when):
    async def body(w):
        sid = await asleep_in_a_turn(w, op, when)
        await waits_for_the_mac(w, sid)
        w.mac.wake()
        if op == "card":
            await wait_status(w.m, sid, "waiting_approval", timeout=10)
            (approval,) = w.m.db.sessions.pending_approvals(sid)
            assert "NEW = 1" in approval["detail"]
            w.m.decide(sid, approval["id"], True)
        await w.ended(sid)
        assert events(w.m, sid, "target_online") and not events(w.m, sid, "error")
        assert w.mac.ops(op) == [op]
    play(tmp_path, body, **STEPS)


@pytest.mark.parametrize("ticks", range(10))
def test_a_cancel_together_with_the_answer_does_not_wait_for_the_gpu(tmp_path, ticks):
    """Another session has the GPU by then, for as long as it likes."""
    async def body(w):
        sid = await asleep_in_a_turn(w, "size", "before")
        await wait_status(w.m, sid, "waiting_target", timeout=10)
        await w.m.scheduler.acquire("somebody else")
        (request,) = [r for r in w.m.hub.state["macbook"].requests.values() if r.op == "size"]
        w.m.hub.result("macbook", request.id, True, 1)
        for _ in range(ticks):
            await asyncio.sleep(0)
        assert (await w.soon(w.m.cancel(sid)))["status"] == "cancelled"
        w.m.scheduler.release("somebody else")
    play(tmp_path, body, **STEPS)


@TURN
def test_cancel_returns_while_the_mac_sleeps_in_a_card_or_size_check(tmp_path, op):
    async def body(w):
        sid = await asleep_in_a_turn(w, op, "before")
        await wait_status(w.m, sid, "waiting_target", timeout=10)
        assert (await w.soon(w.m.cancel(sid)))["status"] == "cancelled"
        w.mac.wake()
        await w.online()
        await asyncio.sleep(0.3)
        assert w.status(sid) == "cancelled" and w.m.scheduler.holder != sid
    play(tmp_path, body, **STEPS)
