"""Codex runs sub-agents, and says what every thread does on one connection: the run is the main thread's.

A sub-agent's end, text, token counts and errors are not the main agent's. Its tool calls are recorded and its approval
requests reach the person. Here a stand-in process says made-up records in the shape of Codex 0.154.0's schema
(`codex app-server generate-json-schema`); nothing reaches a provider."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from harness import hosted_runs
from harness.backends.codex import (COMMAND_APPROVAL, ELICITATION, FILE_APPROVAL, PERMISSIONS_APPROVAL, CodexSession,
                                    CodexTranslator)
from harness.backends.events import (Assistant, Delta, Error, PermissionRequest, RateLimits, Reconnected, Reconnecting,
                                     Result, Session, ToolCall, ToolResult)
from harness.config import BackendConfig, SandboxConfig
from harness.manager import Manager
from test_daemon import events, make_cfg, wait_status
from waits import scaled

MAIN, SUB, OTHER = "thread-main", "thread-sub", "thread-other"

# It says `early` before it answers thread/start or thread/resume, and then `plan` (`plan-resumed` after a resume): a
# record, a number of seconds to wait, or "read" to take one record from the harness. As Codex does, it refuses a
# message for a turn that is not the main thread's running one.
FAKE_CODEX = r'''import json
import pathlib
import sys
import time

folder = pathlib.Path(sys.argv[1])

def plan(name):
    file = folder / f"{name}.json"
    return json.loads(file.read_text(encoding="utf-8")) if file.exists() else []

def read():
    line = sys.stdin.readline()
    if not line:
        raise SystemExit(0)
    with (folder / "said.jsonl").open("a", encoding="utf-8") as said:
        said.write(line)
    return json.loads(line)

def send(item):
    print(json.dumps(item), flush=True)

def answer(item):
    if "method" not in item:
        return
    params = item["params"]
    if item["method"] == "turn/steer" and (params["threadId"], params["expectedTurnId"]) == ("thread-main", "turn-of-thread-main"):
        send({"id": item["id"], "result": {"turnId": params["expectedTurnId"]}})
    else:
        send({"id": item["id"], "error": {"code": -32600, "message": f"no such active turn: {item}"}})

send({"id": read()["id"], "result": {}})
read()
thread = read()
for item in plan("early"):
    send(item)
send({"id": thread["id"], "result": {"thread": {"id": "thread-main"}}})
turn = read()
for item in plan("early"):
    send(item)
send({"id": turn["id"], "result": {"turn": {"id": "turn-of-thread-main", "status": "inProgress", "items": []}}})
name = "plan-resumed" if thread["method"] == "thread/resume" else "plan"
steps = plan(name)
while steps:
    step = steps.pop(0)
    if step == "again":                     # from the start of the plan, for as long as the run reads
        steps = plan(name)
    elif step == "read":
        answer(read())
    elif isinstance(step, (int, float)):
        time.sleep(step)
    else:
        send(step)
sys.stdin.read()
'''


def says(method: str, thread: str, **params) -> dict:
    return {"method": method, "params": {"threadId": thread, "turnId": f"turn-of-{thread}", **params}}


def started(thread: str) -> dict:
    return {"method": "turn/started", "params": {
        "threadId": thread, "turn": {"id": f"turn-of-{thread}", "status": "inProgress", "items": []}}}


def ended(thread: str, status: str = "completed", error: dict | None = None) -> dict:
    return {"method": "turn/completed", "params": {
        "threadId": thread, "turn": {"id": f"turn-of-{thread}", "status": status, "items": [], "error": error}}}


def delta(thread: str, text: str, method: str = "item/agentMessage/delta", **more) -> dict:
    return says(method, thread, itemId=f"text-of-{thread}", delta=text, **more)


def begins(thread: str, item: dict) -> dict:
    return says("item/started", thread, startedAtMs=1, item=item)


def ends(thread: str, item: dict) -> dict:
    return says("item/completed", thread, completedAtMs=2, item=item)


def message(thread: str, text: str) -> dict:
    return ends(thread, {"id": f"text-of-{thread}", "type": "agentMessage", "text": text})


def tokens(thread: str, count: int) -> dict:
    used = {"totalTokens": count + 1, "inputTokens": count, "cachedInputTokens": 0, "outputTokens": 1,
            "reasoningOutputTokens": 0}
    return says("thread/tokenUsage/updated", thread, tokenUsage={"total": used, "last": used, "modelContextWindow": 272000})


def error(thread: str, text: str, retries: bool, info: object = "other") -> dict:
    return says("error", thread, willRetry=retries, error={"message": text, "codexErrorInfo": info, "additionalDetails": None})


def limits(percent: int, reached: str | None = None) -> dict:
    """Codex names no thread here, whichever one's answer brought the report."""
    return {"method": "account/rateLimits/updated", "params": {"rateLimits": {
        "primary": {"usedPercent": percent, "windowDurationMins": 300, "resetsAt": 4_000_000_000}, "secondary": None,
        "rateLimitReachedType": reached}}}


