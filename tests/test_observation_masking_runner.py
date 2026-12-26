"""Runner-level observation masking: _maybe_compact against artifacts stored in the DB, and read_artifact."""

from __future__ import annotations

import asyncio
import hashlib

from harness import compaction
from harness.llm import Completion
from harness.manager import Manager
from harness.tools import bound_shell_text
from test_daemon import Script, call, events, wait_status
from test_daemon import make_cfg as _make_cfg


def make_cfg(tmp_path, **kwargs):
    """Per-turn masking, the timing these tests pin; batching is the default since #1027 (test_mask_batch.py)."""
    cfg = _make_cfg(tmp_path, **kwargs)
    cfg.mask_batch_at = 0.0
    return cfg

BIG = "0123456789" * 6000  # 60,000 characters: over the 20,000-character read cap


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _session(m: Manager, prompt: str = "task") -> dict:
    await m.start()
    return await wait_status(m, m.create(prompt)["id"], "done")


async def _seed_result(m: Manager, sid: str, idx: int, output: str, name: str = "read_file") -> str:
    """Append one assistant tool call plus its recorded result, the way a real turn does."""
    c = call(name, idx, path="big.txt")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, context=s["context"] + [{"role": "assistant", "content": None, "tool_calls": [c]}])
    await m.runner._record_result(sid, c, name, output[:20000], ok=True, artifact_content=output)
    return c["id"]


def _finish_turn(m: Manager, sid: str) -> None:
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, context=s["context"] + [{"role": "assistant", "content": "used it"}])


def test_masking_and_recovery_through_a_scripted_session(tmp_path):
    """A big read is masked once it has been used, the receipt's digest recovers it by range, and what the model
    recovers is neither masked again nor missing from the grounding sources."""
    from harness import grounding

    live = {}

    def digest() -> str:
        """The digest the model would copy from the receipt of the big read."""
        return next(r["artifact_id"] for r in events(live["m"], live["sid"], "tool_result") if r["id"] == "c2-read_file")

    script = Script([
        Completion(tool_calls=[call("write_file", 0, path="big.txt", content=BIG),
                               call("write_file", 1, path="small.txt", content="small file")]),
        Completion(tool_calls=[call("read_file", 2, path="big.txt"), call("read_file", 3, path="small.txt")]),
        Completion(tool_calls=[call("list_files", 4)]),
        lambda _messages: Completion(tool_calls=[call("read_artifact", 5, artifact_id=digest(), start=40000, end=40010)]),
        lambda _messages: Completion(tool_calls=[call("read_artifact", 6, artifact_id=digest(), start=100, end=9100)]),
        lambda _messages: Completion(tool_calls=[call("read_artifact", 7, artifact_id=digest())]),
        Completion(tool_calls=[call("list_files", 8)]),
        Completion(content="done"),
    ])

    async def body():
        m = Manager(make_cfg(tmp_path, context_tokens=100_000), chat=script)  # roomy: only masking compacts
        await m.start()
        sid = m.create("read the big file")["id"]
        live.update(m=m, sid=sid)
        await wait_status(m, sid, "done")
        full = m.db.sessions.full_artifact(sid, digest())
        assert full and len(full) > 20000  # over the 20,000-character read_artifact cap

        big, small = _ctx_text(m, sid, "c2-read_file"), _ctx_text(m, sid, "c3-read_file")
        assert big.startswith(compaction.RECEIPT_PREFIX)
        assert f"characters={len(full)}" in big and digest() in big
        assert not small.startswith(compaction.RECEIPT_PREFIX) and "small file" in small
        # One event, for the one masked result. The model saw run_shell's head/tail shape of it, not all of it (#670).
        assert [e["characters_saved"] for e in events(m, sid, "compaction") if e["tier"] == "mask"] == [
            len(bound_shell_text(full, 20000, digest())) - len(big)]

        assert _ctx_text(m, sid, "c5-read_artifact") == full[40000:40010]
        recovered = _ctx_text(m, sid, "c6-read_artifact")
        assert recovered == full[100:9100]  # over the mask threshold, and still verbatim after later turns
        assert _result_event(m, sid, "c6-read_artifact")["artifact_id"] is None  # no receipt of its own to loop on
        assert any(recovered in src for src in grounding.session_sources(
            m.db.sessions.get_session(sid)["context"], m.db.sessions.events(sid)))

        chunk = _ctx_text(m, sid, "c7-read_artifact")  # no range: the first 20,000 characters, flagged as truncated
        assert chunk.startswith(full[:20000]) and "[truncated; request a smaller range" in chunk
        event = _result_event(m, sid, "c7-read_artifact")
        assert event["ok"] is True and len(event["output"]) <= 20000 + 100  # events keep a bounded copy
        await m.stop()
    asyncio.run(body())


