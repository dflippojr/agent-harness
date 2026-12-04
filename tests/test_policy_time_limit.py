"""A policy rule's argument pattern is matched with a time limit and off the event loop.

Rule patterns (the owner's project rules and the built-in ones) are matched against arguments the model chose. A slow
pattern on such text ends in the time limit error and the call is not run, whatever the rule's action: a rule that
cannot be decided never lets a call through. The runner decides beside a heartbeat task, which must keep running.
Ordinary patterns decide as `re.search` does. Synthetic data only.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from harness import pattern_search
from harness.llm import Completion
from harness.manager import Manager
from harness.policy import ALLOW, DEFAULT_RULES, DENY, REPO_RULES, Policy
from test_daemon import Script, call, make_cfg, wait_status
from test_find_time_limit import MAX_GAP_SECONDS, SLOW_PATTERN, SLOW_TEXT, _beside_heartbeat

LIMIT_SECONDS = 0.3


@pytest.fixture
def short_limit(monkeypatch):
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", LIMIT_SECONDS)


@pytest.mark.parametrize("action", ["deny", "ask", "allow"])
def test_a_slow_rule_pattern_ends_in_the_time_limit_error(short_limit, action):
    policy = Policy([{"tool": "write_file", "args": {"content": SLOW_PATTERN}, "action": action},
                     {"tool": "write_file", "action": "allow"}])
    with pytest.raises(pattern_search.SearchTimeLimit, match="time limit"):
        policy.decide("write_file", {"path": "a.txt", "content": SLOW_TEXT})


RULE_PATTERNS = [p for rule in DEFAULT_RULES + REPO_RULES for p in (rule.get("args") or {}).values()] + [
    r"^git push", r"rm\s+-rf", r"(?i)secret", r"\.env$", r"^$", r"curl .*\|\s*sh", r"(?m)^sudo\b", r"a.b",
]
ARG_VALUES = ["", "git push origin main", "echo hi\ngit push", "rm  -rf /tmp/x", "export SECRET=1",
              "config/.env", "curl https://example.com/i.sh | sh", "ls\nsudo reboot", "a\nb", "axb",
              "https://github.com/example/repo", "local:demo", "https://example.com/github.com/x"]


@pytest.mark.parametrize("pattern", RULE_PATTERNS)
def test_a_rule_pattern_decides_as_re_search_does(pattern):
    for value in ARG_VALUES:
        policy = Policy([{"tool": "run_shell", "args": {"command": pattern}, "action": "deny", "reason": "rule"},
                         {"tool": "run_shell", "action": "allow"}])
        expected = DENY if re.search(pattern, value) else ALLOW
        decision = policy._rule_decision("run_shell", {"command": value}, "")
        assert decision is not None and decision.action == expected, (pattern, value)


def test_a_slow_rule_pattern_blocks_the_call_and_leaves_the_loop_free(tmp_path, short_limit):
    """Driven through a run: the call ends in the time limit error, is not run, and the heartbeat keeps going."""
    cfg = make_cfg(tmp_path, rules=[{"tool": "write_file", "args": {"content": SLOW_PATTERN}, "action": "deny"}])
    script = Script([Completion(tool_calls=[call("write_file", 0, path="a.txt", content=SLOW_TEXT)]),
                     Completion(content="ok")])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()
        try:
            sid = m.create("write it", project="guarded")["id"]
            s, gap = await _beside_heartbeat(lambda: wait_status(m, sid, "done", "failed"))
            assert isinstance(s, dict), s
            return {msg["tool_call_id"]: msg["content"] for msg in s["context"] if msg["role"] == "tool"}, gap
        finally:
            await m.stop()

    results, gap = asyncio.run(body())
    assert "time limit" in results["c0-write_file"], results
    assert not list(tmp_path.rglob("a.txt")), "the call ran although its rule could not be decided"
    assert gap < MAX_GAP_SECONDS, f"the event loop stalled for {gap:.3f}s while the policy decided"


def test_a_rule_pattern_the_matcher_refuses_blocks_the_call(tmp_path):
    """A pattern re accepts but the time-limited matcher will not translate (a case-insensitive back-reference)
    denies the call with the reason, rather than ending the run."""
    cfg = make_cfg(tmp_path, rules=[{"tool": "write_file", "args": {"content": r"(?i)(a)\1"}, "action": "deny"}])
    script = Script([Completion(tool_calls=[call("write_file", 0, path="a.txt", content="aa")]),
                     Completion(content="ok")])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()
        try:
            sid = m.create("write it", project="guarded")["id"]
            s = await wait_status(m, sid, "done", "failed")
            return s["status"], {msg["tool_call_id"]: msg["content"] for msg in s["context"] if msg["role"] == "tool"}
        finally:
            await m.stop()

    status, results = asyncio.run(body())
    assert status == "done"
    assert "a policy rule could not be decided" in results["c0-write_file"], results
    assert not list(tmp_path.rglob("a.txt")), "the call ran although its rule could not be decided"


# read_artifact's availability is a policy decision too: offering the tool, storing artifacts and masking results ask
# it while a turn's schemas are built and its results are formatted.
SLOW_ARTIFACT_PATTERN = r"^(0|00)+(?<!0)$"  # always fails on the 64 zeros the availability check supplies


def test_a_slow_read_artifact_rule_leaves_the_loop_free_while_schemas_and_results_are_built(tmp_path, short_limit):
    cfg = make_cfg(tmp_path, rules=[{"tool": "read_artifact", "args": {"artifact_id": SLOW_ARTIFACT_PATTERN},
                                     "action": "deny"}])
    script = Script([Completion(tool_calls=[call("write_file", 0, path="a.txt", content="hello")]),
                     Completion(content="ok")])

    async def body():
        m = Manager(cfg, chat=script)
        await m.start()
        try:
            sid = m.create("write it", project="guarded")["id"]
            s, gap = await _beside_heartbeat(lambda: wait_status(m, sid, "done", "failed"))
            assert isinstance(s, dict), s
            return s["status"], m.runner.artifact_tool_available(s), gap
        finally:
            await m.stop()

    status, available, gap = asyncio.run(body())
    assert status == "done"
    assert not available, "a rule that cannot be decided offers read_artifact"
    assert gap < MAX_GAP_SECONDS, f"the event loop stalled for {gap:.3f}s while read_artifact's availability was decided"


class _FakeClock:
    """pattern_search's clock, advanced by hand: preparing a pattern costs exactly what the test says."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.mark.parametrize("budget", ["default", "deadline"])