def command(thread: str, status: str = "inProgress") -> dict:
    return {"id": f"call-of-{thread}", "type": "commandExecution", "status": status, "command": "make test",
            "commandActions": [], "cwd": "/workspace", "aggregatedOutput": "3 passed" if status == "completed" else None}


def asks(thread: str, request_id: int = 100) -> dict:
    return {"id": request_id, **says(COMMAND_APPROVAL, thread, itemId=f"call-of-{thread}", startedAtMs=1,
                                     command="make test", cwd="/workspace")}


def without_thread(record: dict) -> dict:
    return {**record, "params": {key: value for key, value in record["params"].items() if key != "threadId"}}


THE_END = [message(MAIN, "the main answer"), tokens(MAIN, 500), ended(MAIN)]
REFUSED = {"message": "the provider refused the sub-agent", "codexErrorInfo": "other", "additionalDetails": None}


def works(thread: str) -> list[dict]:
    return [started(thread), delta(thread, "the sub"), message(thread, "the sub-agent's answer"), tokens(thread, 7)]


def codex_manager(folder, plan: list, **files: list) -> Manager:
    """A Manager whose Codex says `plan`, with its sessions in `made`. What the harness sends it is in said.jsonl."""
    (folder / "fake_codex.py").write_text(FAKE_CODEX, encoding="utf-8")
    for name, steps in {"plan": plan, **files}.items():
        (folder / f"{name.replace('_', '-')}.json").write_text(json.dumps(steps), encoding="utf-8")
    cfg = make_cfg(folder)
    cfg.backends["codex"] = BackendConfig(enabled=True, model="stand-in", max_sessions=1)
    m = Manager(cfg)
    m.made = []

    def factory(**kw) -> CodexSession:
        m.made.append(CodexSession(**kw, command=[sys.executable, "-u", str(folder / "fake_codex.py"), str(folder)]))
        return m.made[-1]
    m.runner.codex_factory = factory
    return m


def said(folder, method: str) -> list[dict]:
    """The params of each request of this kind that Codex got."""
    lines = [json.loads(line) for line in (folder / "said.jsonl").read_text(encoding="utf-8").splitlines()]
    return [line["params"] for line in lines if line.get("method") == method]


async def until_text(m: Manager, sid: str, text: str) -> None:
    deadline = time.monotonic() + scaled(10)
    while text not in [e["content"] for e in events(m, sid, "assistant")]:
        assert time.monotonic() < deadline, m.db.sessions.get_session(sid)
        await asyncio.sleep(0.02)


def run(folder, *plan: dict | float | str) -> tuple[dict, list[str], list[dict]]:
    """The session's row once its run has ended, the texts it shows as the agent's, and its errors."""
    m = codex_manager(folder, list(plan))

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        try:
            s = await wait_status(m, sid, "done", "failed", "waiting_limit", timeout=10)
            return s, [e["content"] for e in events(m, sid, "assistant") if e["content"]], events(m, sid, "error")
        finally:
            await m.stop()
    return asyncio.run(body())


# the end of the run


