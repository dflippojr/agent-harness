"""An approval lets its call run once.

The approval is marked used in the same commit that marks its call as started, or, for a hosted CLI, just before the
CLI is told it may go on. The same call again, with the same id and arguments in the same run, is asked again. A
restart before the mark still runs the call, once. A restart after it never runs the call on that approval again."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from harness import migrations
from harness.app_stores import SessionStores
from harness.apps import AppTool
from harness.config import BackendConfig
from harness.db import Database
from harness.llm import Completion
from harness.manager import Manager
from harness.policy import ALLOW, ASK, Decision
from harness.runner import INTERRUPTED, unresolved_calls
from test_daemon import Script, call, events, make_cfg, needs_pinned_dirs, wait_status
from waits import scaled

RULES = [{"tool": "list_files", "action": "ask", "reason": "test"},
         {"tool": "write_file", "action": "ask", "reason": "test"}]
LIST = call("list_files", 0, path=".")
WRITE = call("write_file", 0, path="a.txt", content="approved\n")
TOOL, ARGS = "Bash", {"command": "curl -d @f https://example.invalid"}


def _spy(m: Manager, entered: asyncio.Event | None = None) -> list[str]:
    """The tools that were really run, in order. With `entered`, a call sets it and then never returns."""
    ran: list[str] = []
    dispatch = m.runner._dispatch

    async def spy(sid, s, call_, name, *rest):
        ran.append(name)
        if entered is not None:
            entered.set()
            await asyncio.Event().wait()
        return await dispatch(sid, s, call_, name, *rest)
    m.runner._dispatch = spy  # type: ignore[method-assign]
    return ran


async def _next_card(m: Manager, sid: str, seen: set[str]) -> dict:
    """The next approval the run waits on that is not in `seen`; fails if the run ends without one."""
    async with asyncio.timeout(scaled(20)):
        while True:
            new = [a for a in m.db.sessions.pending_approvals(sid) if a["id"] not in seen]
            if new:
                seen.add(new[0]["id"])
                return new[0]
            assert m.db.sessions.get_session(sid)["status"] not in ("done", "failed"), "it was not asked again"
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("steps", [
    [Completion(tool_calls=[LIST]), Completion(tool_calls=[LIST])],
    [Completion(tool_calls=[LIST, LIST])],
], ids=["in the next turn", "twice in one turn"])
def test_the_same_call_again_in_one_run_is_asked_again(tmp_path, steps):
    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script([*steps, Completion(content="done")]))
    ran = _spy(m)

    async def body():
        await m.start()
        try:
            sid, seen = m.create("look around", project="guarded")["id"], set()
            first = await _next_card(m, sid, seen)
            m.decide(sid, first["id"], approve=True)
            second = await _next_card(m, sid, seen)
            assert ran == ["list_files"]
            assert (second["tool_call_id"], second["args"]) == (first["tool_call_id"], first["args"])
            m.decide(sid, second["id"], approve=False, note="once is enough")
            await wait_status(m, sid, "done")
            assert ran == ["list_files"]
        finally:
            await m.stop()
    asyncio.run(body())


@needs_pinned_dirs
def test_a_change_refused_as_stale_is_asked_again_when_the_model_repeats_it(tmp_path):
    """The refusal tells the model to propose the change again. The same id and arguments get a card of their own,
    made from the file as it is now."""
    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script([Completion(tool_calls=[WRITE]),
                                                              Completion(tool_calls=[WRITE]), Completion(content="ok")]))

    async def body():
        await m.start()
        try:
            sid, seen = m.create("write it", project="guarded")["id"], set()
            first = await _next_card(m, sid, seen)
            target = m.runner.workspace(m.db.sessions.get_session(sid)).root / "a.txt"
            target.write_text("someone else's\n", encoding="utf-8")
            m.decide(sid, first["id"], approve=True)
            second = await _next_card(m, sid, seen)
            assert target.read_text(encoding="utf-8") == "someone else's\n"
            assert "-someone else's" in second["detail"] and "-someone else's" not in first["detail"]
            m.decide(sid, second["id"], approve=True)
            await wait_status(m, sid, "done")
            assert target.read_text(encoding="utf-8") == "approved\n"
            assert [e["ok"] for e in events(m, sid, "tool_result")] == [False, True]
        finally:
            await m.stop()
    asyncio.run(body())


async def _stopped_with_an_approved_call(cfg, started: bool) -> tuple[str, str]:
    """A run whose call was approved, then the Server stopped: just before the call started, or while it ran."""
    m = Manager(cfg, chat=Script([Completion(tool_calls=[LIST])]))
    reached = asyncio.Event()
    _spy(m, reached)
    if not started:
        async def execute(*_args, **_kwargs):
            reached.set()
            await asyncio.Event().wait()
        m.runner._execute = execute  # type: ignore[method-assign]
    await m.start()
    try:
        sid = m.create("look around", project="guarded")["id"]
        aid = (await _next_card(m, sid, set()))["id"]
        m.decide(sid, aid, approve=True)
        await asyncio.wait_for(reached.wait(), scaled(20))
        return sid, aid
    finally:
        await m.stop()
        m.db.close()


@pytest.mark.parametrize("started", [False, True], ids=["before it started", "after it started"])
def test_a_restart_runs_an_approved_call_at_most_once(tmp_path, started):
    cfg = make_cfg(tmp_path, rules=RULES)

    async def body():
        sid, aid = await _stopped_with_an_approved_call(cfg, started)
        # The first reply after the restart repeats the call: whatever the restart made of it, that is one more call.
        m = Manager(cfg, chat=Script([Completion(content="unused"), Completion(tool_calls=[LIST]),
                                      Completion(content="done")]))
        ran = _spy(m)
        await m.start()
        try:
            again = await _next_card(m, sid, {aid})
            assert ran == ([] if started else ["list_files"])
            [result] = [x for x in m.db.sessions.get_session(sid)["context"] if x["role"] == "tool"]
            assert (result["content"] == INTERRUPTED) is started
            m.decide(sid, again["id"], approve=False)
            await wait_status(m, sid, "done")
            assert len(ran) == (0 if started else 1)
        finally:
            await m.stop()
    asyncio.run(body())


def test_a_denial_holds_for_the_same_call_without_another_card(tmp_path):
    m = Manager(make_cfg(tmp_path, rules=RULES), chat=Script([Completion(tool_calls=[LIST]),
                                                              Completion(tool_calls=[LIST]), Completion(content="ok")]))
    ran = _spy(m)

    async def body():
        await m.start()
        try:
            sid = m.create("look around", project="guarded")["id"]
            m.decide(sid, (await _next_card(m, sid, set()))["id"], approve=False)
            await wait_status(m, sid, "done")
            assert ran == [] and [a["status"] for a in m.db.sessions.approvals(sid)] == ["denied"]
            assert [e["ok"] for e in events(m, sid, "tool_result")] == [False, False]
        finally:
            await m.stop()
    asyncio.run(body())


@needs_pinned_dirs
def test_a_call_the_policy_allows_is_not_held_to_a_used_approval(tmp_path):
    """The rule was changed to allow after the first write: the repeated one runs as any allowed write does."""
    cfg = make_cfg(tmp_path, rules=RULES)
    m = Manager(cfg, chat=Script([Completion(tool_calls=[WRITE]), Completion(tool_calls=[WRITE]),
                                  Completion(content="ok")]))

    async def body():
        await m.start()
        try:
            sid = m.create("write it", project="guarded")["id"]
            card = await _next_card(m, sid, set())
            asked = []

            def decide_rules(s, name, args, policy=None, budget=None):
                asked.append(name)
                return Decision(ALLOW, "the rule was changed")
            m.runner._decide_rules = decide_rules  # type: ignore[method-assign]
            m.decide(sid, card["id"], approve=True)
            await wait_status(m, sid, "done")
            assert asked == ["write_file"], "the second call was not decided by the policy"
            assert [e["ok"] for e in events(m, sid, "tool_result")] == [True, True]
        finally:
            await m.stop()
    asyncio.run(body())


# The mark itself, and a hosted CLI's requests
def _session(sessions, sid: str, **fields) -> None:
    sessions.insert_session({"id": sid, "title": "t", "project": "p", "target": "tower", "model": "m",
                             "backend": "claude", "status": "running", "workspace": "", "created_at": 1.0,
                             "updated_at": 1.0, "context": [], "run": {"run_id": "r-" + sid}, **fields})


def _approval(sessions, sid: str, aid: str, status: str, call_id: str = "toolu-1") -> None:
    sessions.insert_approval({"id": aid, "session_id": sid, "tool_call_id": call_id, "tool": TOOL, "args": ARGS,
                              "reason": "asks", "status": status})


def test_only_one_caller_can_use_an_approval_and_only_an_approved_one(tmp_path):
    main = Database(tmp_path / "harness.sqlite3")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        for sid, fields in (("s-web", {}), ("s-app", {"app_id": "shop"})):  # an App's session lives in its own store
            _session(stores.sessions, sid, **fields)
            for status in ("approved", "pending", "denied", "cancelled"):
                _approval(stores.sessions, sid, f"{sid}-{status}", status)
            used = [stores.sessions.use_approval(sid, f"{sid}-{status}")
                    for status in ("approved", "approved", "pending", "denied", "cancelled")]
            assert used == [True, False, False, False, False]
            assert stores.sessions.get_approval(f"{sid}-approved")["status"] == "approved"  # what the owner decided
        assert stores.sessions.use_approval("s-web", "s-app-approved") is False
    finally:
        stores.close()


class _AskAll:
    def decide(self, name, args, budget=None):
        return Decision(ASK, "asks")

    def fingerprint(self):
        return "ask-all"


class _FakeCli:
    def __init__(self):
        self.answers: list[tuple[str, str]] = []

    async def respond_permission(self, request_id, behavior, args, message=""):
        self.answers.append((request_id, behavior))


@pytest.fixture
def hosted(tmp_path):
    m = Manager(make_cfg(tmp_path))
    m.runner.policy = lambda s: _AskAll()
    _session(m.db.sessions, "s1")
    yield m
    m.db.close()


REQUEST = {"tool_name": TOOL, "input": ARGS, "tool_use_id": "toolu-1"}


def _decide(m: Manager, approval: dict, status: str) -> None:
    m.db.sessions.decide_approval(approval["id"], status, "")
    m.runner.approval_events[approval["id"]].set()


async def _waiting_card(m: Manager, seen: set[str]) -> dict:
    card = await _next_card(m, "s1", seen)
    async with asyncio.timeout(scaled(10)):
        while card["id"] not in m.runner.approval_events:
            await asyncio.sleep(0.01)
    return card


def test_a_hosted_request_repeated_after_it_was_allowed_is_asked_again(hosted):
    _approval(hosted.db.sessions, "s1", "a-1", "approved")  # approved, not used: a restart came before the answer
    cli = _FakeCli()

    async def body():
        await hosted.runner._authorize_cli("s1", cli, "r1", REQUEST)
        assert cli.answers == [("r1", "allow")]
        task = asyncio.create_task(hosted.runner._authorize_cli("s1", cli, "r2", REQUEST))
        card = await _waiting_card(hosted, {"a-1"})
        assert cli.answers == [("r1", "allow")], "allowed again on the used approval"
        assert card["tool_call_id"] == "toolu-1"  # the newest approval of the id is this request's
        _decide(hosted, card, "denied")
        await asyncio.wait_for(task, scaled(10))
        assert cli.answers == [("r1", "allow"), ("r2", "deny")]
    asyncio.run(body())


def test_two_hosted_requests_waiting_on_one_card_do_not_both_run_on_it(hosted):
    cli = _FakeCli()

    async def body():
        seen: set[str] = set()
        first = asyncio.create_task(hosted.runner._authorize_cli("s1", cli, "r1", REQUEST))
        card = await _waiting_card(hosted, seen)
        second = asyncio.create_task(hosted.runner._authorize_cli("s1", cli, "r2", REQUEST))
        await asyncio.sleep(0.05)  # it joins the wait on the same card
        _decide(hosted, card, "approved")
        again = await _waiting_card(hosted, seen)
        assert [behavior for _, behavior in cli.answers] == ["allow"]
        _decide(hosted, again, "denied")
        await asyncio.wait_for(asyncio.gather(first, second), scaled(10))
        assert sorted(behavior for _, behavior in cli.answers) == ["allow", "deny"]
    asyncio.run(body())


def test_a_denied_hosted_request_sent_again_stays_denied_without_a_card(hosted):
    _approval(hosted.db.sessions, "s1", "a-1", "denied")
    cli = _FakeCli()
    for request_id in ("r1", "r2"):
        asyncio.run(asyncio.wait_for(hosted.runner._authorize_cli("s1", cli, request_id, REQUEST), scaled(10)))
    assert cli.answers == [("r1", "deny"), ("r2", "deny")]
    assert [a["id"] for a in hosted.db.sessions.approvals("s1")] == ["a-1"]


def _split_session(tmp_path) -> Manager:
    """A hosted session in split mode: its CLI asks, then calls the harness's own file tools over MCP."""
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", tool_mode="split")
    m = Manager(cfg)
    m.runner.policy = lambda s: _AskAll()
    root = tmp_path / "split"
    root.mkdir()
    _session(m.db.sessions, "s1", project="scratch", model="claude-opus-5", workspace=str(root))
    return m


