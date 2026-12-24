"""A session's `run` field is never lost to a write that read `run` earlier (#991, stage 1).

`run` is one JSON column of about 34 keys. Writing one key means writing the whole value, so a write that builds the
new value from a copy read on a pooled reader, and commits it later in a writer job of its own, overwrites whatever
another writer job committed in between. `SessionStore.patch_run` merges the fields into the row as it stands inside one
writer transaction, so nothing written meanwhile is lost.

Each case below runs one of the runner's `run` writes while `Interleave` queues a writer job at the worst moment: right
after the code's first read of the session outside a transaction (the copy a separate write would build on), or right
before its first write if it never reads first. The job sets a field of its own; the case checks that the field and the
code's own fields are both there afterwards. Synthetic sessions only.

`Interleave` fires before `patch_run` is entered, so the cases for `patch_run` and `unset_run` themselves hook their own
read of the session instead (`AfterTheRead`): another writer commits a field as soon as the database lets it, which is
only after the write when the read and the write are one transaction.
"""
from __future__ import annotations

import ast
import asyncio
import itertools
import sqlite3
import time
from operator import methodcaller
from pathlib import Path

import pytest

from harness import delegate_edit, efficiency, grounding, telemetry
from harness import state as agent_state
from harness.app_stores import SessionStores
from harness.backends.events import RateLimits, Result, Session, ToolResult
from harness.config import BackendConfig, Project
from harness.db import Database
from harness.llm import Completion, LLMError
from harness.manager import Manager
from harness.tools import ToolError
from test_daemon import make_cfg

INTERLEAVED = "interleaved_by_another_writer"


class Interleave:
    """While active, queue one writer job that sets `run[INTERLEAVED]` for session `sid`, between the code's read of
    the session on a pooled reader and its write; or, when it does not read first, before its first write or the
    first transaction it starts on the session's store."""

    SESSION_NAMES = ("get_session", "update_session", "patch_run", "bump_run")  # on the proxy or store (#992 stage 6)

    def __init__(self, db, sid: str):
        self.db, self.sid, self.fired = db, sid, False

    def __enter__(self):
        sessions = self.db.sessions
        self.real = {name: getattr(sessions, name) for name in self.SESSION_NAMES}
        self.real["for_session"] = self.db.for_session
        sessions.get_session = self._get_session
        sessions.update_session = self._update_session
        sessions.patch_run = self._patch_run
        sessions.bump_run = self._bump_run
        self.db.for_session = self._for_session
        return self

    def __exit__(self, *exc):
        for name in self.SESSION_NAMES:
            self.db.sessions.__dict__.pop(name, None)
        self.db.__dict__.pop("for_session", None)

    def _outside(self, sid: str) -> bool:
        return sid == self.sid and not self.fired and not self.db.in_transaction()

    def _fire(self) -> None:
        self.fired = True
        get, update = self.real["get_session"], self.real["update_session"]

        def another_writer() -> None:  # a read and a write in one transaction: it loses nothing itself
            run = dict(get(self.sid)["run"])
            run[INTERLEAVED] = True
            update(self.sid, run=run)
        self.real["for_session"](self.sid).write(another_writer)

    def _get_session(self, sid, *args, **kwargs):
        row = self.real["get_session"](sid, *args, **kwargs)
        if self._outside(sid):
            self._fire()
        return row

    def _update_session(self, sid, **fields):
        if "run" in fields and self._outside(sid):
            self._fire()
        return self.real["update_session"](sid, **fields)

    def _patch_run(self, sid, *args, **fields):
        if self._outside(sid):
            self._fire()
        return self.real["patch_run"](sid, *args, **fields)

    def _bump_run(self, sid, *args, **counts):
        if self._outside(sid):
            self._fire()
        return self.real["bump_run"](sid, *args, **counts)

    def _for_session(self, sid):
        store, interleave = self.real["for_session"](sid), self

        class Store:  # the session's store, firing before a transaction starts on it
            def __getattr__(self, name):
                return getattr(store, name)

            def write(self, fn, *args, **kwargs):
                if interleave._outside(sid):
                    interleave._fire()
                return store.write(fn, *args, **kwargs)

            async def awrite(self, fn, *args, **kwargs):
                if interleave._outside(sid):
                    interleave._fire()
                return await store.awrite(fn, *args, **kwargs)
        return Store()


