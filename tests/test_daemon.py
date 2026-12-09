"""Daemon tests with a scripted model. Only test_sandbox_* needs Docker; nothing needs the GPU."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from harness import compaction, fileops
from harness.config import Config, ModelConfig, Project, SandboxConfig
from harness.sandbox import proxy_container
from harness.db import Database
from harness.llm import Completion, LLMError
from harness.manager import Manager
from harness.policy import ALLOW, ASK, Policy
from harness.runner import END_PENDING, INTERRUPTED
from harness.scheduler import GpuScheduler
from waits import scaled
from host_git import needs_host_git


# The real-environment lane (#731, scripts/real_env_lane.py) points this at the image built from the tested commit.
SANDBOX_IMAGE = os.environ.get("HARNESS_TEST_SANDBOX_IMAGE") or "agent-harness-sandbox:py312"
# The lane also gives a proxy nothing answers on, so network commands fail closed rather than attach the live egress
# proxy to a test network on the deploy host.
SANDBOX_PROXY = os.environ.get("HARNESS_TEST_SANDBOX_PROXY") or SandboxConfig.proxy
# Sessions with a project mount pip and npm cache volumes. The tests' own are never the live instance's
# (`harness-cache-*`), and the lane gives the run's, which it removes afterwards.
SANDBOX_CACHE_PREFIX = os.environ.get("HARNESS_TEST_SANDBOX_CACHE_PREFIX") or "harness-test-cache"

# Approved file changes are refused where directories can't be pinned (no dir_fd: Windows); tests that ask or apply
# one run only where they can be made.
needs_pinned_dirs = pytest.mark.skipif(not fileops.bound_writes_supported(),
                                       reason="approved file changes need dir_fd support (refused on Windows)")


def make_cfg(tmp: Path, context_tokens: int = 65536, rules: list | None = None) -> Config:
    # Per-process unique names so concurrent CI jobs on one Docker engine do not
    # share or `docker network rm` each other's test networks.
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return Config(
        host="127.0.0.1", port=0, data_dir=tmp / "data", repos_dir=tmp / "repos", default_model="fake",
        models={"fake": ModelConfig(name="fake", base_url="http://unused", context_tokens=context_tokens)},
        sandbox=SandboxConfig(image=SANDBOX_IMAGE, proxy=SANDBOX_PROXY, cache_volume_prefix=SANDBOX_CACHE_PREFIX,
                              network=f"harness-test-sbx-{token}",
                              egress_network=f"harness-test-egress-{token}"),
        projects={"scratch": Project(name="scratch"), "guarded": Project(name="guarded", rules=rules or [])},
    )


def call(name: str, idx: int = 0, **args) -> dict:
    return {"id": f"c{idx}-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class Script:
    """Returns step N for the Nth assistant turn in the context, so it replays correctly after a restart."""

    def __init__(self, steps):
        self.steps = steps
        self.requests: list[list[dict]] = []

    async def __call__(self, model, messages, tools, on_delta=None, max_tokens=None, extra=None, timeout=0,
                       on_progress=None):
        self.requests.append(messages)
        if on_progress:  # llama-server's prompt_progress chunks: cached prefix first, then the rest
            await on_progress(0, 20000, 0)
            await on_progress(20000, 20000, 0)
        if tools is None:
            return Completion(content="SUMMARY: did things", prompt_tokens=100, completion_tokens=10)
        n = sum(1 for m in messages if m["role"] == "assistant")
        step = self.steps[min(n, len(self.steps) - 1)]
        if callable(step):
            step = step(messages)
        if isinstance(step, Exception):
            raise step
        if on_delta and step.content:
            await on_delta("content", step.content)
        return step


async def wait_status(m: Manager, sid: str, *statuses: str, timeout: float = 30) -> dict:
    """Wake on the session's status events (and a slow poll, for writes that emit none) until it reaches one of
    `statuses`. The last check and the failure message read the same row, so a late arrival can't fail the wait.
    A finished run still commits its job status and run_finished after the status (each write is awaited, #294),
    so a terminal status also waits for the run's task to end."""
    deadline = time.monotonic() + scaled(timeout)
    sub = m.bus.subscribe(sid)
    try:
        while True:
            s = m.db.sessions.get_session(sid)
            task = m.tasks.get(sid) if s["status"] in ("done", "failed", "cancelled") else None
            if s["status"] in statuses and (task is None or task.done()):
                return m.db.sessions.get_session(sid) if task is not None else s
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = f": {s['stop_reason']}" if s.get("stop_reason") else ""
                raise AssertionError(f"session stayed {s['status']}, wanted {statuses} "
                                     f"(waited {scaled(timeout):.0f}s{', run still finishing' if task else ''}){reason}")
            try:
                await asyncio.wait_for(sub.queue.get(), min(remaining, 0.1))
            except asyncio.TimeoutError:
                pass
    finally:
        m.bus.unsubscribe(sid, sub)


def events(m: Manager, sid: str, type_: str) -> list[dict]:
    return [e["data"] for e in m.db.sessions.events(sid) if e["type"] == type_]


# policy
@pytest.mark.parametrize("args,expected", [
    ({"command": "pytest -q"}, ALLOW),
    ({"command": "git push origin main"}, ASK),
    ({"command": "pip install requests", "network": True}, ASK),
    ({"command": "rm -rf __pycache__ .pytest_cache"}, ALLOW),
    ({"command": "rm -f /tmp/out.txt"}, ALLOW),
    ({"command": "rm -rf src"}, ASK),
    ({"command": "rm notes.md && ls"}, ASK),
    ({"command": "cd sub && rm x"}, ASK),
    ({"command": "find . -name '*.log' -delete"}, ASK),
    ({"command": "git reset --hard HEAD~1"}, ASK),
    ({"command": "echo rm is a word"}, ALLOW),
])
def test_policy_shell(args, expected):
    assert Policy().decide("run_shell", args).action == expected


def test_policy_project_rules_and_clone():
    p = Policy([{"tool": ["write_file", "edit_file"], "path": "categories/health/**", "action": "ask",
                 "reason": "sensitive"}])
    assert p.decide("write_file", {"path": "categories/health/memory.md", "content": ""}).action == ASK
    assert p.decide("write_file", {"path": "/workspace/categories/health/x.md", "content": ""}).action == ASK
    assert p.decide("write_file", {"path": "categories/sport/memory.md", "content": ""}).action == ALLOW
    assert p.decide("git_clone", {"url": "https://github.com/a/b"}).action == ALLOW
    assert p.decide("git_clone", {"url": "local:demo"}).action == ALLOW
    assert p.decide("git_clone", {"url": "https://example.com/a/b"}).action == ASK


# compaction
def test_split_keeps_tool_results_with_their_call():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
    for i in range(10):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [call("read_file", i, path="x")]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}-read_file", "content": "x" * 1000})
    start, end = compaction.split_for_summary(msgs, keep_chars=2500)
    assert start == 2
    assert msgs[end]["role"] == "assistant"
    new = compaction.apply_summary(msgs, start, end, "notes")
    assert new[0]["content"] == "sys"
    assert new[1]["content"] == "task"
    assert new[2]["content"].startswith(compaction.SUMMARY_TAG)
    # The newest turn's results are never summarized, even when they alone exceed the budget.
    start3, end3 = compaction.split_for_summary(msgs, keep_chars=10)
    assert end3 == len(msgs) - 2
    elided, _ = compaction.elide(msgs, keep_last=0, max_chars=10)
    assert elided[-1]["content"] == msgs[-1]["content"]
    assert elided[-3]["content"] != msgs[-3]["content"]
    # A second summary folds the first one in instead of stacking.
    start2, end2 = compaction.split_for_summary(new, keep_chars=1200)
    again = compaction.apply_summary(new, start2, end2, "notes2")
    assert sum(1 for m in again if (m.get("content") or "").startswith(compaction.SUMMARY_TAG)) == 1