@pytest.mark.parametrize("meanwhile", [
    [*works(SUB), ended(SUB)],
    [*works(SUB), error(SUB, REFUSED["message"], False), ended(SUB, "failed", REFUSED)],
    [*works(SUB), ended(SUB, "interrupted")],
    [started(SUB), *works(OTHER), ended(OTHER), *works(SUB)[1:], ended(SUB)],
    [started(SUB), *works(OTHER), ended(OTHER, "interrupted"), *works(SUB)[1:], error(SUB, REFUSED["message"], False),
     ended(SUB, "failed", REFUSED)],
], ids=["is-done", "fails", "is-interrupted", "two-are-done", "two-end-badly"])
@pytest.mark.parametrize("when", ["before-the-main-answer", "after-the-main-answer"])
def test_the_run_goes_on_when_a_sub_agent_ends_and_its_answer_is_the_main_agents(tmp_path, meanwhile, when):
    answer, used, end = THE_END
    plan = [*meanwhile, answer, used, end] if when == "before-the-main-answer" else [answer, used, *meanwhile, end]
    s, texts, errors = run(tmp_path, started(MAIN), *plan)
    assert (s["status"], s["answer"], errors) == ("done", "the main answer", [])
    assert texts == ["the main answer"]
    assert (s["totals"]["prompt_tokens"], s["totals"]["completion_tokens"]) == (500, 1)


@pytest.mark.parametrize("end, status", [
    (ended(MAIN), "done"), (ended(MAIN, "failed", REFUSED), "failed"), (ended(MAIN, "interrupted"), "failed"),
    (error(MAIN, "the provider refused", False), "failed"), (without_thread(ended(MAIN)), "done"),
], ids=["is-done", "fails", "is-interrupted", "an-error", "names-no-thread"])
def test_the_main_agents_end_ends_the_run_while_a_sub_agent_goes_on(tmp_path, end, status):
    """And Codex is stopped, the sub-agent with it."""
    m = codex_manager(tmp_path, [started(MAIN), *works(SUB), message(MAIN, "the main answer"), end, delta(SUB, "on"), 60])

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        s = await wait_status(m, sid, "done", "failed", timeout=10)
        process = m.made[0].process
        await asyncio.gather(*m.tasks.values(), return_exceptions=True)
        assert s["status"] == status
        assert m.made[0].process is None and (process is None or process.poll() is not None)
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("resumed", ["", MAIN], ids=["started", "resumed"])
def test_what_a_sub_agent_says_before_the_main_thread_is_known_is_not_the_main_agents(tmp_path, resumed):
    """It comes before the answers to thread/start or thread/resume and to turn/start, and is read after them."""
    early = [*works(SUB), ended(SUB)]
    codex_manager(tmp_path, THE_END, early=early, plan_resumed=THE_END)
    cli = CodexSession(session_id="s1", workspace=tmp_path, backend=BackendConfig(), sandbox=SandboxConfig(),
                       system_prompt="", backend_session_id=resumed,
                       command=[sys.executable, "-u", str(tmp_path / "fake_codex.py"), str(tmp_path)])

    async def body() -> list:
        await cli.start()
        try:
            await cli.initialize("go on")
            assert cli.active_turn_id == f"turn-of-{MAIN}"
            found: list = []
            while not any(isinstance(event, Result) for event in found):
                record = await cli.receive(timeout=scaled(5))
                assert record is not None, found
                found += cli.translator.translate(record)
                assert cli.active_turn_id == ("" if record.get("method") == "turn/completed"
                                              and record["params"]["threadId"] == MAIN else f"turn-of-{MAIN}")
            return found
        finally:
            await cli.stop()
    answer, result = asyncio.run(body())
    assert answer == Assistant("the main answer")
    assert (result.answer, result.usage["input_tokens"]) == ("the main answer", 500)


# the main thread, and what is sent to it