@pytest.fixture
def manager(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5")
    cfg.projects["repo"] = Project(name="repo", repo="https://example.invalid/owner/repo.git")
    m = Manager(cfg)
    m._spawn = lambda *_args, **_kwargs: None  # no run starts: each case drives one write itself
    yield m
    m.db.close()


def _run(manager, sid: str) -> dict:
    return manager.db.sessions.get_session(sid)["run"]


def _check(manager, sid: str, interleave: Interleave, **expected) -> None:
    assert interleave.fired, "the code under test never read or wrote the session"
    run = _run(manager, sid)
    assert run.get(INTERLEAVED) is True, f"the field another writer set meanwhile was lost: {sorted(run)}"
    for key, value in expected.items():
        assert run.get(key) == value, (key, run.get(key))


def test_record_failure_keeps_a_field_written_meanwhile(manager):
    sid = manager.create("fail")["id"]
    with Interleave(manager.db, sid) as interleave:
        manager.runner._record_failure(sid, "provider_error", "boom", True, "provider_error: boom")
    failure = {"code": "provider_error", "provider": "local", "message": "boom", "retryable": True}
    _check(manager, sid, interleave, failure=failure)


def test_session_trace_keeps_a_field_written_meanwhile(manager, monkeypatch):
    class Tracing:
        enabled = True

        @staticmethod
        def new_trace() -> dict:
            return {"trace_id": "t-1", "span_id": "s-1"}
    sid = manager.create("trace")["id"]
    monkeypatch.setattr(telemetry, "_tracer", Tracing())  # on after the create, so the session has no trace yet
    with Interleave(manager.db, sid) as interleave:
        trace = manager.runner._session_trace(sid)
    assert trace["trace_id"] == "t-1"
    _check(manager, sid, interleave, trace=trace)


def test_trace_run_stopped_keeps_a_field_written_meanwhile(manager):
    class Root:
        def set(self, attrs):
            self.attrs = attrs
    sid = manager.create("trace")["id"]
    with Interleave(manager.db, sid) as interleave:
        manager.runner._trace_run_stopped(sid, {"trace_id": "t-1"}, Root())
    assert _run(manager, sid)["trace"]["last_stop"] > 0
    _check(manager, sid, interleave)


def test_workspace_context_keeps_a_field_written_meanwhile(manager):
    sid = manager.create("context")["id"]
    with Interleave(manager.db, sid) as interleave:
        manager.runner._workspace_context_at_start(sid)
    _check(manager, sid, interleave, workspace_context_applied=True)


def test_origin_refresh_keeps_a_field_written_meanwhile(manager):
    sid = manager.create("refresh")["id"]
    manager.db.sessions.update_session(sid, project="repo", base_commit="abc123")

    async def refreshed(*_args):
        return ""
    manager.runner._refresh_origin = refreshed
    s = manager.db.sessions.get_session(sid)
    with Interleave(manager.db, sid) as interleave:
        asyncio.run(manager.runner._setup_repo(s))
    _check(manager, sid, interleave, origin_refreshed=True)


def test_hosted_start_keeps_a_field_written_meanwhile(manager):
    sid = manager.create("hosted", backend="claude")["id"]

    class FakeCli:
        def __init__(self, **kwargs):
            self.backend_session_id = kwargs.get("backend_session_id", "")

        async def start(self):
            pass

        async def initialize(self, _prompt):
            self.backend_session_id = "claude-session-1"

    manager.runner.cli_factory = FakeCli
    credential = {"policy": "subscription", "key": "", "source": "user_file", "assignment_id": "", "path": "",
                  "marker": None}
    with Interleave(manager.db, sid) as interleave:
        asyncio.run(manager.runner._start_cli(sid, "claude", manager.cfg.backends["claude"], credential, False, "",
                                              "", False))
    _check(manager, sid, interleave, billing_mode="subscription", credential_source="subscription",
           backend_session_id="claude-session-1")


def test_split_mode_file_write_keeps_a_field_written_meanwhile(manager):
    manager.cfg.backends["claude"].tool_mode = "split"
    sid = manager.create("split", backend="claude")["id"]
    s = manager.db.sessions.get_session(sid)
    with Interleave(manager.db, sid) as interleave:
        asyncio.run(manager.runner._split_call(s, "write_file", {"path": "a.txt", "content": "hi"}))
    _check(manager, sid, interleave, files_touched=["a.txt"])


class AppliedCli:
    """What `Runner._apply` needs of a transport for these events."""
    backend_session_id = ""


@pytest.mark.parametrize("event, expected", [
    (Session("claude-session-1"), {"backend_session_id": "claude-session-1"}),
    (RateLimits({"status": "allowed", "utilization": 0.2, "resetsAt": 1795046400}),
     {"rate_limits": {"status": "allowed", "utilization": 0.2, "resetsAt": 1795046400}}),
    (ToolResult("toolu-1", "Bash", False, "exit 1"), {"tool_calls": 1, "tool_errors": 1}),
    (Result(answer="done", usage={"input_tokens": 3, "output_tokens": 2}, turns=2, cost=0.01),
     {"turns": 2, "prompt_tokens": 3, "completion_tokens": 2, "total_cost_usd": 0.01, "executing": None}),
], ids=["session", "rate-limits", "tool-result", "result"])
def test_the_hosted_applier_keeps_a_field_written_meanwhile(manager, event, expected):
    sid = manager.create("hosted", backend="claude")["id"]
    with Interleave(manager.db, sid) as interleave:
        asyncio.run(manager.runner._apply(sid, AppliedCli(), event))
    _check(manager, sid, interleave, **expected)


# --- the native loop's own pairs (#1189) ------------------------------------------------------------------------------

def _deliver_meanwhile(manager, sid: str, content: str) -> None:
    """What `Manager.deliver` writes for a session whose run is active: in one writer job, the inbox as it stands now
    with the message appended."""
    def deliver() -> None:
        current = manager.db.sessions.get_session(sid)
        manager.db.sessions.update_session(sid, inbox=current["inbox"] + [content])
    manager.db.for_session(sid).write(deliver)


def test_inbox_drain_keeps_a_message_delivered_meanwhile(manager, monkeypatch):
    """#1189: the loop reads the session, then moves its inbox into the context and clears it. A message delivered
    between the two must reach the context, not be cleared unread."""
    sid = manager.create("drain")["id"]
    manager.db.sessions.update_session(sid, status="running", inbox=["first"])
    runner, sessions, fired = manager.runner, manager.db.sessions, []
    read = sessions.get_session

    def get_session(s_id, *args, **kwargs):
        row = read(s_id, *args, **kwargs)
        if s_id == sid and not fired and not manager.db.in_transaction():
            fired.append(True)  # the loop's read: a message arrives before its drain writes
            _deliver_meanwhile(manager, sid, "second")
        return row
    monkeypatch.setattr(sessions, "get_session", get_session)
    contexts = []

    async def maybe_compact(s):
        return s

    async def generate(s):  # the next model call would see this context: stop here
        contexts.append(read(sid)["context"])
        return True

    async def end_run(_sid):
        return None
    monkeypatch.setattr(runner, "_maybe_compact", maybe_compact)
    monkeypatch.setattr(runner, "_generate", generate)
    monkeypatch.setattr(runner, "_end_run", end_run)
    asyncio.run(runner._loop(sid))
    assert fired, "the loop never read the session"
    users = [m["content"] for m in contexts[0] if m["role"] == "user"]
    assert users[-2:] == ["first", "second"], users
    assert read(sid)["inbox"] == []


TOOL_CALL = {"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}


@pytest.mark.parametrize("replies, expected", [
    # A reply with a tool call: the turn sets `idle` back to 0.
    ([dict(tool_calls=[TOOL_CALL], prompt_tokens=10, completion_tokens=3)],
     {"turns": 1, "prompt_tokens": 10, "completion_tokens": 3 + 5, "idle": 0, "invalid_tool_calls": 0 + 5}),
    # An empty reply: the turn adds one to `idle` and nudges.
    ([dict(prompt_tokens=10, completion_tokens=3)],
     {"turns": 1, "prompt_tokens": 10, "completion_tokens": 3 + 5, "idle": 2, "invalid_tool_calls": 0 + 5}),
    # An HTTP 500 retried first: the turn adds one to `invalid_tool_calls` in its own copy before the call that answers.
    ([LLMError("HTTP 500", retryable=True), dict(tool_calls=[TOOL_CALL], prompt_tokens=10, completion_tokens=3)],
     {"turns": 1, "prompt_tokens": 10, "completion_tokens": 3 + 5, "idle": 0, "invalid_tool_calls": 1 + 5}),
], ids=["tool-call", "empty-reply", "http-500-retried"])
def test_model_call_keeps_a_field_written_meanwhile(tmp_path, replies, expected):
    """#1189: `_generate` reads `run` before the model call and commits the turn after it. A field another writer sets
    during the call survives; the counters it adds to meanwhile are added to, not overwritten; and the fields the turn
    itself sets (`idle`, the counters, `pending_turn_metrics`) are written."""
    class Chat:
        sid = ""

        async def __call__(self, model, messages, tools, *_args, **_kwargs):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            # During the call that answers: another writer sets a field and adds to counters this turn adds to too.
            run = manager.db.sessions.get_session(self.sid)["run"]
            manager.db.sessions.patch_run(self.sid, **{
                INTERLEAVED: True, "completion_tokens": run["completion_tokens"] + 5,
                "invalid_tool_calls": run["invalid_tool_calls"] + 5})
            return Completion(**reply)

    chat = Chat()
    manager = Manager(make_cfg(tmp_path), chat=chat)
    try:
        manager._spawn = lambda *_args, **_kwargs: None
        sid = chat.sid = manager.create("model call")["id"]
        manager.db.sessions.patch_run(sid, idle=1)
        s = manager.db.sessions.get_session(sid)
        answered = replies[-1]
        asyncio.run(manager.runner._generate(s))
        assert not replies, "the model was not called as scripted"
        run = _run(manager, sid)
        assert run.get(INTERLEAVED) is True, f"the field another writer set during the model call was lost: {sorted(run)}"
        assert {k: run[k] for k in expected} == expected
        if answered.get("tool_calls"):  # with none, the turn's metrics are emitted and taken off `run` at once
            assert run["pending_turn_metrics"]["turn"] == 1
    finally:
        manager.db.close()


def test_quota_check_keeps_a_field_written_during_the_size_await(manager):
    """#1189: `_over_quota` reads the session, awaits the workspace size, then records `workspace_mb`."""
    sid = manager.create("quota")["id"]

    class Ws:
        async def size_bytes(self):
            manager.db.sessions.patch_run(sid, **{INTERLEAVED: True})  # another writer, during the await
            return 3 * 2**20
    manager.runner.workspace = lambda _s: Ws()
    manager.runner.quota_mb = lambda _s: 1000
    assert asyncio.run(manager.runner._over_quota(sid)) is False
    run = _run(manager, sid)
    assert run.get(INTERLEAVED) is True, f"the field another writer set during the size await was lost: {sorted(run)}"
    assert run["workspace_mb"] == 3


def test_executing_mark_keeps_a_field_written_meanwhile(manager, monkeypatch):
    """#1189: `_execute` reads the session and marks the call as executing."""
    sid = manager.create("execute")["id"]
    runner = manager.runner
    runner.scheduler.holder = sid  # the session holds the slot: `_acquire` returns at once
    during = []

    async def dispatch(_sid, _s, call, _name, _args, _ws, _kit):
        during.append(_run(manager, sid))
        return "ok"
    monkeypatch.setattr(runner, "_dispatch", dispatch)
    call = {"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}
    ws = runner.workspace(manager.db.sessions.get_session(sid))
    with Interleave(manager.db, sid) as interleave:
        asyncio.run(runner._execute(sid, call, "list_files", {}, ws))
    assert interleave.fired
    assert during[0].get(INTERLEAVED) is True, f"the field another writer set was lost: {sorted(during[0])}"
    assert during[0]["executing"] == {"id": "c1", "name": "list_files"}


def test_bump_keeps_a_field_written_meanwhile(manager):
    """#1189: `_bump` adds one to a `run` counter."""
    sid = manager.create("bump")["id"]
    manager.db.sessions.patch_run(sid, invalid_tool_calls=2)
    with Interleave(manager.db, sid) as interleave:
        manager.runner._bump(sid, "invalid_tool_calls")
    _check(manager, sid, interleave, invalid_tool_calls=3)


# --- the rest of the runner's pairs (#1194) ----------------------------------------------------------------------------

class EveryRead(Interleave):
    """`Interleave` after every read of the session outside a transaction, not only the first: some of these
    functions read it several times, and the copy they write is not the first one. Each time the other writer sets a
    `run` field of its own, adds one to a counter of its own in `totals`, and applies `change` to `run` and `totals`:
    an addition to the very value the code changes."""

    def __init__(self, db, sid: str, change=lambda run, totals: None):
        super().__init__(db, sid)
        self.change, self.times = change, 0

    def _outside(self, sid: str) -> bool:
        return sid == self.sid and not self.db.in_transaction()

    def _fire(self) -> None:
        self.fired, self.times = True, self.times + 1
        get, update = self.real["get_session"], self.real["update_session"]

        def another_writer() -> None:
            row = get(self.sid)
            run, totals = dict(row["run"]), dict(row["totals"])
            run[f"{INTERLEAVED}_{self.times}"] = True
            totals[INTERLEAVED] = totals.get(INTERLEAVED, 0) + 1
            self.change(run, totals)
            update(self.sid, run=run, totals=totals)
        self.real["for_session"](self.sid).write(another_writer)

    def check(self) -> tuple[dict, dict]:
        """The session's `run` and `totals`, once nothing the other writer did is missing from them."""
        assert self.fired, "the code under test never read or wrote the session"
        row = self.db.sessions.get_session(self.sid)
        lost = [n for n in range(1, self.times + 1) if row["run"].get(f"{INTERLEAVED}_{n}") is not True]
        assert not lost, f"fields another writer set meanwhile were lost: {lost} of {self.times}"
        assert row["totals"].get(INTERLEAVED) == self.times, "an addition another writer made to totals was lost"
        return row["run"], row["totals"]


def test_turn_metrics_keep_a_field_written_meanwhile(manager, monkeypatch):
    """Pair 1: every native turn takes its pending metrics off `run` and adds its activity to `totals`."""
    sid = manager.create("metrics")["id"]
    manager.db.sessions.patch_run(sid, pending_turn_metrics={"turn": 4})
    counts = {**efficiency.turn_counts([]), "read_artifact_calls": 2}
    monkeypatch.setattr(efficiency, "turn_counts", lambda _events: counts)

    def another_count(_run, totals) -> None:
        totals["read_artifact_calls"] = totals.get("read_artifact_calls", 0) + 100
    with EveryRead(manager.db, sid, another_count) as every:
        manager.runner._emit_turn_metrics(sid)
    run, totals = every.check()
    assert "pending_turn_metrics" not in run
    assert totals["read_artifact_calls"] == 2 + 100 * every.times
    assert [e["data"]["turn"] for e in manager.db.sessions.events(sid) if e["type"] == "turn_metrics"] == [4]


def test_finish_quote_check_keeps_a_field_written_meanwhile(manager, monkeypatch):
    """Pair 2: `finish` with a quote nothing read contains marks the run's one chance to fix it."""
    monkeypatch.setattr(grounding, "ungrounded_quotes", lambda *_args: ["never said"])
    sid = manager.create("finish")["id"]
    call = {"id": "c1", "type": "function", "function": {"name": "finish", "arguments": "{}"}}
    s = manager.db.sessions.get_session(sid)
    with EveryRead(manager.db, sid) as every:
        assert asyncio.run(manager.runner._finish_call(s, call, {"answer": "He said 'never said'."}, [])) is False
    run, _ = every.check()
    assert run["quote_check"] == 1


def test_files_touched_keep_a_field_written_meanwhile(manager, monkeypatch):
    """Pair 3: `_execute` adds the file a tool wrote to the run's list."""
    sid = manager.create("execute")["id"]
    runner = manager.runner
    runner.scheduler.holder = sid  # the session holds the slot: `_acquire` returns at once

    async def dispatch(*_args):
        return "ok"
    monkeypatch.setattr(runner, "_dispatch", dispatch)
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
    ws = runner.workspace(manager.db.sessions.get_session(sid))

    def another_file(run, _totals) -> None:
        run["files_touched"] = [*(run.get("files_touched") or []), f"other-{len(run.get('files_touched') or [])}.txt"]
    with EveryRead(manager.db, sid, another_file) as every:
        asyncio.run(runner._execute(sid, call, "write_file", {"path": "a\\b.txt", "content": "hi"}, ws))
    run, _ = every.check()
    assert "a/b.txt" in run["files_touched"]
    assert len(run["files_touched"]) == every.times + 1, "a file another writer added was lost"


class Delegate:
    """A session whose workspace has a file to delegate an edit of. `propose` runs the real `_delegate_propose_inner`
    with `reply` for its model call (an exception is raised), after `on_call`."""

    def __init__(self, manager, monkeypatch, reply, on_call=lambda: None):
        self.manager, self.sid = manager, manager.create("delegate")["id"]
        self.ws = manager.runner.workspace(manager.db.sessions.get_session(self.sid))
        self.ws.files.root.mkdir(parents=True, exist_ok=True)
        (self.ws.files.root / "a.txt").write_text("one\n", encoding="utf-8")

        async def model_call(*_args, **_kwargs):
            on_call()
            if isinstance(reply, Exception):
                raise reply
            return reply
        monkeypatch.setattr(manager.runner, "_model_call", model_call)

    def propose(self) -> str:
        return asyncio.run(self.manager.runner._delegate_propose_inner(
            self.sid, {"paths": ["a.txt"], "instruction": "say two"}, self.ws))


EDIT_REPLY = ('{"summary": "says two", "edits": [{"path": "a.txt", "old_text": "one", "new_text": "two"}]}')
EDIT_KEY = "paths:a.txt"


def _another_entry(name: str, value):
    """The other writer adds an entry of its own to the dict `run[name]`, under a new key each time."""
    number = itertools.count()

    def change(run, _totals) -> None:
        run[name] = {**(run.get(name) or {}), f"other-{next(number)}": value}
    return change


def test_delegate_attempts_keep_a_field_written_meanwhile(manager, monkeypatch):
    """Pair 4: each delegation counts as an attempt before its model call, and the limit still refuses."""
    delegate = Delegate(manager, monkeypatch, LLMError("the model went away"))
    with EveryRead(manager.db, delegate.sid, _another_entry("delegate_edits", 1)) as every:
        with pytest.raises(ToolError, match="the delegate call failed"):
            delegate.propose()
    run, _ = every.check()
    assert run["delegate_edits"][EDIT_KEY] == 1
    assert len(run["delegate_edits"]) == every.times + 1, "an attempt another writer counted was lost"

    for _ in range(delegate_edit.MAX_ATTEMPTS - 1):
        with pytest.raises(ToolError, match="the delegate call failed"):
            delegate.propose()
    before = _run(manager, delegate.sid)
    with pytest.raises(ToolError, match=f"already delegated {delegate_edit.MAX_ATTEMPTS} times"):
        delegate.propose()
    assert before["delegate_edits"][EDIT_KEY] == delegate_edit.MAX_ATTEMPTS
    assert _run(manager, delegate.sid) == before, "a refused delegation writes nothing"


def test_delegate_proposal_keeps_a_field_written_meanwhile(manager, monkeypatch):
    """Pair 5: the proposal is stored after the model call, in place of an older one for the same edit."""
    started = []

    def from_the_model_call() -> None:  # the attempt count before it is pair 4's, the tokens after it pair 7's
        started.append(every.__enter__())
    delegate = Delegate(manager, monkeypatch, Completion(content=EDIT_REPLY), from_the_model_call)
    monkeypatch.setattr(manager.runner, "_add_delegate_tokens", lambda *_args: None)
    manager.db.sessions.patch_run(delegate.sid, delegate_proposals={"older": {"key": EDIT_KEY}})
    every = EveryRead(manager.db, delegate.sid, _another_entry("delegate_proposals", {"key": "another edit"}))
    try:
        delegate.propose()
    finally:
        every.__exit__()
    assert started
    run, _ = every.check()
    keys = [p["key"] for p in run["delegate_proposals"].values()]
    assert "older" not in run["delegate_proposals"] and keys.count(EDIT_KEY) == 1
    assert keys.count("another edit") == every.times, "a proposal another writer stored was lost"


def test_delegate_apply_keeps_a_field_written_meanwhile(manager, monkeypatch):
    """Pair 6: an applied proposal goes off the run with its attempts, and its files count as touched."""
    sid = manager.create("apply")["id"]
    manager.db.sessions.patch_run(sid, delegate_edits={EDIT_KEY: 2}, files_touched=["first.txt"],
                                  delegate_proposals={"p-1": {"key": EDIT_KEY, "hashes": {"a.txt": "h"}}})
    monkeypatch.setattr(delegate_edit, "apply", lambda *_args: "says two")
    manager.runner.scheduler.holder = sid  # the session holds the slot: `_acquire` returns at once
    ws = manager.runner.workspace(manager.db.sessions.get_session(sid))
    call = {"id": "c1", "type": "function", "function": {"name": "apply_delegated_edit", "arguments": "{}"}}
    proposal, attempt = _another_entry("delegate_proposals", {"key": "x"}), _another_entry("delegate_edits", 1)

    def another_edit(run, totals) -> None:
        proposal(run, totals)
        attempt(run, totals)
        run["files_touched"] = [*run["files_touched"], f"other-{len(run['files_touched'])}.txt"]
    with EveryRead(manager.db, sid, another_edit) as every:
        asyncio.run(manager.runner._execute(sid, call, "apply_delegated_edit", {"patch_id": "p-1"}, ws))
    run, _ = every.check()
    assert "p-1" not in run["delegate_proposals"] and EDIT_KEY not in run["delegate_edits"]
    assert {"first.txt", "a.txt"} <= set(run["files_touched"])
    assert (len(run["delegate_proposals"]), len(run["delegate_edits"]), len(run["files_touched"])) == (
        every.times, every.times, every.times + 2), "an entry another writer added was lost"


def test_delegate_tokens_keep_a_field_written_meanwhile(manager):
    """Pair 7: a delegate call's tokens are added to `totals` and to the tally in both `totals` and `run`."""
    sid = manager.create("tokens")["id"]

    def another_call(run, totals) -> None:
        totals["prompt_tokens"] = totals.get("prompt_tokens", 0) + 100
        for holder in (run, totals):
            tally = dict(holder.get("delegate_tokens") or {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0})
            holder["delegate_tokens"] = {**tally, "prompt_tokens": tally["prompt_tokens"] + 100,
                                         "calls": tally["calls"] + 1}
    with EveryRead(manager.db, sid, another_call) as every:
        manager.runner._add_delegate_tokens(sid, Completion(prompt_tokens=7, completion_tokens=3))
    run, totals = every.check()
    expected = {"prompt_tokens": 7 + 100 * every.times, "completion_tokens": 3, "calls": 1 + every.times}
    assert run["delegate_tokens"] == totals["delegate_tokens"] == expected
    assert (totals["prompt_tokens"], totals["completion_tokens"]) == (expected["prompt_tokens"], 3)


def test_git_baseline_keeps_a_field_written_during_the_git_call(manager, monkeypatch):
    """Pair 8: the run's start reads the session, runs `git status`, then records the baseline."""
    sid = manager.create("baseline")["id"]
    baseline = {"head": "abc123", "dirty": {}}

    def snapshot(_root):
        manager.db.sessions.patch_run(sid, **{INTERLEAVED: True})  # another writer, while git runs
        return baseline
    monkeypatch.setattr(agent_state, "snapshot_git_baseline", snapshot)
    with EveryRead(manager.db, sid) as every:
        manager.runner._snapshot_git_baseline(sid)
    run, _ = every.check()
    assert run.get(INTERLEAVED) is True, "the field another writer set during the git call was lost"
    assert run["git_baseline"] == baseline


# --- patch_run itself -------------------------------------------------------------------------------------------------

def _row(sid: str, app_id: str = "", run: dict | None = None) -> dict:
    now = time.time()
    return {"id": sid, "project": "scratch", "target": "tower", "model": "fake", "title": sid, "status": "done",
            "workspace": "", "created_at": now, "updated_at": now, "context": [], "app_id": app_id,
            "owner_id": "owner", "run": run if run is not None else {"turns": 2, "notes": "keep", "stale": 1}}


def test_patch_run_merges_unset_run_removes_and_both_return_the_new_run(tmp_path):
    db = Database(tmp_path / "harness.sqlite3")
    try:
        db.sessions.insert_session(_row("s-1"))
        assert db.sessions.patch_run("s-1", turns=3, rate_limits={"utilization": 0.5}) == {
            "turns": 3, "notes": "keep", "stale": 1, "rate_limits": {"utilization": 0.5}}
        assert db.sessions.unset_run("s-1", "stale", "never-there") == {
            "turns": 3, "notes": "keep", "rate_limits": {"utilization": 0.5}}
        assert db.sessions.get_session("s-1")["run"] == {"turns": 3, "notes": "keep", "rate_limits": {"utilization": 0.5}}
        assert db.sessions.patch_run("missing", turns=1) is None  # a session that is gone: nothing written, no error
        assert db.sessions.unset_run("missing", "turns") is None

        def one_transaction() -> None:  # nested in a write it joins that transaction
            db.sessions.patch_run("s-1", a=1)
            db.sessions.patch_run("s-1", b=2)
        db.write(one_transaction)
        run = db.sessions.get_session("s-1")["run"]
        assert (run["a"], run["b"], run["turns"]) == (1, 2, 3)
    finally:
        db.close()


def test_patch_run_goes_to_the_app_store_and_never_to_an_erased_session(tmp_path):
    stores = SessionStores(Database(tmp_path / "harness.sqlite3"), tmp_path / "apps")
    try:
        stores.sessions.insert_session(_row("app-sess", app_id="k-app1"))
        stores.sessions.insert_session(_row("web-sess"))
        stores.sessions.patch_run("app-sess", turns=9)
        stores.sessions.patch_run("web-sess", turns=7)
        assert stores.sessions.get_session("app-sess")["run"]["turns"] == 9
        assert stores.sessions.get_session("web-sess")["run"]["turns"] == 7
        assert stores.main.sessions.get_session("app-sess") is None  # the App's row lives in its own store only
        stores.sessions.delete_session("app-sess")
        with pytest.raises(sqlite3.ProgrammingError):
            stores.sessions.patch_run("app-sess", turns=10)
    finally:
        stores.close()


class AfterTheRead:
    """While active, the first read of session `sid` through `SessionStore.get_session` lets another writer job set
    `run[INTERLEAVED]` as soon as the database allows (`Database.after_commit`): at once if the read is outside a
    writer transaction, or else right after that transaction commits. A write whose read is in the same transaction
    keeps the field; one that read on a pooled reader, or in an earlier transaction, writes over it."""

    def __init__(self, db: Database, sid: str):
        self.db, self.sid, self.fired = db, sid, False

    def __enter__(self):  # on the SessionStore, where the primitive reads (#992)
        self.read = self.db.sessions.get_session
        self.db.sessions.get_session = self._get_session
        return self

    def __exit__(self, *exc):
        self.db.sessions.__dict__.pop("get_session", None)

    def _get_session(self, sid, *args, **kwargs):
        row = self.read(sid, *args, **kwargs)
        if sid == self.sid and not self.fired:
            self.fired = True
            self.db.after_commit(lambda: self.db.write(self._another_writer))
        return row

    def _another_writer(self) -> None:  # a read and a write in one transaction: it loses nothing itself
        run = dict(self.read(self.sid)["run"])
        run[INTERLEAVED] = True
        self.db.sessions.update_session(self.sid, run=run)


@pytest.mark.parametrize("call, expected", [
    (methodcaller("patch_run", "s-1", turns=3), {"turns": 3, "notes": "keep", "stale": 1}),
    (methodcaller("unset_run", "s-1", "stale"), {"turns": 2, "notes": "keep"}),
    (methodcaller("bump_run", "s-1", turns=1, fresh=2), {"turns": 3, "notes": "keep", "stale": 1, "fresh": 2}),
], ids=["patch_run", "unset_run", "bump_run"])
def test_a_field_another_writer_commits_after_the_primitive_reads_survives(tmp_path, call, expected):
    """`patch_run`, `unset_run` and `bump_run` themselves (#991, #1189): the read of the session and the write of `run` are one writer
    transaction, so another writer's field lands after the write, never between the two. Each case fails if its
    primitive loses the transaction wrapper or reads outside the transaction it writes in."""
    db = Database(tmp_path / "harness.sqlite3")
    try:
        db.sessions.insert_session(_row("s-1"))
        with AfterTheRead(db, "s-1") as after:
            assert call(db.sessions) == expected
        assert after.fired, "the primitive never read the session through SessionStore.get_session"
        run = db.sessions.get_session("s-1")["run"]
        assert run.get(INTERLEAVED) is True, f"the field another writer committed after the read was lost: {run}"
        assert run == {**expected, INTERLEAVED: True}
    finally:
        db.close()


# --- the source audit -------------------------------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ("harness", "harness_modules")


def _spread(node) -> bool:
    """A dict display with a `**` entry: a copy of another dict with some keys set."""
    return isinstance(node, ast.Dict) and any(key is None for key in node.keys)


def _spreads_run(node) -> bool:
    """A dict display that copies a `run` (`{**s["run"], ...}`, `{**run, ...}`) with some keys set."""
    return _spread(node) and any(key is None and "run" in ast.unparse(value)
                                 for key, value in zip(node.keys, node.values, strict=True))


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _own_nodes(function):
    """The nodes of `function` itself, without those of the functions defined in it."""
    todo = list(ast.iter_child_nodes(function))
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, FUNCTIONS):
            todo += ast.iter_child_nodes(node)


def _is_job(function, parent) -> bool:
    """Whether `function` runs as one writer transaction: a store method marked `_writes`, or a function that the one
    around it hands by name to `write` or `awrite`."""
    if any(isinstance(d, ast.Name) and d.id == "_writes" for d in function.decorator_list):
        return True
    return parent is not None and any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("write", "awrite")
        and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == function.name
        for node in _own_nodes(parent))


def _bound(function, name: str) -> list[ast.expr]:
    """The values `function` itself assigns to `name`."""
    values = []
    for node in _own_nodes(function):
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) else [])
        if any(isinstance(n, ast.Name) and n.id == name for target in targets
               for n in (target.elts if isinstance(target, ast.Tuple) else [target])) and node.value is not None:
            values.append(node.value)
    return values