async def _split_ask(m: Manager, cli: _FakeCli, request_id: str, args: dict, seen: set[str], status: str) -> dict:
    task = asyncio.create_task(m.runner._authorize_cli("s1", cli, request_id, {
        "tool_name": "mcp__harness__write_file", "input": args, "tool_use_id": "toolu-1"}))
    card = await _waiting_card(m, seen)
    _decide(m, card, status)
    await asyncio.wait_for(task, scaled(10))
    return card


@needs_pinned_dirs
def test_a_split_mode_call_runs_once_per_approval(tmp_path):
    """The CLI's request and the tool call it leads to are one call: they share one approval, which then is used."""
    m = _split_session(tmp_path)
    cli, args, seen = _FakeCli(), {"path": "a.txt", "content": "approved\n"}, set()

    async def body():
        await _split_ask(m, cli, "r1", args, seen, "approved")
        text, ok = await m.runner.mcp_call("s1", "write_file", args, "toolu-1")
        assert ok, text
        target = m.runner.split_workspace(m.db.sessions.get_session("s1")).root / "a.txt"
        assert target.read_text(encoding="utf-8") == "approved\n"
        assert (await m.runner.mcp_call("s1", "write_file", args, "toolu-1"))[1] is False
        target.write_text("newer\n", encoding="utf-8")
        await _split_ask(m, cli, "r2", args, seen, "denied")
        assert cli.answers == [("r1", "allow"), ("r2", "deny")]
        assert (await m.runner.mcp_call("s1", "write_file", args, "toolu-1"))[1] is False
        assert target.read_text(encoding="utf-8") == "newer\n"
    try:
        asyncio.run(body())
    finally:
        m.db.close()