def test_resolve_path_strips_extended_prefix(monkeypatch):
    from harness import tools
    monkeypatch.setattr(tools.Path, "resolve", lambda self: tools.Path(r"\\?\C:\ws\a.txt"))
    assert str(tools.resolve_path(tools.Path("x"))) == r"C:\ws\a.txt"


def test_scheduler_fifo():
    async def body():
        order = []
        s = GpuScheduler()
        await s.acquire("a")

        async def worker(sid):
            await s.acquire(sid)
            order.append(sid)
            await asyncio.sleep(0.01)
            s.release(sid)

        tasks = [asyncio.create_task(worker(x)) for x in "bcd"]
        await asyncio.sleep(0.01)
        assert s.positions() == {"a": 0, "b": 1, "c": 2, "d": 3}
        tasks[1].cancel()  # c leaves the queue
        await asyncio.sleep(0.01)
        s.release("a")
        await asyncio.gather(*tasks, return_exceptions=True)
        assert order == ["b", "d"]
        assert s.holder is None
    asyncio.run(body())


# runner flows
def test_basic_run_writes_file_and_finishes(tmp_path):
    script = Script([
        Completion(tool_calls=[call("write_file", 0, path="hello.txt", content="hi\n")], prompt_tokens=500),
        Completion(tool_calls=[call("read_file", 1, path="hello.txt")], prompt_tokens=600),
        Completion(content="Wrote hello.txt.", prompt_tokens=700, completion_tokens=5),
    ])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start()
        s = m.create("write hello")
        s = await wait_status(m, s["id"], "done")
        await asyncio.gather(*m.tasks.values())  # transcript is written as the run wraps up
        assert s["answer"] == "Wrote hello.txt."
        assert s["stop_reason"] == "final_message"
        assert (Path(s["workspace"]) / "hello.txt").read_text() == "hi\n"
        results = events(m, s["id"], "tool_result")
        assert [r["ok"] for r in results] == [True, True]
        assert "1\thi" in results[1]["output"]
        text = (m.cfg.transcripts_dir / f"{s['id']}.md").read_text(encoding="utf-8")
        assert "Wrote hello.txt." in text
        assert "write_file" in text
        await m.stop()
    asyncio.run(body())