def _reads_session(node) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get_session"
               for n in ast.walk(node))


def _row_of_run(node):
    """`row` when `node` is `row["run"]` or `row.get("run")`, else None."""
    if isinstance(node, ast.Subscript):
        key, row = node.slice, node.value
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        key, row = node.args[0], node.func.value
    else:
        return None
    return row if isinstance(key, ast.Constant) and key.value == "run" else None


def _stale_run(node, chain: list, jobs: list[bool], seen: frozenset = frozenset()) -> bool:
    """Whether the value `node`, in the innermost function of `chain`, holds a session's `run` read outside the writer
    job it is in (or outside any): followed through the names it was assigned to, in this function and those around
    it. A `run` that came in as a parameter, and a new run (`new_run(...)`), are not such a copy."""
    in_job = any(jobs)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "new_run":
        return False
    row = _row_of_run(node)
    if row is not None:
        fresh = _reads_session(row) or (isinstance(row, ast.Name) and any(
            _reads_session(value) for function in chain[jobs.index(True) if in_job else 0:]
            for value in _bound(function, row.id)))
        return not (in_job and fresh)
    if isinstance(node, ast.Name) and node.id not in seen:
        for depth in range(len(chain), 0, -1):
            values = _bound(chain[depth - 1], node.id)
            if values:
                return any(_stale_run(v, chain[:depth], jobs[:depth], seen | {node.id}) for v in values)
        return False
    return any(_stale_run(child, chain, jobs, seen) for child in ast.iter_child_nodes(node))