@needs_pinned_dirs
def test_a_split_mode_change_refused_as_stale_is_asked_again(tmp_path):
    m = _split_session(tmp_path)
    cli, args, seen = _FakeCli(), {"path": "a.txt", "content": "approved\n"}, set()

    async def body():
        target = m.runner.split_workspace(m.db.sessions.get_session("s1")).root / "a.txt"
        await _split_ask(m, cli, "r1", args, seen, "approved")
        target.write_text("someone else's\n", encoding="utf-8")
        text, ok = await m.runner.mcp_call("s1", "write_file", args, "toolu-1")
        assert not ok and "changed after" in text
        card = await _split_ask(m, cli, "r2", args, seen, "approved")
        assert "-someone else's" in card["detail"]
        text, ok = await m.runner.mcp_call("s1", "write_file", args, "toolu-1")
        assert ok, text
        assert target.read_text(encoding="utf-8") == "approved\n"
    try:
        asyncio.run(body())
    finally:
        m.db.close()


def test_an_approval_given_before_the_update_counts_as_used(tmp_path):
    """The store cannot say which of them already let their call run, so the call is asked again. A card nobody has
    answered yet can still be approved, and its call then runs."""
    path = tmp_path / "harness.sqlite3"
    steps = migrations.discover()
    old = Database(path, migrations=[step for step in steps if step[0] <= 68])
    try:
        for sid, status in (("s1", "approved"), ("s2", "pending"), ("s3", "denied")):
            now = time.time()
            old.conn.execute("INSERT INTO sessions (id, title, project, target, model, backend, status, workspace, "
                             "created_at, updated_at, context, run) VALUES (?, 't', 'p', 'tower', 'm', 'local', "
                             "'running', '', ?, ?, '[]', ?)", (sid, now, now, json.dumps({"run_id": "r-" + sid})))
            old.conn.execute("INSERT INTO approvals (id, session_id, tool_call_id, tool, args, reason, detail, status, "
                             "note, created_at, token, run_id) VALUES (?, ?, 'c1', ?, ?, 'asks', '', ?, '', ?, '', ?)",
                             ("a-" + sid, sid, TOOL, json.dumps(ARGS), status, now, "r-" + sid))
    finally:
        old.close()
    db = Database(path)
    try:
        found = {sid: db.sessions.approval_for_exact_call(sid, "c1", TOOL, ARGS) for sid in ("s1", "s2", "s3")}
        assert {sid: (a["status"], a["used_at"] is not None) for sid, a in found.items()} == {
            "s1": ("approved", True), "s2": ("pending", False), "s3": ("denied", False)}
        assert db.sessions.use_approval("s1", "a-s1") is False
        assert db.sessions.decide_approval("a-s2", "approved", "")
        assert db.sessions.use_approval("s2", "a-s2") is True
    finally:
        db.close()