def test_read_artifact_tool_ranges_missing_and_other_session(tmp_path):
    async def read(m, sid, idx, **args):
        c = call("read_artifact", idx, **args)
        await m.runner._resolve_call(m.db.sessions.get_session(sid), c, [], {}, 10**9, [])
        ok = [e["data"]["ok"] for e in m.db.sessions.events(sid) if e["type"] == "tool_result" and e["data"]["id"] == c["id"]]
        # The context holds the full text the model sees; the event's copy is shortened for the UI.
        text = next(x["content"] for x in m.db.sessions.get_session(sid)["context"] if x.get("tool_call_id") == c["id"])
        return text, ok[-1]

    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        other = m.create("other")["id"]
        await wait_status(m, other, "done")
        digest = _digest(BIG)
        m.db.sessions.put_artifact(sid, digest, BIG)
        m.db.sessions.put_artifact(other, _digest("secret"), "secret")

        out, ok = await read(m, sid, 1, artifact_id=digest)  # no range: capped, flagged as truncated
        assert ok and out.startswith(BIG[:20000]) and "[truncated; request a smaller range" in out
        assert len(out) < 20100
        out, ok = await read(m, sid, 2, artifact_id=digest, start=40000, end=40010)
        assert (out, ok) == (BIG[40000:40010], True)
        out, ok = await read(m, sid, 3, artifact_id=digest, start=59990)  # open end: to the end of the artifact
        assert (out, ok) == (BIG[59990:], True)
        out, ok = await read(m, sid, 4, artifact_id=digest, start=0, end=30000)  # range wider than the cap
        assert ok and out.startswith(BIG[:20000]) and "truncated" in out

        out, ok = await read(m, sid, 5, artifact_id="f" * 64)
        assert (out, ok) == ("Error: artifact not found", False)
        out, ok = await read(m, sid, 6, artifact_id=_digest("secret"))  # stored under another session
        assert (out, ok) == ("Error: artifact not found", False)

        for idx, bad in enumerate(({"artifact_id": "short"}, {"artifact_id": "G" * 64}, {"artifact_id": 5},
                                   {"artifact_id": digest, "start": -1}, {"artifact_id": digest, "start": True},
                                   {"artifact_id": digest, "start": 10, "end": 5},
                                   {"artifact_id": digest, "end": "x"}, {}), start=10):
            out, ok = await read(m, sid, idx, **bad)
            assert not ok and out.startswith("Error:"), bad
        await m.stop()
    asyncio.run(body())


# read_artifact must get every guarantee an ordinary tool result gets between _resolve_calls and the context.

def _ctx_text(m: Manager, sid: str, call_id: str) -> str:
    return next(x["content"] for x in m.db.sessions.get_session(sid)["context"] if x.get("tool_call_id") == call_id)


def _result_event(m: Manager, sid: str, call_id: str) -> dict:
    return next(e["data"] for e in m.db.sessions.events(sid) if e["type"] == "tool_result" and e["data"]["id"] == call_id)