def _stale_writes(tree: ast.AST) -> list[tuple[str, int]]:
    """Where a whole `run` read outside the writer job is passed as `run=` (#1194)."""
    found: list[tuple[str, int]] = []

    def visit(node, chain: list, jobs: list[bool]) -> None:
        if isinstance(node, FUNCTIONS):
            jobs = [*jobs, _is_job(node, chain[-1] if chain else None)]
            chain = [*chain, node]
        elif isinstance(node, ast.Call) and chain:
            found.extend((chain[-1].name, node.lineno) for keyword in node.keywords
                         if keyword.arg == "run" and _stale_run(keyword.value, chain, jobs))
        for child in ast.iter_child_nodes(node):
            visit(child, chain, jobs)
    visit(tree, [], [])
    return found


def _run_rewrites(tree: ast.AST) -> list[tuple[str, int]]:
    """Where a function writes `run` from a copy: `run={**...}`, `"run": {**...}`, a name holding a spread copy of
    a run that is then passed as `run=`, or a whole `run` read outside the writer job that writes it."""
    found: list[tuple[str, int]] = []

    def scan(function, name: str) -> None:
        copies = {target.id for node in ast.walk(function) if isinstance(node, ast.Assign) and _spreads_run(node.value)
                  for target in node.targets if isinstance(target, ast.Name)}
        for node in ast.walk(function):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "run" and (_spread(keyword.value) or (
                            isinstance(keyword.value, ast.Name) and keyword.value.id in copies)):
                        found.append((name, node.lineno))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "run" and _spread(value):
                        found.append((name, node.lineno))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scan(node, node.name)
    return sorted({*found, *_stale_writes(tree)})