def test_messages_that_a_person_sends_meanwhile_go_to_the_main_agents_turn(tmp_path):
    m = codex_manager(tmp_path, [
        started(MAIN), started(SUB), message(MAIN, "a sub-agent works"), "read",
        *works(SUB)[1:], ended(SUB), message(MAIN, "it is done"), "read", *THE_END])

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        await until_text(m, sid, "a sub-agent works")
        await m.send(sid, "first")
        await until_text(m, sid, "it is done")
        await m.send(sid, "second")
        s = await wait_status(m, sid, "done", "failed", timeout=10)
        assert (s["status"], s["answer"], s["inbox"]) == ("done", "the main answer", [])
        await m.stop()
    asyncio.run(body())
    assert [(p["threadId"], p["expectedTurnId"], p["input"][0]["text"]) for p in said(tmp_path, "turn/steer")] == [
        (MAIN, f"turn-of-{MAIN}", "first"), (MAIN, f"turn-of-{MAIN}", "second")]
    assert len(said(tmp_path, "turn/start")) == 1


def test_a_cancel_after_one_sub_agent_ended_and_while_another_works_ends_the_run(tmp_path):
    """Codex is stopped, and every thread with it."""
    m = codex_manager(tmp_path, [started(MAIN), *works(OTHER), ended(OTHER), started(SUB), message(MAIN, "I wait"), 60])

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        await until_text(m, sid, "I wait")
        process = m.made[0].process
        assert process.poll() is None
        assert (await asyncio.wait_for(m.cancel(sid), scaled(10)))["status"] == "cancelled"
        await asyncio.gather(*m.tasks.values(), return_exceptions=True)
        assert process.poll() is not None
        await m.stop()
    asyncio.run(body())


def test_a_restart_of_the_server_goes_on_with_the_main_thread(tmp_path):
    """A thread that Codex starts beside the main one is not the one to go on with."""
    beside = {"method": "thread/started", "params": {"thread": {"id": SUB, "parentThreadId": MAIN}}}
    plan = [started(MAIN), beside, *works(SUB), ended(SUB), message(MAIN, "I wait"), 60]
    resumed = [started(MAIN), *works(OTHER), ended(OTHER), *THE_END]

    async def first() -> str:
        m = codex_manager(tmp_path, plan, plan_resumed=resumed)
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        await until_text(m, sid, "I wait")
        assert m.db.sessions.get_session(sid)["run"]["backend_session_id"] == MAIN
        await m.stop()
        m.db.close()
        return sid

    async def second(sid: str) -> None:
        m = codex_manager(tmp_path, plan, plan_resumed=resumed)
        await m.start()
        s = await wait_status(m, sid, "done", "failed", timeout=10)
        assert (s["status"], s["answer"]) == ("done", "the main answer")
        await m.stop()
    asyncio.run(second(asyncio.run(first())))
    assert [p["threadId"] for p in said(tmp_path, "thread/resume")] == [MAIN]
    assert [p["threadId"] for p in said(tmp_path, "turn/start")] == [MAIN, MAIN]


# one record at a time


def main_known() -> CodexTranslator:
    codex = CodexTranslator()
    assert codex.translate({"method": "thread/started", "params": {"thread": {"id": MAIN}}}) == [Session(MAIN)]
    return codex


@pytest.mark.parametrize("record, of_the_main_agent", [
    (delta(SUB, "text"), [Delta("content", "text")]),
    (delta(SUB, "why", "item/reasoning/summaryTextDelta", summaryIndex=0), [Delta("reasoning", "why")]),
    (delta(SUB, "why", "item/reasoning/textDelta", contentIndex=0), [Delta("reasoning", "why")]),
    (message(SUB, "text"), [Assistant("text")]),
    (error(SUB, "lost", True), [Reconnecting("lost")]),
    (error(SUB, "refused", False), [Error(f"Codex app-server error: {error(SUB, 'refused', False)['params']['error']}")]),
], ids=["text", "a-summary", "reasoning", "a-message", "it-connects-again", "an-error"])
def test_what_a_sub_agent_says_is_not_shown_as_the_main_agents(record, of_the_main_agent):
    assert main_known().translate(record) == []
    same = {**record, "params": {**record["params"], "threadId": MAIN}}
    assert main_known().translate(same) == main_known().translate(without_thread(record)) == of_the_main_agent


