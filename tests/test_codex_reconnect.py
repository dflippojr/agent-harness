"""Codex loses the connection to its provider and connects again by itself: the run goes on, shows that, and still ends
when the connection never comes back.

Codex says so in an `error` notice with `willRetry: true`. Here a stand-in process says made-up records; nothing
reaches a provider."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from harness import hosted_runs
from harness.backends.codex import CodexSession, CodexTranslator
from harness.backends.events import Error, Reconnected
from harness.config import BackendConfig
from harness.manager import Manager
from test_daemon import events, make_cfg, wait_status
from waits import scaled

FAKE_CODEX = r'''import json
import pathlib
import sys
import time

folder = pathlib.Path(sys.argv[1])

def read():
    line = sys.stdin.readline()
    if not line:
        raise SystemExit(0)
    return json.loads(line)

def send(item):
    print(json.dumps(item), flush=True)

send({"id": read()["id"], "result": {}})
read()
send({"id": read()["id"], "result": {"thread": {"id": "thread-1"}}})
send({"id": read()["id"], "result": {"turn": {"id": "turn-1"}}})
plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
while plan:
    item = plan.pop(0)
    if item == "again":                     # from the start of the plan, for as long as the run reads
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    elif isinstance(item, (int, float)):
        time.sleep(item)
    else:
        send(item)
sys.stdin.read()
'''
CAUSE = "stream disconnected before completion: error sending request"


def lost(message: str = "Reconnecting... 2/5", **more) -> dict:
    return {"method": "error", "params": {
        "error": {"message": message, "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
                  "additionalDetails": CAUSE},
        "willRetry": True, "threadId": "thread-1", "turnId": "turn-1", **more}}


def final(message: str = CAUSE) -> dict:
    return {"method": "error", "params": {
        "error": {"message": message, "codexErrorInfo": "other", "additionalDetails": None},
        "willRetry": False, "threadId": "thread-1", "turnId": "turn-1"}}


def delta(text: str) -> dict:
    return {"method": "item/agentMessage/delta", "params": {"itemId": "m1", "delta": text}}


def message(text: str) -> dict:
    return {"method": "item/completed", "params": {"item": {"id": "m1", "type": "agentMessage", "text": text}}}


THINKS = {"method": "item/started", "params": {"item": {"id": "r1", "type": "reasoning", "summary": [], "content": []}}}
WARNING = {"method": "warning", "params": {"message": "Falling back from WebSockets to HTTPS transport."}}
COMMAND_ENDS = [        # a command that the model started before the loss goes on, and ends
    {"method": "item/commandExecution/outputDelta", "params": {"itemId": "c1", "delta": "3 passed"}},
    {"method": "item/completed", "params": {"item": {"id": "c1", "type": "commandExecution", "status": "completed",
                                                     "command": "pytest", "aggregatedOutput": "3 passed"}}}]
USAGE = {"method": "account/rateLimits/updated", "params": {"rateLimits": {
    "primary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 2_000_000_000}, "secondary": None}}}
COMMAND = {"type": "commandExecution", "status": "inProgress", "command": "make", "cwd": "/workspace"}
STARTS = {"method": "item/started", "params": {"item": {"id": "call_1", **COMMAND}}}
PLAN = {"method": "turn/plan/updated", "params": {"turnId": "turn-1", "explanation": None, "plan": [
    {"step": "build", "status": "inProgress"}]}}


def tokens(total: int, last: int = 1000) -> dict:
    """What Codex says after an answer: the sum of the thread's tokens, and those of the last answer."""
    return {"method": "thread/tokenUsage/updated", "params": {"threadId": "thread-1", "turnId": "turn-1", "tokenUsage": {
        "total": {"totalTokens": total}, "last": {"totalTokens": last}, "modelContextWindow": 272000}}}


def polls(item: str) -> dict:
    """The model looked at a command that is still running. `item` is the call that started the command."""
    return {"method": "item/commandExecution/terminalInteraction", "params": {
        "threadId": "thread-1", "turnId": "turn-1", "itemId": item, "processId": "1", "stdin": ""}}


# A script of the model goes on in the background without the provider. Codex names its calls `exec-` and a UUID.
IN_A_SCRIPT = "exec-0b7c2f0e-6f0f-4f55-9d3e-3a52a5c1b001"
SCRIPT_GOES_ON = [{"method": "item/started", "params": {"item": {"id": IN_A_SCRIPT, **COMMAND}}}, polls(IN_A_SCRIPT), PLAN]
DONE = {"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed", "items": []}}}