@needs_pinned_dirs
def test_approval_survives_restart(tmp_path):
    rules = [{"tool": "write_file", "path": "secret/*", "action": "ask", "reason": "sensitive"}]
    cfg = make_cfg(tmp_path, rules=rules)
    script = Script([
        Completion(tool_calls=[call("write_file", 0, path="secret/a.txt", content="x")]),
        Completion(content="done writing"),
    ])

    async def first():
        m = Manager(cfg, chat=script)
        await m.start()
        s = m.create("write secret", project="guarded")
        await wait_status(m, s["id"], "waiting_approval")
        pending = m.db.sessions.pending_approvals(s["id"])
        assert len(pending) == 1
        assert "+x" in pending[0]["detail"]
        assert m.scheduler.holder is None  # the GPU is free while waiting
        await m.stop()
        m.db.close()
        return s["id"]

    async def second(sid):
        m = Manager(cfg, chat=script)
        await m.start()
        await asyncio.sleep(0.1)
        assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
        m.decide(sid, None, approve=True)
        s = await wait_status(m, sid, "done")
        assert (Path(s["workspace"]) / "secret" / "a.txt").read_text() == "x"
        assert events(m, sid, "resumed")
        await m.stop()

    sid = asyncio.run(first())
    asyncio.run(second(sid))


