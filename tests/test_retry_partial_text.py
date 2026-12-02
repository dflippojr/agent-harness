"""#1108: a retried model call withdraws the partial text the failed attempt streamed."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from harness import cli, llm, runner
from harness.llm import Completion
from harness.manager import Manager
from test_daemon import make_cfg, wait_status


def _stream(tmp_path, chat) -> list[dict]:
    """Every event the bus delivered for a one-message session, ephemeral ones included."""
    async def body():
        m = Manager(make_cfg(tmp_path), chat=chat)
        await m.start(maintenance=False)
        sid = m.create("go")["id"]
        sub = m.bus.subscribe(sid)
        try:
            await wait_status(m, sid, "done")
            await asyncio.gather(*m.tasks.values())
            seen = []
            while not sub.queue.empty():
                seen.append(sub.queue.get_nowait())
            return seen
        finally:
            await m.stop()
    return asyncio.run(body())


def _watch(seen: list[dict]) -> None:
    state = {"streamed": {"content": False, "reasoning": False}, "position": None, "last_content": ""}
    args = SimpleNamespace(reasoning=False, full=False)
    for e in seen:
        if e["type"] in ("delta", "llm_retry"):
            cli._watch_event(e, e["session_id"], args, state)


def test_retry_does_not_duplicate_streamed_text(tmp_path, capsys, monkeypatch):
    """The issue's reproduction: text still buffered when the attempt fails never reaches a client."""
    monkeypatch.setattr(runner, "DELTA_FLUSH_SECONDS", 3600)  # nothing flushes on time: the test can't race the clock
    attempts = []

    async def chat(model, messages, tools, on_delta=None, max_tokens=None, extra=None, timeout=0, on_progress=None):
        attempts.append(1)
        await on_delta("content", "The answer ")
        if len(attempts) == 1:
            raise llm.LLMError("ReadError: connection dropped mid-stream", retryable=True)
        await on_delta("content", "is 42.")
        return Completion(content="The answer is 42.")

    seen = _stream(tmp_path, chat)
    _watch(seen)
    assert capsys.readouterr().out.count("The answer ") == 1
    retry = next(e for e in seen if e["type"] == "llm_retry")
    assert retry["data"]["discard_partial"] is False  # nothing of the failed attempt was sent


def test_retry_signals_clients_to_drop_streamed_partial_text(tmp_path, capsys, monkeypatch):
    """Text the failed attempt already streamed is voided by `discard_partial` on `llm_retry`, and `harness watch`
    marks it discarded and starts the answer again on a line of its own."""
    monkeypatch.setattr(runner, "DELTA_FLUSH_SECONDS", -1)  # every token flushes as it arrives
    attempts = []

    async def chat(model, messages, tools, on_delta=None, max_tokens=None, extra=None, timeout=0, on_progress=None):
        attempts.append(1)
        await on_delta("content", "The answer ")
        if len(attempts) == 1:
            await on_delta("content", "is")
            raise llm.LLMError("ReadError: connection dropped mid-stream", retryable=True)
        await on_delta("content", "is 42.")
        return Completion(content="The answer is 42.")

    seen = _stream(tmp_path, chat)
    kinds = [(e["type"], e["data"].get("text", "")) for e in seen if e["type"] in ("delta", "llm_retry")]
    before = [text for t, text in kinds[:[t for t, _ in kinds].index("llm_retry")]]
    assert "".join(before) == "The answer is"
    retry = next(e for e in seen if e["type"] == "llm_retry")
    assert retry["data"]["discard_partial"] is True
    # A client that drops the turn's text on the signal is left with exactly the answer.
    shown = ""
    for t, text in kinds:
        shown = "" if t == "llm_retry" else shown + text
    assert shown == "The answer is 42."

    _watch(seen)
    out = capsys.readouterr().out
    partial, _, rest = out.partition("partial reply discarded")
    assert "The answer is" in partial
    assert "assistant:" in rest and rest.count("The answer is 42.") == 1


def test_watch_ignores_the_signal_when_nothing_was_shown(capsys):
    """A replayed `llm_retry`, or one whose partial text was reasoning hidden from watch, marks nothing discarded;
    an event stored before the field existed is read as false."""
    args = SimpleNamespace(reasoning=False, full=False)
    for data in ({"attempt": 1, "error": "x", "discard_partial": True}, {"attempt": 1, "error": "x"}):
        state = {"streamed": {"content": False, "reasoning": False}, "position": None, "last_content": ""}
        cli._watch_event({"type": "llm_retry", "data": data}, "s", args, state)
    out = capsys.readouterr().out
    assert "discarded" not in out and out.count("llm_retry: x") == 2