def test_parallel_read_artifact_calls_share_the_turn_budget(tmp_path):
    async def body():
        # 5,000-token window x 3 chars/token x 0.35 = 5,250 characters for the whole turn.
        m = Manager(make_cfg(tmp_path, context_tokens=5000), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        digest = _digest(BIG)
        m.db.sessions.put_artifact(sid, digest, BIG)
        calls = [call("read_artifact", i, artifact_id=digest) for i in range(1, 4)]
        assert await m.runner._resolve_calls(s, calls) is False
        first, second, third = (_ctx_text(m, sid, c["id"]) for c in calls)
        assert first.startswith(BIG[:5250]) and "output cut at 5250 characters" in first
        assert len(first) < 5250 + 300
        # The later calls see what the earlier ones used, so they fall to the 2,000-character floor.
        for later in (second, third):
            assert later.startswith(BIG[:2000]) and "output cut at 2000 characters" in later
            assert len(later) < 2000 + 300
        await m.stop()
    asyncio.run(body())


def test_read_artifact_goes_through_policy_and_emits_tool_call(tmp_path):
    from harness.policy import Policy

    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        digest = _digest(BIG)
        m.db.sessions.put_artifact(sid, digest, BIG)
        allowed = call("read_artifact", 1, artifact_id=digest, start=0, end=5)
        await m.runner._resolve_calls(s, [allowed])
        decision = next(e["data"] for e in m.db.sessions.events(sid) if e["type"] == "tool_call" and e["data"]["id"] == allowed["id"])
        assert decision["name"] == "read_artifact" and decision["decision"] == "allow"
        assert _ctx_text(m, sid, allowed["id"]) == BIG[:5]

        # A rule aimed at this artifact leaves the tool offered, so the call itself is refused.
        m.runner.policy = lambda _s: Policy([{"tool": "read_artifact", "action": "deny", "reason": "not today",
                                              "args": {"artifact_id": f"^{digest}$"}}])
        denied = call("read_artifact", 2, artifact_id=digest, start=0, end=5)
        await m.runner._resolve_calls(m.db.sessions.get_session(sid), [denied])
        assert "blocked by policy (not today)" in _ctx_text(m, sid, denied["id"])
        assert _result_event(m, sid, denied["id"])["ok"] is False
        await m.stop()
    asyncio.run(body())


def test_read_artifact_bad_arguments_count_as_invalid_tool_calls(tmp_path):
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        before = m.db.sessions.get_session(sid)["run"].get("invalid_tool_calls", 0)
        bad = [call("read_artifact", 1), call("read_artifact", 2, artifact_id="f" * 64, extra=1),
               call("read_artifact", 3, artifact_id="f" * 64, start="abc")]
        await m.runner._resolve_calls(s, bad)
        for c in bad:
            assert _ctx_text(m, sid, c["id"]).startswith("Error: bad arguments for read_artifact:")
        assert m.db.sessions.get_session(sid)["run"]["invalid_tool_calls"] == before + 3
        await m.stop()
    asyncio.run(body())


def test_read_artifact_is_only_available_where_it_is_offered(tmp_path):
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        digest = _digest("abc")
        m.db.sessions.put_artifact(sid, digest, "abc")
        m.db.sessions.update_session(sid, kind="chat")  # chat sessions are not offered the tool, so they cannot call it
        c = call("read_artifact", 1, artifact_id=digest)
        await m.runner._resolve_calls(m.db.sessions.get_session(sid), [c])
        assert "unknown tool 'read_artifact'" in _ctx_text(m, sid, c["id"])
        await m.stop()
    asyncio.run(body())


# Masking is only allowed where read_artifact is offered AND runnable: one predicate, Runner.artifact_tool_available.
PAGE = "<html>" + "lorem ipsum dolor " * 400 + "</html>"  # a fetched page well over the mask threshold


class _FakeWeb:
    tool_names = {"web_fetch"}

    def schemas(self):
        return [{"type": "function", "function": {
            "name": "web_fetch", "description": "fetch",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}}]

    async def call(self, name, args):
        return PAGE if args["url"] == "big" else "ok"


def _assert_nothing_masked(m: Manager, sid: str, call_id: str) -> None:
    context = m.db.sessions.get_session(sid)["context"]
    assert not any(str(x.get("content") or "").startswith(compaction.RECEIPT_PREFIX) for x in context)
    assert not any("read_artifact" in str(x.get("content") or "") for x in context if x["role"] != "system")
    assert _ctx_text(m, sid, call_id) == PAGE
    assert _result_event(m, sid, call_id)["artifact_id"] is None
    assert not [e for e in events(m, sid, "compaction") if e["tier"] == "mask"]
    assert m.db.sessions.full_artifact(sid, _digest(PAGE)) is None


def test_chat_session_fetching_a_long_page_is_never_masked(tmp_path):
    async def body():
        steps = [Completion(tool_calls=[call("web_fetch", 1, url="big")]),
                 Completion(tool_calls=[call("web_fetch", 2, url="small")]),
                 Completion(content="done")]
        script = Script(steps)
        m = Manager(make_cfg(tmp_path), chat=script)
        m.runner.web = _FakeWeb()
        await m.start()
        sid = m.create("read the page", kind="chat")["id"]
        await wait_status(m, sid, "done")
        _assert_nothing_masked(m, sid, "c1-web_fetch")
        for request in script.requests:  # the model was never shown a tool to follow a receipt with
            assert all("read_artifact" not in str(x.get("content") or "") for x in request if x["role"] == "tool")
        await m.stop()
    asyncio.run(body())


def test_agent_session_still_masks_the_same_fetch(tmp_path):
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        assert m.runner.artifact_tool_available(s)
        assert "read_artifact" in {t["function"]["name"] for t in m.runner.tool_schemas(s, m.runner.workspace(s))}
        call_id = await _seed_result(m, sid, 1, PAGE, name="web_fetch")
        _finish_turn(m, sid)
        await m.runner._maybe_compact(m.db.sessions.get_session(sid))
        assert _ctx_text(m, sid, call_id).startswith(compaction.RECEIPT_PREFIX)
        await m.stop()
    asyncio.run(body())


def test_denied_by_project_policy_removes_the_tool_and_disables_masking(tmp_path):
    async def body():
        rules = [{"tool": "read_artifact", "action": "deny", "reason": "no recovery here"}]
        m = Manager(make_cfg(tmp_path, rules=rules), chat=Script([Completion(content="done")]))
        await m.start()
        sid = m.create("task", project="guarded")["id"]
        s = await wait_status(m, sid, "done")
        assert not m.runner.artifact_tool_available(s)
        assert "read_artifact" not in {t["function"]["name"] for t in m.runner.tool_schemas(s, m.runner.workspace(s))}
        # A stale call (e.g. a model that remembers the tool) can neither run nor read stored artifacts.
        m.db.sessions.put_artifact(sid, _digest(PAGE), PAGE)
        stale = call("read_artifact", 9, artifact_id=_digest(PAGE))
        await m.runner._resolve_calls(s, [stale])
        assert "unknown tool 'read_artifact'" in _ctx_text(m, sid, stale["id"])
        await m.runner._execute(sid, call("read_artifact", 8, artifact_id=_digest(PAGE)), "read_artifact",
                                {"artifact_id": _digest(PAGE)}, m.runner.workspace(s))
        assert _ctx_text(m, sid, "c8-read_artifact") == "Error: unknown tool 'read_artifact'"

        call_id = await _seed_result(m, sid, 1, PAGE, name="web_fetch")
        _finish_turn(m, sid)
        await m.runner._maybe_compact(m.db.sessions.get_session(sid))
        assert _ctx_text(m, sid, call_id) == PAGE
        assert not [e for e in events(m, sid, "compaction") if e["tier"] == "mask"]
        await m.stop()
    asyncio.run(body())


def test_policy_change_after_masking_stops_further_masking(tmp_path):
    """A session resumed after the project's rules changed to deny the tool masks nothing more."""
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        first = await _seed_result(m, sid, 1, PAGE, name="web_fetch")
        _finish_turn(m, sid)
        await m.runner._maybe_compact(m.db.sessions.get_session(sid))
        assert _ctx_text(m, sid, first).startswith(compaction.RECEIPT_PREFIX)

        from harness.policy import Policy
        m.runner.policy = lambda _s: Policy([{"tool": "read_artifact", "action": "deny"}])
        second = await _seed_result(m, sid, 2, PAGE + "x", name="web_fetch")
        _finish_turn(m, sid)
        await m.runner._maybe_compact(m.db.sessions.get_session(sid))
        assert _ctx_text(m, sid, second) == PAGE + "x"
        assert len([e for e in events(m, sid, "compaction") if e["tier"] == "mask"]) == 1
        await m.stop()
    asyncio.run(body())


def test_hosted_backend_sessions_never_reach_masking(tmp_path):
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="done")]))
        s = await _session(m)
        sid = s["id"]
        assert m.runner.artifact_tool_available(s)
        for hosted in ("claude", "codex", "cursor"):
            assert not m.runner.artifact_tool_available({**s, "backend": hosted})
        # Hosted CLIs run through _run_cli, whose loop is not _loop, so _maybe_compact is not on their path.
        calls = []

        async def fake_cli(sid_, recovered=False):
            calls.append(sid_)
        m.runner._run_cli = fake_cli

        async def forbidden(_s):
            raise AssertionError("_maybe_compact must not run for a hosted backend")
        m.runner._maybe_compact = forbidden
        m.db.sessions.update_session(sid, backend="claude")
        await m.runner.run(sid)
        assert calls == [sid]
        await m.stop()
    asyncio.run(body())