def test_denied_call_is_reported_to_model(tmp_path, monkeypatch):
    """A denied call is reported to the model with the owner's note, and is never run: no tool call reaches the
    runner's dispatch. The same call approved does reach it, so the spy sees what runs."""
    cfg = make_cfg(tmp_path, rules=[{"tool": "read_file", "action": "ask", "reason": "test"}])  # asked everywhere
    script = Script([
        Completion(tool_calls=[call("read_file", 0, path="a.txt")]),
        lambda msgs: Completion(content="ok, skipped: " + msgs[-1]["content"]),
    ])

    async def body():
        m = Manager(cfg, chat=script)
        ran: list[tuple[str, str]] = []  # (session, tool) of every call the runner dispatches
        dispatch = m.runner._dispatch

        async def spy(sid, s, call, name, args, ws, kit):
            ran.append((sid, name))
            return await dispatch(sid, s, call, name, args, ws, kit)
        monkeypatch.setattr(m.runner, "_dispatch", spy)
        await m.start()
        s = m.create("try", project="guarded")
        await wait_status(m, s["id"], "waiting_approval")
        m.decide(s["id"], None, approve=False, note="not now")
        s = await wait_status(m, s["id"], "done")
        assert "denied" in s["answer"]
        assert "not now" in s["answer"]
        assert [r["ok"] for r in events(m, s["id"], "tool_result")] == [False]
        assert ran == [], "the denied call was run"
        approved = m.create("try", project="guarded")
        await wait_status(m, approved["id"], "waiting_approval")
        m.decide(approved["id"], None, approve=True)
        await wait_status(m, approved["id"], "done")
        assert ran == [(approved["id"], "read_file")]
        await m.stop()
    asyncio.run(body())


def test_interrupted_tool_call_is_marked_after_restart(tmp_path):
    cfg = make_cfg(tmp_path)
    script = Script([
        Completion(tool_calls=[call("list_files", 0)]),
        lambda msgs: Completion(content="saw: " + msgs[-1]["content"][:40]),
    ])

    async def body():
        db = Database(cfg.db_path)
        m = Manager(cfg, db=db, chat=script)
        s = m.create("list")  # task created but the loop never gets to run
        m.tasks[s["id"]].cancel()
        await asyncio.sleep(0.05)
        # Simulate a crash mid-tool-call: assistant message stored, tool marked as executing, no result.
        s = m.db.sessions.get_session(s["id"])
        ctx = s["context"] + [{"role": "assistant", "content": "", "tool_calls": [call("list_files", 0)]}]
        run = s["run"] | {"executing": {"id": "c0-list_files", "name": "list_files"}}
        m.db.sessions.update_session(s["id"], context=ctx, run=run, status="running")
        m2 = Manager(cfg, db=m.db, chat=script)
        await m2.start()
        s = await wait_status(m2, s["id"], "done")
        assert s["answer"].startswith("saw: " + INTERRUPTED[:30])
        await m2.stop()
    asyncio.run(body())