def test_a_sub_agents_tool_calls_are_recorded():
    codex = main_known()
    assert codex.translate(begins(SUB, command(SUB))) == [Assistant(tool_calls=(
        ToolCall(f"call-of-{SUB}", "exec_command", {"command": "make test", "cwd": "/workspace"}),))]
    assert codex.translate(ends(SUB, command(SUB, "completed"))) == [
        ToolResult(f"call-of-{SUB}", "exec_command", True, "3 passed")]


@pytest.mark.parametrize("mode", ["tools_only", "split"])
def test_a_sub_agents_built_in_tool_stops_a_session_that_has_none(mode):
    codex = CodexTranslator(mode)
    codex.translate({"method": "thread/started", "params": {"thread": {"id": MAIN}}})
    [stopped] = codex.translate(begins(SUB, command(SUB)))
    assert isinstance(stopped, Error) and "built-in tool (commandExecution)" in stopped.message


def test_a_lost_connection_is_counted_for_the_main_agent_alone():
    codex = main_known()
    codex.translate(tokens(MAIN, 500))
    codex.translate(delta(MAIN, "The ans"))
    assert codex.translate(error(SUB, "lost", True)) == []
    assert codex.translate(message(SUB, "text")) == []
    assert codex.translate(error(MAIN, "lost", True)) == [Reconnecting("lost", 1, discard_partial=True)]
    for record in (*works(SUB), begins(SUB, {"id": "r1", "type": "reasoning", "summary": [], "content": []}),
                   begins(SUB, command(SUB)), tokens(MAIN, 500)):
        assert Reconnected() not in codex.translate(record)
    assert codex.translate(tokens(MAIN, 900)) == [Reconnected()]


def test_a_sub_agent_that_never_gets_its_connection_back_does_not_end_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(hosted_runs, "RECONNECT_SECONDS", 0.5)
    s, _, errors = run(tmp_path, started(MAIN), started(SUB), error(SUB, "lost", True), 1.2, error(SUB, "lost", True), *THE_END)
    assert (s["status"], s["answer"], errors) == ("done", "the main answer", [])


def test_a_main_agent_that_never_gets_its_connection_back_ends_the_run_while_a_sub_agent_goes_on(tmp_path, monkeypatch):
    monkeypatch.setattr(hosted_runs, "RECONNECT_SECONDS", 1.0)
    s, _, _ = run(tmp_path, error(MAIN, "lost", True), 0.1, *works(SUB), 0.1, "again")
    assert (s["status"], s["run"]["failure"]["code"]) == ("failed", "provider_unavailable")


def test_the_usage_limits_are_the_accounts_whichever_agent_works(tmp_path):
    """Codex names no thread in its report. The latest one counts, and a full window makes the session wait."""
    codex = main_known()
    codex.translate(started(SUB))
    [report] = codex.translate(limits(100, "rate_limit_reached"))
    assert isinstance(report, RateLimits) and report.limit_reached and report.resets_at == 4_000_000_000
    full = {"message": "You've hit your usage limit.", "codexErrorInfo": "usageLimitExceeded", "additionalDetails": None}
    assert codex.translate(ended(SUB, "failed", full)) == []
    [result] = codex.translate(ended(MAIN, "failed", full))
    assert (result.limit_reached, result.resets_at, result.window) == (True, 4_000_000_000, 5 * 3600)

    s, _, _ = run(tmp_path, started(MAIN), started(SUB), limits(40), limits(100, "rate_limit_reached"), 60)
    assert s["status"] == "waiting_limit" and s["run"]["limit_wait_seconds"] == pytest.approx(5 * 3600, abs=60)


# approvals

FILE = {"id": "change", "type": "fileChange", "status": "inProgress",
        "changes": [{"path": "src/a.py", "kind": {"type": "update", "move_path": None}, "diff": "+ok"}]}
SEARCH = {"id": "search", "type": "mcpToolCall", "status": "inProgress", "server": "harness", "tool": "web_search",
          "arguments": {"query": "q"}}