# An App's tool: the App knows a call by its call id, so another call needs an id of its own there.
PAY = {"name": "pay", "description": "Pay an amount", "timeout_seconds": 60,
       "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}
REFUND = {**PAY, "name": "refund"}


async def _app_call(m: Manager, seen: set[str], timeout: float = 10) -> dict:
    """The next call that waits for the App and is not in `seen`."""
    async with asyncio.timeout(scaled(timeout)):
        while True:
            new = [c for c in m.db.sessions.app_tool_calls("s1", "pending") if c["call_id"] not in seen]
            if new:
                seen.add(new[0]["call_id"])
                return new[0]
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("second", [("pay", {"n": 2}), ("pay", {"n": 1}), ("refund", {"n": 1})],
                         ids=["other arguments", "the same call again", "another tool"])
def test_an_app_gets_every_call_also_when_the_call_id_is_reused(hosted, second):
    m, s = hosted, {"id": "s1", "app_tools": [PAY, REFUND]}

    async def body():
        seen: set[str] = set()
        for name, args in (("pay", {"n": 1}), second):
            task = asyncio.create_task(m.app_tools.call(s, "c1", name, args))
            asked = await _app_call(m, seen)
            assert (asked["name"], asked["args"]) == (name, args)
            assert m.app_tools.submit("s1", asked["call_id"], f"{name} {args['n']} done", True)
            assert await asyncio.wait_for(task, scaled(10)) == f"{name} {args['n']} done"
        told = [e["data"] for e in m.db.sessions.events("s1") if e["type"] == "app_tool_call"]
        assert [(e["name"], e["args"]) for e in told] == [("pay", {"n": 1}), second]
        assert told[0]["call_id"] == "c1" and told[1]["call_id"] != "c1"
    asyncio.run(body())


@pytest.mark.parametrize("args", [{"n": 1}, {"n": 2}], ids=["the same arguments", "other arguments"])
def test_two_app_calls_with_one_id_at_the_same_time_are_two_calls(hosted, args):
    m, s = hosted, {"id": "s1", "app_tools": [PAY]}

    async def body():
        seen: set[str] = set()
        one = asyncio.create_task(m.app_tools.call(s, "c1", "pay", {"n": 1}))
        first = await _app_call(m, seen)
        two = asyncio.create_task(m.app_tools.call(s, "c1", "pay", args))
        second = await _app_call(m, seen)
        assert second["args"] == args
        assert m.app_tools.submit("s1", second["call_id"], "second", True)
        assert m.app_tools.submit("s1", first["call_id"], "first", True)
        assert await asyncio.wait_for(asyncio.gather(one, two), scaled(10)) == ["first", "second"]
    asyncio.run(body())


async def _hosted_app_call(m: Manager, call_id: str = "c1") -> asyncio.Task:
    """A hosted CLI's call of the App's tool, as the MCP endpoint makes it; returns once it waits for the App."""
    s = {**m.db.sessions.get_session("s1"), "app_tools": [PAY]}
    task = asyncio.create_task(m.runner._dispatch_mcp(s, call_id, "pay", {"n": 1}))
    async with asyncio.timeout(scaled(10)):
        while not task.done() and not any(key.startswith("s1:") for key in m.app_tools._events):
            await asyncio.sleep(0.01)
    return task


async def _cut_off(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _calls(m: Manager, sid: str = "s1") -> list[tuple[str, str]]:
    return [(c["call_id"], c["status"]) for c in m.db.sessions.app_tool_calls(sid)]


@pytest.mark.parametrize("answered", ["while it waits again", "before it is made again"])
def test_a_hosted_app_call_cut_off_in_its_run_is_still_the_same_call(hosted, answered):
    """A CLI that goes on after a restart makes its request again. The App may be working on it already, or have
    answered it meanwhile, so it is not made a second time."""
    async def body():
        await _cut_off(await _hosted_app_call(hosted))
        if answered == "before it is made again":
            assert hosted.app_tools.submit("s1", "c1", "paid", True)
            again = await _hosted_app_call(hosted)
        else:
            again = await _hosted_app_call(hosted)
            assert hosted.app_tools.submit("s1", "c1", "paid", True)
        assert await asyncio.wait_for(again, scaled(10)) == "paid"
        assert _calls(hosted) == [("c1", "done")]
        third = await _hosted_app_call(hosted)  # that answer was given: this is another call
        assert len(_calls(hosted)) == 2 and not third.done()
        await _cut_off(third)
    asyncio.run(body())


@pytest.mark.parametrize(("why", "answered"), [("a later run", False), ("a later run", True), ("past its timeout", False)],
                         ids=["open in an earlier run", "answered after an earlier run", "past its timeout"])
def test_an_app_call_left_by_an_earlier_run_does_not_swallow_a_new_one(hosted, why, answered):
    m = hosted

    async def body():
        await _cut_off(await _hosted_app_call(m))
        if answered:
            assert m.app_tools.submit("s1", "c1", "the old answer", True)
        now = time.time()
        if why == "a later run":
            m.db.sessions.update_session("s1", run={"run_id": "r2", "started_at": now + 0.001})
        else:
            made = now - PAY["timeout_seconds"] - 1
            assert m.db.web.write(lambda: m.db.web.conn.execute("UPDATE app_tool_calls SET created_at = ?",
                                                                 (made,)).rowcount) == 1
        task = await _hosted_app_call(m)
        [(old, status), (new, waiting)] = _calls(m)
        assert (old, status, waiting) == ("c1", "done" if answered else "expired", "pending") and new != "c1"
        assert not m.app_tools.submit("s1", "c1", "late", True)  # the App can't answer the old one any more
        assert m.app_tools.submit("s1", new, "paid", True)
        assert await asyncio.wait_for(task, scaled(10)) == "paid"
    asyncio.run(body())


@pytest.mark.parametrize("cut", ["cancelled", "restarted"])
def test_an_app_gets_a_call_that_was_approved_after_an_earlier_one_was_cut_off(tmp_path, cut):
    """The harness's own loop tells the agent that the first call was cut off and never goes back into it. The same call
    again, with the same id and arguments, has an approval of its own, so it is a call of its own for the App."""
    pay = call("pay", 0, n=1)
    cfg = make_cfg(tmp_path, rules=[{"tool": "pay", "action": "ask", "reason": "test"}])

    async def waiting(m: Manager, sid: str, seen: set[str]) -> str:
        m.decide(sid, (await _next_card(m, sid, seen))["id"], approve=True)
        async with asyncio.timeout(scaled(20)):
            while True:
                live = [c for c, status in _calls(m, sid) if status == "pending" and f"{sid}:{c}" in m.app_tools._events]
                if live:
                    return live[0]
                assert m.db.sessions.get_session(sid)["status"] not in ("done", "failed"), "the App never got the call"
                await asyncio.sleep(0.01)

    async def body():
        seen: set[str] = set()
        m = Manager(cfg, chat=Script([Completion(tool_calls=[pay]), Completion(tool_calls=[pay]),
                                      Completion(content="done")]))
        await m.start()
        try:
            sid = m.create("pay", project="guarded", app_tools=[AppTool(**PAY)])["id"]
            first = await waiting(m, sid, seen)
            if cut == "cancelled":
                await m.cancel(sid)
                await wait_status(m, sid, "cancelled")
                await m.send(sid, "again")
            else:
                await m.stop()
                m.db.close()
                m = Manager(cfg, chat=Script([Completion(content="unused"), Completion(tool_calls=[pay]),
                                              Completion(content="done")]))
                await m.start()
            second = await waiting(m, sid, seen)
            assert first == pay["id"] and second != first
            assert _calls(m, sid) == [(first, "expired"), (second, "pending")]
            assert m.app_tools.submit(sid, second, "paid", True)
            await wait_status(m, sid, "done")
            assert events(m, sid, "tool_result")[-1]["output"] == "paid"
            assert len(m.db.sessions.approvals(sid)) == 2
        finally:
            await m.stop()
    asyncio.run(body())


# One reply that holds the same call id twice, and a restart between the two calls.
def _tool(call_: dict) -> dict:
    return {"role": "tool", "tool_call_id": call_["id"], "content": "x"}


def test_each_result_answers_one_call_also_when_an_id_repeats():
    other = {**call("list_files", 0, path="src"), "id": LIST["id"]}
    reply = {"role": "assistant", "content": "", "tool_calls": [LIST, other, WRITE]}
    assert unresolved_calls([reply]) == [LIST, other, WRITE]
    assert unresolved_calls([reply, _tool(LIST)]) == [other, WRITE]
    assert unresolved_calls([reply, _tool(LIST), _tool(LIST)]) == [WRITE]
    assert unresolved_calls([reply, _tool(LIST), _tool(LIST), _tool(WRITE)]) == []


@pytest.mark.parametrize("stopped_in", ["first", "second"])
def test_a_restart_loses_no_call_of_a_reply_that_repeats_an_id(tmp_path, stopped_in):
    """The Server stops while the first or the second of two calls with one id runs. That call was interrupted. The
    other one is asked about, or has its result, on its own."""
    cfg = make_cfg(tmp_path, rules=RULES)

    async def body():
        m = Manager(cfg, chat=Script([Completion(tool_calls=[LIST, LIST])]))
        entered, seen, dispatch, ran = asyncio.Event(), set(), m.runner._dispatch, []

        async def stop_here(sid, s, call_, name, *rest):
            ran.append(name)
            if len(ran) == (1 if stopped_in == "first" else 2):
                entered.set()
                await asyncio.Event().wait()
            return await dispatch(sid, s, call_, name, *rest)
        m.runner._dispatch = stop_here  # type: ignore[method-assign]
        await m.start()
        try:
            sid = m.create("look around", project="guarded")["id"]
            for _ in range(1 if stopped_in == "first" else 2):
                m.decide(sid, (await _next_card(m, sid, seen))["id"], approve=True)
            await asyncio.wait_for(entered.wait(), scaled(20))
        finally:
            await m.stop()
            m.db.close()
        m = Manager(cfg, chat=Script([Completion(content="unused"), Completion(content="done")]))
        again = _spy(m)
        await m.start()
        try:
            if stopped_in == "first":
                m.decide(sid, (await _next_card(m, sid, seen))["id"], approve=True)
            await wait_status(m, sid, "done")
            results = [x["content"] for x in m.db.sessions.get_session(sid)["context"] if x["role"] == "tool"]
            assert len(results) == 2
            assert [r == INTERRUPTED for r in results] == [stopped_in == "first", stopped_in == "second"]
            assert again == (["list_files"] if stopped_in == "first" else [])
        finally:
            await m.stop()
    asyncio.run(body())


def test_an_approved_second_call_with_the_same_id_still_runs_after_a_restart(tmp_path):
    cfg = make_cfg(tmp_path, rules=RULES)

    async def body():
        m = Manager(cfg, chat=Script([Completion(tool_calls=[LIST, LIST])]))
        reached, seen, execute, started = asyncio.Event(), set(), m.runner._execute, []

        async def stop_second(*args, **kwargs):
            started.append(1)
            if len(started) == 2:
                reached.set()
                await asyncio.Event().wait()
            return await execute(*args, **kwargs)
        m.runner._execute = stop_second  # type: ignore[method-assign]
        await m.start()
        try:
            sid = m.create("look around", project="guarded")["id"]
            for _ in range(2):
                m.decide(sid, (await _next_card(m, sid, seen))["id"], approve=True)
            await asyncio.wait_for(reached.wait(), scaled(20))
        finally:
            await m.stop()
            m.db.close()
        m = Manager(cfg, chat=Script([Completion(content="unused"), Completion(content="done")]))
        ran = _spy(m)
        await m.start()
        try:
            await wait_status(m, sid, "done")
            assert ran == ["list_files"]
            assert [e["ok"] for e in events(m, sid, "tool_result")] == [True, True]
            assert len(m.db.sessions.approvals(sid)) == 2  # not asked a third time
        finally:
            await m.stop()
    asyncio.run(body())


def test_a_cancel_says_was_running_only_of_the_call_that_ran(hosted):
    """Of two open calls with one id, the first is the one that was running."""
    m = hosted
    m.db.sessions.update_session("s1", run={"run_id": "r", "executing": {"id": LIST["id"], "name": "list_files"}}, context=[
        {"role": "user", "content": "x"}, {"role": "assistant", "content": "", "tool_calls": [LIST, LIST]}])
    asyncio.run(m.runner._close_unresolved("s1", "Not run.", "Was running."))
    results = [x["content"] for x in m.db.sessions.get_session("s1")["context"] if x["role"] == "tool"]
    assert results == ["Was running.", "Not run."]


@needs_pinned_dirs
def test_a_split_mode_grant_that_was_never_taken_does_not_block_the_next_approval(tmp_path):
    """The CLI was told to go on, but never made the call. The same call, approved anew, runs at once, and once."""
    m = _split_session(tmp_path)
    cli, args, seen = _FakeCli(), {"path": "a.txt", "content": "approved\n"}, set()

    async def body():
        await _split_ask(m, cli, "r1", args, seen, "approved")
        await _split_ask(m, cli, "r2", args, seen, "approved")
        text, ok = await m.runner.mcp_call("s1", "write_file", args, "toolu-1")
        assert ok, text
        assert (await m.runner.mcp_call("s1", "write_file", args, "toolu-1"))[1] is False
    try:
        asyncio.run(body())
    finally:
        m.db.close()