def _notes(m: Manager, sid: str) -> list[str]:
    """What the model reads for each tool result, once a pass has masked what it can."""
    async def turn():
        s = m.db.sessions.get_session(sid)
        await m.runner.refresh_artifact_availability(s)  # as before each turn
        assert m.runner.artifact_tool_available(s)
        await m.runner._maybe_compact(s)
    asyncio.run(turn())
    return [c["content"] for c in m.db.sessions.get_session(sid)["context"] if c["role"] == "tool"]


def _idle(tmp_path) -> tuple[Manager, str]:
    m = Manager(make_cfg(tmp_path, context_tokens=200_000))
    m._spawn = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    return m, m.create("task")["id"]


ONE, TWO = "first " * 5000, "second " * 5000


def test_each_masked_result_names_its_own_output_when_an_id_repeats(tmp_path):
    m, sid = _idle(tmp_path)
    try:
        for output in (ONE, TWO):
            asyncio.run(_seed_result(m, sid, 0, output))
        _finish_turn(m, sid)
        notes = _notes(m, sid)
        assert all(note.startswith(compaction.RECEIPT_PREFIX) for note in notes)
        assert [_digest(output) in note for output, note in zip((ONE, TWO), notes, strict=True)] == [True, True]
        assert m.db.sessions.read_artifact(sid, _digest(ONE), 0, 6) == ("first ", False)
        # A pass after the first was masked: its note stays, and the next result still gets its own.
        asyncio.run(_seed_result(m, sid, 0, "third " * 5000))
        _finish_turn(m, sid)
        again = _notes(m, sid)
        assert again[:2] == notes and _digest("third " * 5000) in again[2]
    finally:
        m.db.close()