def _scan() -> list[str]:
    hits = []
    for top in SOURCES:
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            hits += [f"{rel}:{line} ({name})" for name, line in _run_rewrites(ast.parse(path.read_text("utf-8")))]
    return hits


def test_no_code_rewrites_run_from_a_copy():
    """#991: every write of some of `run`'s fields goes through `SessionStore.patch_run`, which merges them into the row
    inside one writer transaction. A whole-value write built from a spread copy of `run` would overwrite whatever
    another write committed after that copy was read."""
    assert _scan() == [], "write these fields with db.sessions.patch_run(sid, **fields) instead"


def test_the_audit_flags_each_form_of_a_rewrite_from_a_copy():
    def scan(source: str) -> list[int]:
        return [line for _name, line in _run_rewrites(ast.parse(source))]

    assert scan("def f(db, s):\n    db.update_session(s['id'], run={**s['run'], 'x': 1})\n") == [2]
    assert scan("def f(db, sid, run):\n    marked = {'status': 'x', 'run': {**run, 'y': 2}}\n") == [2]
    assert scan("def f(db, s):\n    run = {**s['run'], 'x': 1}\n    db.update_session(s['id'], run=run)\n") == [3]
    assert scan("def f(db, sid):\n    db.patch_run(sid, x=1)\n") == []
    assert scan("def f(db, sid, run):\n    db.update_session(sid, run=run)\n") == []  # not a copy it made
    assert scan("def f(e):\n    return {**e, 'data': {}}\n") == []


