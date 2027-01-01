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
WHEN = pytest.mark.parametrize("when", ["before", "after"])     # its work, when the Mac falls asleep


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
        async with asyncio.timeout(scaled(15)):
            while not self.m.hub.online("macbook"):
                await asyncio.sleep(0.01)

    async def restart_the_server(self) -> None:
        """As the Mac sleeps: an ordinary stop, and a new Server on the same data."""
        await self.soon(self.m.stop())
        self.m.db.close()
        self.m = Manager(self.cfg, chat=self.chat)
        self.mac.hub = self.m.hub
        await self.m.start(maintenance=False)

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
        before = len(w.m.db.sessions.events(sid))
        w.mac.wake()
        await w.online()
        await asyncio.sleep(0.5)        # the late answer comes, and nobody takes it for this session's state
        assert w.status(sid) == "cancelled" and len(w.m.db.sessions.events(sid)) == before
        assert w.mac.ops(op) == [op]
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
            await asyncio.sleep(0.5)
        await w.soon(w.m.send(sid, "again"))
        if wake != "first the Mac":
            await wait_status(w.m, sid, "waiting_target", timeout=10)
            w.mac.wake()
        s = await w.ended(sid)
        assert s["base_commit"] and not [e for e in events(w.m, sid, "error") if e["message"] != NOT_SAVED]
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
        await asyncio.sleep(0.5)        # the clone fails on the Mac
        away.rename(w.src)
        await w.soon(w.m.send(sid, "again"))
        await w.ended(sid)
        assert w.mac.ops("prepare") == ["prepare", "prepare"]
        w.nothing_was_done_twice()
    play(tmp_path, body)


def test_cancel_still_waits_for_a_clone_on_a_mac_that_is_online(tmp_path):
    async def body(w):
        w.mac.hold("prepare")
        sid = w.start()
        async with asyncio.timeout(scaled(15)):
            while not w.mac.ops("prepare"):
                await asyncio.sleep(0.01)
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
        await w.online()
        await asyncio.sleep(0.5)
        folder = w.tmp_path / "mac-workspaces" / sid
        assert folder.exists()
        assert await w.soon(w.m.erase_session(sid))
        assert not folder.exists()
    play(tmp_path, body)


@WHEN
def test_an_erase_returns_while_the_mac_sleeps_and_the_late_answer_writes_nothing(tmp_path, when):
    async def body(w):
        sid = await asleep_in_an_apps_clone(w, when)
        assert await w.soon(w.m.erase_session(sid))
        w.mac.wake()
        await w.online()
        await asyncio.sleep(0.5)
        assert w.m.db.sessions.get_session(sid) is None and w.m.db.sessions.events(sid) == []
        await w.another_gets_the_gpu()
    play(tmp_path, body)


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


STEPS = {"write": [WRITE, Completion(content="done")], "shell": [SHELL, Completion(content="done")]}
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