def test_a_failed_result_is_not_masked_for_a_later_success_with_its_id(tmp_path):
    m, sid = _idle(tmp_path)
    try:
        c = call("read_file", 0, path="big.txt")
        s = m.db.sessions.get_session(sid)
        m.db.sessions.update_session(sid, context=[*s["context"], {"role": "assistant", "content": None,
                                                                   "tool_calls": [c]}])
        asyncio.run(m.runner._record_result(sid, c, "read_file", ONE, ok=False))
        asyncio.run(_seed_result(m, sid, 0, TWO))
        _finish_turn(m, sid)
        failed, read = _notes(m, sid)
        assert failed == ONE and _digest(TWO) in read
    finally:
        m.db.close()


def test_a_result_that_a_rewind_took_back_is_not_named_for_the_one_that_stays(tmp_path):
    """The event log keeps both."""
    m, sid = _idle(tmp_path)
    try:
        asyncio.run(_seed_result(m, sid, 0, ONE))
        _finish_turn(m, sid)
        kept = m.db.sessions.get_session(sid)["context"]
        m.db.sessions.add_checkpoint(sid, 1, "a" * 40, "", "")
        asyncio.run(_seed_result(m, sid, 0, TWO))
        m.db.for_session(sid).write(m.runner.checkpointer.commit_rewind, sid, 1, (kept, {}))
        [note] = _notes(m, sid)
        assert _digest(ONE) in note
        third = "third " * 5000
        asyncio.run(_seed_result(m, sid, 0, third))
        _finish_turn(m, sid)
        assert [_digest(text) in note for text, note in zip((ONE, third), _notes(m, sid), strict=True)] == [True, True]
    finally:
        m.db.close()