def test_retries_invalid_calls_and_bad_args(tmp_path):
    attempts = {"n": 0}

    def flaky(msgs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return LLMError("HTTP 500: failed to parse tool call", retryable=True)
        return Completion(tool_calls=[
            {"id": "bad", "type": "function", "function": {"name": "read_file", "arguments": "{not json"}},
            call("read_file", 1, path="x.txt", bogus=1),
            call("nope", 2),
        ])

    script = Script([flaky, Completion(content="gave up")])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start()
        s = m.create("go")
        s = await wait_status(m, s["id"], "done")
        outputs = [r["output"] for r in events(m, s["id"], "tool_result")]
        assert "not a valid JSON" in outputs[0]
        assert "unknown argument" in outputs[1]
        assert "unknown tool" in outputs[2]
        assert s["run"]["invalid_tool_calls"] == 4
        assert events(m, s["id"], "llm_retry")
        await m.stop()
    asyncio.run(body())


def test_consecutive_invalid_calls_end_the_run_stuck_invalid(tmp_path):
    """#643: five invalid calls in a row end the run; a valid call between them resets the count."""
    def bad(i: int) -> Completion:
        return Completion(tool_calls=[call(f"nope{i}", i)])

    script = Script([bad(0), bad(1), bad(2), bad(3), Completion(tool_calls=[call("list_files", 4)]),
                     bad(5), bad(6), bad(7), bad(8), Completion(tool_calls=[call("nope9", 9), call("list_files", 10)]),
                     Completion(content="unreachable")])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start()
        s = m.create("go")
        s = await wait_status(m, s["id"], "done")
        assert s["stop_reason"] == "stuck_invalid"
        assert events(m, s["id"], "stuck") == [{"reason": "stuck_invalid", "tool": "nope9", "count": 5}]
        outputs = [r["output"] for r in events(m, s["id"], "tool_result")]
        assert outputs[-1] == "Not run: the run stopped because it was stuck."   # the rest of the turn is skipped
        assert s["run"]["invalid_tool_calls"] == 9
        await m.stop()
    asyncio.run(body())


def test_a_saved_stuck_stop_runs_no_pending_call_after_restart(tmp_path):
    """#643: a crash after the stopping result is saved but before the rest of the turn is skipped must not run (or
    finish on) the calls still pending when the daemon restarts."""
    cfg = make_cfg(tmp_path)
    script = Script([Completion(content="unreachable")])

    async def body():
        m = Manager(cfg, chat=script)
        s = m.create("go")
        m.tasks[s["id"]].cancel()
        await asyncio.sleep(0.05)
        s = m.db.sessions.get_session(s["id"])
        calls = [call("read_file", 0, path="missing.txt"), call("write_file", 1, path="a.txt", content="x"),
                 call("finish", 2, answer="done")]
        ctx = s["context"] + [{"role": "assistant", "content": "", "tool_calls": calls},
                              {"role": "tool", "tool_call_id": calls[0]["id"], "content": "Error: not found"}]
        run = s["run"] | {"stuck": {"failures": {}, "invalid_streak": 0,
                                    "stop": {"reason": "stuck_repeat", "tool": "read_file", "count": 8}}}
        m.db.sessions.update_session(s["id"], context=ctx, run=run, status="running")
        m2 = Manager(cfg, db=m.db, chat=script)
        await m2.start()
        s = await wait_status(m2, s["id"], "done")
        assert s["stop_reason"] == "stuck_repeat"
        assert not (Path(s["workspace"]) / "a.txt").exists()
        outputs = [r["output"] for r in events(m2, s["id"], "tool_result")]
        assert outputs == ["Not run: the run stopped because it was stuck."] * 2
        await m2.stop()
    asyncio.run(body())


def test_cancel_and_follow_up_message(tmp_path):
    cfg = make_cfg(tmp_path, rules=[{"tool": "read_file", "action": "ask"}])
    script = Script([Completion(tool_calls=[call("read_file", 0, path="a")]),
                     Completion(content="continued")])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()
        s = m.create("x", project="guarded")
        await wait_status(m, s["id"], "waiting_approval")
        s = await m.cancel(s["id"])
        assert s["status"] == "cancelled"
        assert s["context"][-1]["content"].startswith("Not run")
        assert m.db.sessions.pending_approvals(s["id"]) == []
        await m.send(s["id"], "never mind, just say hi")
        s = await wait_status(m, s["id"], "done")
        assert s["answer"] == "continued"
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("who", ["user", "daemon"])
@pytest.mark.parametrize("final_write", ["status", "run_finished"])
def test_cancel_during_the_final_writes_still_ends_the_run(tmp_path, final_write, who):
    """The cancel lands while the writer commits the run's last status (or its run_finished): the commit goes
    through, so the run must still end once: run_finished, branch save and transcript (#294). Whoever cancelled:
    a daemon shutdown cancels the task the same way, without marking a user cancel."""
    import threading
    script = Script([Completion(content="all done", prompt_tokens=100, completion_tokens=5)])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start()
        entered, release = threading.Event(), threading.Event()
        update_session, insert_event = m.db.sessions.update_session, m.db.sessions.insert_event

        def hold(name: str) -> None:
            if name == final_write:
                entered.set()
                release.wait(scaled(10))

        def slow_update(sid, **fields):
            if fields.get("status") == "done":
                hold("status")
            return update_session(sid, **fields)

        def slow_insert(sid, type_, data):
            if type_ == "run_finished":
                hold("run_finished")
            return insert_event(sid, type_, data)
        m.db.sessions.update_session, m.db.sessions.insert_event = slow_update, slow_insert
        saved = []
        save_branch = m.runner.save_branch

        async def record_save(sid):
            saved.append(sid)
            await save_branch(sid)
        m.runner.save_branch = record_save

        s = m.create("say done")
        await asyncio.to_thread(entered.wait, scaled(10))
        task = m.tasks[s["id"]]
        if who == "user":
            m.runner.user_cancelled.add(s["id"])
        task.cancel()
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        s = m.db.sessions.get_session(s["id"])
        assert s["status"] == "done" and s["answer"] == "all done"
        assert [e["status"] for e in events(m, s["id"], "run_finished")] == ["done"]
        assert saved == [s["id"]]
        assert (m.cfg.transcripts_dir / f"{s['id']}.md").exists()
        assert END_PENDING not in s["run"] and END_PENDING not in events(m, s["id"], "run_finished")[0]["run"]
        await m.stop()
    asyncio.run(body())


def test_daemon_stop_during_the_final_status_write_ends_the_run(tmp_path):
    """Manager.stop() itself lands while the run's done status is committing: the run still ends, once (#294)."""
    import threading
    script = Script([Completion(content="all done", prompt_tokens=100, completion_tokens=5)])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start()
        entered, release = threading.Event(), threading.Event()
        update_session = m.db.sessions.update_session

        def slow_update(sid, **fields):
            if fields.get("status") == "done":
                entered.set()
                release.wait(scaled(10))
            return update_session(sid, **fields)
        m.db.sessions.update_session = slow_update
        s = m.create("say done")
        await asyncio.to_thread(entered.wait, scaled(10))
        task = m.tasks[s["id"]]
        stopping = asyncio.create_task(m.stop())
        while not stopping.done() and not task.cancelling():
            await asyncio.sleep(0.01)  # until stop() has cancelled the run's task
        release.set()
        await stopping
        assert task.done()
        s = m.db.sessions.get_session(s["id"])
        assert s["status"] == "done"
        assert [e["status"] for e in events(m, s["id"], "run_finished")] == ["done"]
        assert (m.cfg.transcripts_dir / f"{s['id']}.md").exists()
        assert END_PENDING not in s["run"]
    asyncio.run(body())


def test_shutdown_during_a_user_cancel_still_ends_the_run(tmp_path):
    """The daemon's cancel lands while a user cancel commits the cancelled status: the run still ends, once."""
    import threading
    cfg = make_cfg(tmp_path, rules=[{"tool": "read_file", "action": "ask"}])
    script = Script([Completion(tool_calls=[call("read_file", 0, path="a")])])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()
        sid = m.create("x", project="guarded")["id"]
        await wait_status(m, sid, "waiting_approval")
        entered, release = threading.Event(), threading.Event()
        update_session = m.db.sessions.update_session

        def slow_update(sid_, **fields):
            if fields.get("status") == "cancelled":
                entered.set()
                release.wait(scaled(10))
            return update_session(sid_, **fields)
        m.db.sessions.update_session = slow_update
        task = m.tasks[sid]
        cancelling = asyncio.create_task(m.cancel(sid))
        await asyncio.to_thread(entered.wait, scaled(10))
        task.cancel()  # Manager.stop()
        release.set()
        await cancelling
        s = m.db.sessions.get_session(sid)
        assert s["status"] == "cancelled"
        assert [e["status"] for e in events(m, sid, "run_finished")] == ["cancelled"]
        assert END_PENDING not in s["run"]
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("died", ["before_run_finished", "before_branch_save"])
def test_next_start_ends_a_run_the_daemon_stopped_before_its_end(tmp_path, died):
    """The daemon died after a run's final status committed but before its _end_run finished: the next start
    finishes that end (run_finished, branch save, transcript), each exactly once, and later starts leave it alone
    (#294)."""
    cfg = make_cfg(tmp_path)
    script = Script([Completion(content="all done", prompt_tokens=100, completion_tokens=5)])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()

        async def killed(sid):  # the process went away while the run was ending
            m.runner._unended.discard(sid)
            raise asyncio.CancelledError
        if died == "before_run_finished":
            m.runner._end_run = killed
        else:
            m.runner.save_branch = killed
        sid = m.create("say done")["id"]
        await asyncio.gather(m.tasks[sid], return_exceptions=True)
        await m.stop()
        assert END_PENDING in m.db.sessions.get_session(sid)["run"]
        assert len(events(m, sid, "run_finished")) == (died == "before_branch_save")
        assert not (cfg.transcripts_dir / f"{sid}.md").exists()
        m.db.close()

        for _ in range(2):
            m = Manager(cfg, chat=script)
            saved = []
            save_branch = m.runner.save_branch

            async def record_save(sid, saved=saved, save_branch=save_branch):
                saved.append(sid)
                await save_branch(sid)
            m.runner.save_branch = record_save
            await m.start()
            s = await wait_status(m, sid, "done")
            assert [e["status"] for e in events(m, sid, "run_finished")] == ["done"]
            assert END_PENDING not in s["run"] and s["answer"] == "all done"
            assert (cfg.transcripts_dir / f"{sid}.md").exists()
            await m.stop()
            m.db.close()
            if not saved:  # the second start: nothing left to end
                break
            assert saved == [sid]
        assert saved == []
    asyncio.run(body())


def test_follow_up_cancelled_mid_write_still_runs(tmp_path):
    """The request posting a follow-up is cancelled (client gone) while its write commits: the message is stored
    and the session queued, so its run must start anyway, not wait for a restart (#294)."""
    import threading
    script = Script([Completion(content="first"), Completion(content="second")])

    async def body():
        m = Manager(make_cfg(tmp_path), chat=script)
        await m.start()
        s = m.create("say first")
        sid = s["id"]
        await wait_status(m, sid, "done")
        entered, release = threading.Event(), threading.Event()
        update_session = m.db.sessions.update_session

        def slow_update(sid_, **fields):
            if fields.get("status") == "queued":
                entered.set()
                release.wait(scaled(10))
            return update_session(sid_, **fields)
        m.db.sessions.update_session = slow_update
        request = asyncio.create_task(m.send(sid, "now say second"))
        await asyncio.to_thread(entered.wait, scaled(10))
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        m.db.sessions.update_session = update_session
        s = await wait_status(m, sid, "done", timeout=10)
        assert s["answer"] == "second"
        await m.stop()
    asyncio.run(body())


def test_budget_and_finish_tool(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.max_turns = 2
    script = Script([Completion(tool_calls=[call("list_files", i)]) for i in range(5)])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()
        s = await wait_status(m, m.create("loop forever")["id"], "done")
        assert s["stop_reason"] == "budget_turns"
        assert s["run"]["turns"] == 2
        await m.stop()

        m = Manager(make_cfg(tmp_path / "b"), chat=Script([
            Completion(tool_calls=[call("finish", 0, answer="42"), call("list_files", 1)])]))
        await m.start()
        s = await wait_status(m, m.create("answer")["id"], "done")
        assert s["answer"] == "42"
        assert s["stop_reason"] == "finished"
        assert s["context"][-1]["content"].startswith("Not run")
        await m.stop()
    asyncio.run(body())


def test_compaction_summarizes_long_context(tmp_path):
    cfg = make_cfg(tmp_path, context_tokens=8000)
    cfg.stuck_stop_after = cfg.stuck_invalid_after = 0  # eight unknown-tool calls stand in for real tools
    big = "line of output\n" * 400  # ~6K chars per result

    def step(msgs):
        n = sum(1 for m in msgs if m["role"] == "assistant")
        if n < 8:
            return Completion(tool_calls=[call("run_fake", n)], prompt_tokens=sum(
                compaction.message_chars(m) for m in msgs) // 3)
        return Completion(content="final", prompt_tokens=1000)

    script = Script([step])

    async def body():
        m = Manager(cfg, chat=script)
        # Stand-in tool so the test doesn't need Docker: unknown tools return an error of known size.
        orig = m.runner._record_result

        async def padded(sid, c, name, output, ok, seconds=0.0, **kwargs):
            await orig(sid, c, name, output + big, ok, seconds, **kwargs)
        m.runner._record_result = padded
        await m.start()
        s = await wait_status(m, m.create("long task")["id"], "done", timeout=20)
        comp = events(m, s["id"], "compaction")
        assert any(c["tier"] == "summary" for c in comp)
        started = events(m, s["id"], "compaction_started")
        assert started
        assert started[0]["messages"] > 0
        assert started[0]["context_tokens"] == 8000
        summarized = [c for c in comp if c["tier"] == "summary"][-1]
        # summaries count toward the session's cumulative tokens (the fake summarizer reports 100 in / 10 out)
        assert summarized["prompt_tokens"] == 100
        assert summarized["totals"]["completion_tokens"] >= 10
        assert m.summary(m.db.sessions.get_session(s["id"]))["context_limit"] == 8000
        assert any((x.get("content") or "").startswith(compaction.SUMMARY_TAG) for x in s["context"])
        assert s["context"][1]["content"] == "long task"
        await m.stop()
    asyncio.run(body())


# Docker
docker_ok = shutil.which("docker") and subprocess.run(
    ["docker", "image", "inspect", SANDBOX_IMAGE], capture_output=True).returncode == 0


@pytest.mark.docker
@pytest.mark.skipif(not docker_ok, reason="needs Docker and the sandbox image")
@needs_host_git
def test_sandbox_shell_local_clone_and_network_gate(tmp_path):
    repos = tmp_path / "repos"
    src = repos / "demo"
    src.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    (src / "a.py").write_text("print('hi')\n")
    subprocess.run(["git", "-C", str(src), "add", "."], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
                   check=True)
    script = Script([
        Completion(tool_calls=[call("git_clone", 0, url="local:demo")]),
        Completion(tool_calls=[call("run_shell", 1, command="cd demo && python a.py && git log --oneline | wc -l")]),
        Completion(tool_calls=[call("run_shell", 2, command="getent hosts github.com || echo no-dns")]),
        # Through the sandbox egress proxy (#671): the session's own network has no DNS or route of its own.
        Completion(tool_calls=[call("run_shell", 3, network=True, command=(
            "python -c \"import urllib.request as u; u.urlopen('https://github.com', timeout=30)\" && echo online"))]),
        Completion(content="done"),
    ])

    cfg = make_cfg(tmp_path)

    async def body():
        m = Manager(cfg, chat=script)
        # No maintenance: on a shared Docker engine it would remove other instances' session containers as orphans
        # (the real-environment lane runs this test on the deploy host, #731).
        await m.start(maintenance=False)
        s = m.create("clone and run")
        s = await wait_status(m, s["id"], "waiting_approval", "done", "failed", timeout=120)
        assert s["status"] == "waiting_approval", s["stop_reason"]
        m.decide(s["id"], None, approve=True)
        s = await wait_status(m, s["id"], "done", "failed", timeout=120)
        outputs = [r["output"] for r in events(m, s["id"], "tool_result")]
        assert outputs[0].startswith("cloned")
        assert "hi" in outputs[1]
        assert outputs[1].rstrip().endswith("1")
        assert "no-dns" in outputs[2]
        proxy_name = proxy_container(cfg.sandbox)
        proxy = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", proxy_name],
                               capture_output=True, text=True).stdout.strip()
        if proxy == "true":
            assert "online" in outputs[3]
        else:  # fails closed: no direct route instead
            assert s["status"] == "failed" and f"{proxy_name} is not running" in s["stop_reason"]
        await asyncio.gather(*m.tasks.values())  # "done" is committed before the container is stopped
        found = subprocess.run(["docker", "ps", "-a", "--no-trunc", "--filter", f"label=agent-harness.sandbox={s['id']}",
                                "--format", "{{.ID}}"], capture_output=True, text=True).stdout.split()
        assert len(found) == 1, found   # one container for the session, found by its label
        state = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", found[0]],
                               capture_output=True, text=True).stdout.strip()
        assert state == "false"  # stopped at the end of the run
        await m.stop()
        subprocess.run(["docker", "rm", "-f", found[0]], capture_output=True)
    try:
        asyncio.run(body())
    finally:
        subprocess.run(
            ["docker", "network", "rm", cfg.sandbox.network, cfg.sandbox.egress_network],
            capture_output=True,
        )