REQUESTS = {
    "a-command": (command(SUB), COMMAND_APPROVAL, {"itemId": f"call-of-{SUB}", "startedAtMs": 1, "cwd": "/workspace"}),
    "a-file-change": (FILE, FILE_APPROVAL, {"itemId": "change", "startedAtMs": 1, "reason": "edit source"}),
    "a-harness-tool": (SEARCH, ELICITATION, {
        "serverName": "harness", "mode": "form", "message": "Allow?", "requestedSchema": {"type": "object", "properties": {}},
        "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_params": {"query": "q"}}}),
    "more-access": (command(SUB), PERMISSIONS_APPROVAL, {
        "itemId": f"call-of-{SUB}", "startedAtMs": 1, "cwd": "/workspace", "permissions": {}}),
}


@pytest.mark.parametrize("item, method, params", REQUESTS.values(), ids=REQUESTS)
def test_a_sub_agents_request_is_the_same_as_the_main_agents(item, method, params):
    """Its card is made from its item, so that is kept too."""
    asked = []
    for thread in (MAIN, SUB):
        codex = main_known()
        codex.translate(begins(thread, item))
        asked += codex.translate({"id": 100, **says(method, thread, **params)})
    assert asked[0] == asked[1] and isinstance(asked[0], PermissionRequest) and asked[0].tool
    assert asked[0].decidable is (method != PERMISSIONS_APPROVAL)


@pytest.mark.parametrize("main_thread", [MAIN, None], ids=["both-are-named", "the-main-one-is-not"])
@pytest.mark.parametrize("order", [(MAIN, SUB), (SUB, MAIN)], ids=["main-first", "sub-agent-first"])
def test_the_same_tool_call_of_two_agents_is_asked_for_each_ones_own(order, main_thread):
    """A harness tool's request names no call, only the thread."""
    _, method, params = REQUESTS["a-harness-tool"]
    codex = main_known()
    named = {MAIN: main_thread, SUB: SUB}
    for thread in order:
        codex.translate(begins(named[thread], {**SEARCH, "id": f"search-of-{thread}"}))
    asked = [codex.translate({"id": 100, **says(method, named[thread], **params)})[0] for thread in (MAIN, SUB)]
    assert [request.call_id for request in asked] == [f"search-of-{MAIN}", f"search-of-{SUB}"]


def test_a_person_decides_a_sub_agents_approval_and_the_run_goes_on(tmp_path):
    m = codex_manager(tmp_path, [started(MAIN), started(SUB), begins(SUB, command(SUB)), asks(SUB), "read",
                                 ends(SUB, command(SUB, "completed")), *works(SUB)[1:], ended(SUB), *THE_END])
    m.cfg.projects["scratch"].rules = [{"tool": "exec_command", "action": "ask", "reason": "a person decides"}]

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        await wait_status(m, sid, "waiting_approval")
        [card] = m.db.sessions.pending_approvals(sid)
        assert (card["tool"], card["args"]["command"], card["tool_call_id"]) == ("exec_command", "make test", f"call-of-{SUB}")
        m.decide(sid, card["id"], approve=True)
        s = await wait_status(m, sid, "done", "failed", timeout=10)
        assert (s["status"], s["answer"]) == ("done", "the main answer")
        assert [(e["id"], e["ok"]) for e in events(m, sid, "tool_result")] == [(f"call-of-{SUB}", True)]
        await m.stop()
    asyncio.run(body())
    lines = [json.loads(line) for line in (tmp_path / "said.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {"id": 100, "result": {"decision": "accept"}} in lines


# a Codex that names no thread


@pytest.mark.parametrize("name", ["absent", None, "", 7], ids=["absent", "null", "empty", "a-number"])
def test_a_record_that_names_no_thread_is_the_main_agents(tmp_path, name):
    def unnamed(record: dict) -> dict:
        record = without_thread(record)
        return record if name == "absent" else {**record, "params": {**record["params"], "threadId": name}}
    s, texts, errors = run(tmp_path, *map(unnamed, [
        started(MAIN), begins(MAIN, command(MAIN)), ends(MAIN, command(MAIN, "completed")), *THE_END]))
    assert (s["status"], s["answer"], texts, errors) == ("done", "the main answer", ["the main answer"], [])
    assert (s["totals"]["prompt_tokens"], s["run"]["tool_calls"]) == (500, 1)