READ_BEFORE_THE_JOB = """
def f(db, sid):
    run = db.get_session(sid)["run"]
    run["x"] = 1
    def job():
        db.update_session(sid, run=run)
    db.write(job)
"""
READ_IN_THE_JOB = """
def f(db, sid):
    def job():
        run = db.get_session(sid)["run"]
        run["x"] = 1
        db.update_session(sid, run=run)
    db.write(job)
"""


@pytest.mark.parametrize("flagged, source", [
    (True, READ_BEFORE_THE_JOB),
    (False, READ_IN_THE_JOB),
    (True, READ_IN_THE_JOB.replace("db.write(job)", "job()")),  # never handed to the writer: no transaction
    (True, "def f(db, sid):\n    run = db.get_session(sid)['run']\n    db.update_session(sid, run=run)\n"),
    (True, "def f(db, sid):\n    s = db.get_session(sid)\n    run = s['run']\n    db.update_session(sid, run=run)\n"),
    (True, "def f(db, sid):\n    db.update_session(sid, run=db.get_session(sid)['run'])\n"),
    (True, "def f(db, s):\n    run = dict(s.get('run') or {})\n    db.update_session(s['id'], run=run)\n"),
    # `emit_turn_metrics` as it was: a filtered copy
    (True, "def f(db, s):\n    run = {k: v for k, v in s['run'].items() if k != 'x'}\n    db.update_session(1, run=run)\n"),
    # a job that reads the row but writes the copy from before it
    (True, READ_BEFORE_THE_JOB.replace("    def job():\n", "    def job():\n        s = db.get_session(sid)\n")),
    # a job that takes `run` from a row read before it
    (True, "def f(db, s):\n    def job():\n        run = s['run']\n        db.update_session(1, run=run)\n    db.write(job)\n"),
    (False, "@_writes\ndef f(self, sid):\n    current = self.get_session(sid)\n    run = dict(current.get('run') or {})\n"
            "    self.update_session(sid, run=run)\n"),
    (False, "def f(db, sid, run):\n    db.update_session(sid, run=run)\n"),
    (False, "def f(db, s):\n    run = new_run(carry=s['run'])\n    db.update_session(s['id'], run=run)\n"),
], ids=["before-the-job", "in-the-job", "not-a-job", "no-job", "through-the-row", "inline", "copied", "filtered",
        "job-reads-but-writes-the-copy", "row-from-before-the-job", "store-method", "parameter", "new-run"])
def test_the_audit_flags_a_whole_run_read_outside_its_writer_job(flagged, source):
    """#1194: the read and the whole-value write must be one writer transaction."""
    assert bool(_run_rewrites(ast.parse(source))) is flagged