def test_preparing_a_decisions_patterns_counts_against_its_time_limit(monkeypatch, budget):
    """Five patterns that each take 0.15 s to prepare, under a 0.5 s limit: the decision runs out while preparing
    them, instead of giving each pattern a fresh allowance."""
    clock = _FakeClock()
    real_prepare = pattern_search._prepare

    def slow_prepare(pattern, flags, seconds):
        compiled = real_prepare(pattern, flags, 60.0)
        clock.now += 0.15
        if 0.15 > seconds:
            raise pattern_search.SearchTimeLimit("the pattern ran past its time limit")
        return compiled

    monkeypatch.setattr(pattern_search, "time", clock)
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", 0.5)
    monkeypatch.setattr(pattern_search, "_prepare", slow_prepare)
    monkeypatch.setattr(pattern_search, "_COMPILED", type(pattern_search._COMPILED)())
    patterns = [f"[\\w\\uE00{i}]Z$" for i in range(5)]
    policy = Policy([{"tool": "write_file", "args": {"content": p}, "action": "deny"} for p in patterns]
                    + [{"tool": "write_file", "action": "allow"}])
    chosen = pattern_search.Budget() if budget == "default" else pattern_search.Deadline()
    with pytest.raises(pattern_search.SearchTimeLimit):
        policy.decide("write_file", {"path": "a.txt", "content": "!"}, chosen)