def test_a_result_that_a_later_rewind_brings_back_is_named_again(tmp_path):
    """Back to the first checkpoint, then forward to the second, back once more, and on from there."""
    m, sid = _idle(tmp_path)
    try:
        saved = {}
        for turn, output in enumerate((ONE, TWO), start=1):
            asyncio.run(_seed_result(m, sid, 0, output))
            _finish_turn(m, sid)
            saved[turn] = m.db.sessions.get_session(sid)["context"]
            m.db.sessions.add_checkpoint(sid, turn, str(turn) * 40, "", "")

        def rewind(turn):
            m.db.for_session(sid).write(m.runner.checkpointer.commit_rewind, sid, turn, (saved[turn], {}))
        for turns, outputs in (((1, 2), (ONE, TWO)), ((1,), (ONE,)), ((2, 1, 2), (ONE, TWO))):
            for turn in turns:
                rewind(turn)
            notes = _notes(m, sid)
            assert [_digest(text) in note for text, note in zip(outputs, notes, strict=True)] == [True] * len(notes)
        third = "third " * 5000
        rewind(1)
        asyncio.run(_seed_result(m, sid, 0, third))
        _finish_turn(m, sid)
        assert [_digest(text) in note for text, note in zip((ONE, third), _notes(m, sid), strict=True)] == [True, True]
    finally:
        m.db.close()


def test_a_result_stays_when_the_log_no_longer_tells_which_one_it_is(tmp_path):
    """The checkpoint that a rewind went back to is gone, so either result of the id could be the one that stays."""
    m, sid = _idle(tmp_path)
    try:
        asyncio.run(_seed_result(m, sid, 0, ONE))
        asyncio.run(_seed_result(m, sid, 1, ONE))
        _finish_turn(m, sid)
        kept = m.db.sessions.get_session(sid)["context"]
        m.db.sessions.add_checkpoint(sid, 1, "a" * 40, "", "")
        asyncio.run(_seed_result(m, sid, 0, TWO))
        m.db.for_session(sid).write(m.runner.checkpointer.commit_rewind, sid, 1, (kept, {}))
        m.db.sessions.delete_checkpoints(sid, [1])
        repeated, single = _notes(m, sid)
        assert repeated == ONE[:20000] and _digest(ONE) in single
    finally:
        m.db.close()


def test_a_result_from_before_a_fork_does_not_get_the_outcome_of_a_later_one(tmp_path):
    """A fork's log starts at the fork, so what it inherited has no outcome and stays as it is."""
    m, sid = _idle(tmp_path)
    try:
        c = call("read_file", 0, path="big.txt")
        s = m.db.sessions.get_session(sid)
        m.db.sessions.update_session(sid, context=[
            *s["context"], {"role": "assistant", "content": None, "tool_calls": [c]},
            {"role": "tool", "tool_call_id": c["id"], "content": ONE}])
        asyncio.run(_seed_result(m, sid, 0, TWO))
        _finish_turn(m, sid)
        inherited, own = _notes(m, sid)
        assert inherited == ONE and _digest(TWO) in own
    finally:
        m.db.close()


def test_an_inherited_result_does_not_get_the_output_that_a_rewind_removed(tmp_path):
    """In a fork, an id that is in the log once can still belong to a result from before the fork."""
    m, sid = _idle(tmp_path)
    try:
        c = call("read_file", 0, path="big.txt")
        s = m.db.sessions.get_session(sid)
        m.db.sessions.update_session(sid, context=[
            *s["context"], {"role": "assistant", "content": None, "tool_calls": [c]},
            {"role": "tool", "tool_call_id": c["id"], "content": ONE}])
        m.db.sessions.add_checkpoint(sid, 1, "a" * 40, "", "")
        m.runner.bus.emit(sid, "forked", {"parent": "s-parent", "turn": 1})
        _finish_turn(m, sid)
        kept = m.db.sessions.get_session(sid)["context"]
        asyncio.run(_seed_result(m, sid, 0, TWO))
        m.db.for_session(sid).write(m.runner.checkpointer.commit_rewind, sid, 1, (kept, {}))
        m.db.sessions.delete_checkpoints(sid, [1])
        assert _notes(m, sid) == [ONE]
        asyncio.run(_seed_result(m, sid, 0, TWO))  # what comes after the rewind is certain again
        _finish_turn(m, sid)
        inherited, own = _notes(m, sid)
        assert inherited == ONE and _digest(TWO) in own
    finally:
        m.db.close()