def codex_manager(tmp_path, plan: list) -> Manager:
    """A Manager whose Codex says `plan`: records, and the seconds between them."""
    (tmp_path / "fake_codex.py").write_text(FAKE_CODEX, encoding="utf-8")
    (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    cfg = make_cfg(tmp_path)
    cfg.backends["codex"] = BackendConfig(enabled=True, model="stand-in", max_sessions=1)
    m = Manager(cfg)
    command = [sys.executable, "-u", str(tmp_path / "fake_codex.py"), str(tmp_path)]
    m.runner.codex_factory = lambda **kw: CodexSession(**kw, command=command)
    return m


def run(tmp_path, *plan: dict | float | str) -> tuple[dict, list[dict], list[dict]]:
    """The session's row once its run has ended, and its `llm_retry` and `error` events."""
    m = codex_manager(tmp_path, list(plan))

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        try:
            s = await wait_status(m, sid, "done", "failed", timeout=15)
            return s, events(m, sid, "llm_retry"), events(m, sid, "error")
        finally:
            await m.stop()
    return asyncio.run(body())


def test_a_run_goes_on_when_codex_connects_again_by_itself(tmp_path):
    s, retries, errors = run(tmp_path, delta("The ans"), lost("Reconnecting... 1/5"), lost("Reconnecting... 2/5"),
                             delta("The answer"), message("The answer"), DONE)
    assert (s["status"], s["answer"], errors) == ("done", "The answer", [])
    assert retries == [
        {"attempt": 1, "error": f"codex: Reconnecting... 1/5 ({CAUSE})", "discard_partial": True},
        {"attempt": 2, "error": f"codex: Reconnecting... 2/5 ({CAUSE})", "discard_partial": False}]


def test_each_loss_counts_its_own_tries(tmp_path):
    s, retries, _ = run(tmp_path, lost(), THINKS, lost(), message("The answer"), DONE)
    assert s["status"] == "done"
    assert [r["attempt"] for r in retries] == [1, 1]


@pytest.mark.parametrize("more", [{"willRetry": False}, {"willRetry": None}, {"willRetry": "true"}, {"willRetry": 1}],
                         ids=["false", "null", "text", "number"])
def test_a_notice_that_does_not_say_it_connects_again_ends_the_run(more):
    notice = lost("the provider refused", **more)
    assert CodexTranslator().translate(notice) == [Error(f"Codex app-server error: {notice['params']['error']}")]


def test_a_notice_without_the_field_ends_the_run_with_its_text(tmp_path):
    notice = lost("the provider refused")
    del notice["params"]["willRetry"]
    s, retries, errors = run(tmp_path, notice, message("never read"), DONE)
    assert s["status"] == "failed" and retries == []
    assert [e["message"] for e in errors] == [f"Codex app-server error: {notice['params']['error']}"]


def test_when_every_try_fails_the_run_ends_with_the_last_reason(tmp_path):
    s, retries, errors = run(tmp_path, *[lost(f"Reconnecting... {n}/5") for n in range(1, 6)],
                             final("the provider stays away"))
    assert s["status"] == "failed" and len(retries) == 5
    assert len(errors) == 1 and "the provider stays away" in errors[0]["message"]


@pytest.mark.parametrize("plan", [
    [lost("Reconnecting... waiting for network"), 0.2, "again"],
    [lost("Reconnecting... waiting for network"), USAGE, WARNING, *COMMAND_ENDS, 0.2, "again"],
    [lost("Reconnecting... waiting for network")],
    [tokens(5000), lost("Reconnecting... waiting for network"), *SCRIPT_GOES_ON, tokens(5000), tokens(5000, last=10), 0.2,
     "again"],
], ids=["tries-for-ever", "other-news-meanwhile", "falls-silent", "a-script-goes-on"])
def test_a_connection_that_never_comes_back_ends_the_run(tmp_path, monkeypatch, plan):
    monkeypatch.setattr(hosted_runs, "RECONNECT_SECONDS", 1.5, raising=False)
    began = time.monotonic()
    s, retries, errors = run(tmp_path, *plan)
    assert s["status"] == "failed" and time.monotonic() - began >= 1.5 and retries
    assert s["run"]["failure"]["code"] == "provider_unavailable" and s["run"]["failure"]["retryable"]
    assert [e["message"] for e in errors] == [
        f"codex lost the connection to its provider and did not get it back within 0.025 minutes: "
        f"Reconnecting... waiting for network ({CAUSE})"]


@pytest.mark.parametrize("back", [[THINKS], [STARTS], [polls("call_1"), tokens(6000)]],
                         ids=["thinks", "starts-a-command", "only-polls-a-command"])
def test_a_codex_that_works_again_is_not_cut_off(tmp_path, monkeypatch, back):
    """It works for longer than a lost connection may last, and says nothing meanwhile."""
    monkeypatch.setattr(hosted_runs, "RECONNECT_SECONDS", 1.0, raising=False)
    s, _, errors = run(tmp_path, tokens(5000), lost(), *back, 2.5, message("The answer"), DONE)
    assert (s["status"], s["answer"], errors) == ("done", "The answer", [])


@pytest.mark.parametrize("record, back", [
    (tokens(6000), True), (tokens(5000), False), (tokens(5000, last=10), False),
    (STARTS, True), (SCRIPT_GOES_ON[0], False), (polls("call_1"), False), (polls(IN_A_SCRIPT), False), (PLAN, False),
    (THINKS, True), (delta("The"), True), (message("The answer"), True), (COMMAND_ENDS[1], False),
    ({"method": "item/started", "params": {"item": {"id": "u1", "type": "userMessage", "content": []}}}, False),
    ({"method": "item/started", "params": {"item": {"id": "x1", "type": "contextCompaction"}}}, False),
], ids=["an-answers-tokens", "the-same-tokens", "counted-anew", "a-command", "a-scripts-command", "a-poll", "a-scripts-poll",
        "the-plan", "reasoning", "text", "a-message", "a-command-ends", "a-persons-message", "compaction"])
def test_what_shows_that_codex_has_its_provider_again(record, back):
    """Codex says some things while it is still cut off. They don't count, or a run that is cut off would never end."""
    codex = CodexTranslator()
    for earlier in (tokens(5000), lost()):
        codex.translate(earlier)
    assert (Reconnected() in codex.translate(record)) is back


def test_a_long_cause_is_cut_and_shown_on_one_line(tmp_path, monkeypatch):
    monkeypatch.setattr(hosted_runs, "RECONNECT_SECONDS", 0.5, raising=False)
    notice = lost("Reconnecting...\n\x1b[31mwaiting")
    notice["params"]["error"]["additionalDetails"] = "http://me:made-up@proxy.example refused " + "x" * 50_000
    s, retries, errors = run(tmp_path, notice)
    failure = s["run"]["failure"]
    for text in (retries[0]["error"], errors[0]["message"], s["stop_reason"], failure["message"]):
        assert len(text) < 700 and text.isprintable() and "made-up" not in text
        assert r"Reconnecting... \x1b[31mwaiting (http://" in text


def test_the_time_a_person_takes_for_an_approval_does_not_end_the_run(tmp_path, monkeypatch):
    """Codex asks about a command while it connects again. What it says next is read once the person has decided."""
    monkeypatch.setattr(hosted_runs, "RECONNECT_SECONDS", 1.0, raising=False)
    command = {"id": "c1", "type": "commandExecution", "status": "inProgress", "command": "make", "cwd": "/workspace"}
    asks = {"id": 100, "method": "item/commandExecution/requestApproval", "params": {
        "itemId": "c1", "command": "make", "cwd": "/workspace"}}
    m = codex_manager(tmp_path, [{"method": "item/started", "params": {"item": command}}, lost(), asks, THINKS,
                                 message("The answer"), DONE])
    m.cfg.projects["scratch"].rules = [{"tool": "exec_command", "action": "ask", "reason": "a person decides"}]

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        await wait_status(m, sid, "waiting_approval")
        await asyncio.sleep(2)
        m.decide(sid, None, approve=True)
        s = await wait_status(m, sid, "done", "failed", timeout=15)
        assert (s["status"], s["answer"]) == ("done", "The answer"), s["run"].get("failure")
        await m.stop()
    asyncio.run(body())


def test_a_cancel_ends_a_run_that_is_connecting_again(tmp_path):
    m = codex_manager(tmp_path, [lost()])

    async def body():
        await m.start()
        sid = m.create("go on", backend="codex")["id"]
        deadline = time.monotonic() + scaled(10)
        while not events(m, sid, "llm_retry"):
            assert time.monotonic() < deadline, m.db.sessions.get_session(sid)["status"]
            await asyncio.sleep(0.05)
        await asyncio.wait_for(m.cancel(sid), scaled(10))
        await wait_status(m, sid, "cancelled", timeout=10)
        await m.stop()
    asyncio.run(body())
