"""A policy prepares its rule patterns once, when it is loaded; its decisions only match.

Loading an effective policy prepares and validates every argument pattern of its rules under one load time limit,
and keeps the prepared patterns with it, apart from the search cache that other tool calls share. A decision reads
them and never prepares. A rule whose pattern was refused, or was not prepared within the load limit, denies when a
call reaches it; every other rule decides as before. Synthetic data only.
"""
from __future__ import annotations

import contextlib
import time
import types
import uuid

import pytest

from harness import pattern_search
from harness import policy as policy_module
from harness.policy import ALLOW, DENY, Policy

LOAD_SECONDS = 2.0
SLOW = "SLOWPREP"  # a pattern holding this costs the fake clock what the test sets
REFUSED = r"(?i)(a)\1"  # re accepts it; the time-limited matcher does not translate it


class _FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    @staticmethod
    def perf_counter() -> float:
        """The real clock: it sizes the slices a case-insensitive set is worked out in, not a time limit."""
        return time.perf_counter()


@pytest.fixture
def token():
    """Patterns unique to one test, so no earlier load or search has prepared them."""
    return uuid.uuid4().hex[:10]


@pytest.fixture
def slow_preparation(monkeypatch):
    """Preparing a pattern that holds SLOW costs `cost[0]` seconds on a fake clock; others cost nothing."""
    clock, cost = _FakeClock(), [0.0]
    real_prepare = pattern_search._prepare

    def prepare(pattern, flags, seconds, deadline):
        prepared = real_prepare(pattern, flags, 60.0, clock.now + 60.0)
        if SLOW in pattern:
            clock.now += min(cost[0], seconds)
            if cost[0] > seconds:
                raise pattern_search.SearchTimeLimit("the pattern ran past its time limit")
        return prepared

    monkeypatch.setattr(pattern_search, "time", clock)
    monkeypatch.setattr(pattern_search, "_prepare", prepare)
    monkeypatch.setattr(policy_module, "LOAD_SECONDS", LOAD_SECONDS, raising=False)
    return cost


def test_repeated_decisions_only_match_while_another_session_churns_the_search_cache(monkeypatch, token):
    rules = [{"tool": "write_file", "args": {"content": f"^{token}-{i}-[a-z]+$"}, "action": "deny"} for i in range(5)]
    rules.append({"tool": "write_file", "action": "allow"})
    matching = {"path": "a.txt", "content": f"{token}-3-abc"}
    assert Policy(rules).decide("write_file", matching).action == DENY
    for i in range(3 * pattern_search._COMPILED_ENTRIES):  # another session's searches, each a new pattern
        pattern_search.compile_pattern(f"{token}-churn-{i}")

    def no_preparing(*_args, **_kwargs):
        raise AssertionError("a decision prepared a rule pattern")

    monkeypatch.setattr(pattern_search, "_prepare", no_preparing)
    for _ in range(5):
        policy = Policy(rules)  # the runner builds the effective policy afresh for each decision
        assert policy.decide("write_file", matching, pattern_search.Deadline()).action == DENY
        assert policy.decide("write_file", {"path": "a.txt", "content": "hello"}).action == ALLOW


def test_a_first_unconditional_allow_allows_although_later_patterns_are_slow_or_refused(slow_preparation, token):
    slow_preparation[0] = 3 * LOAD_SECONDS
    rules = [{"tool": "write_file", "action": "allow"},
             {"tool": "write_file", "args": {"content": REFUSED}, "action": "deny"}]
    rules += [{"tool": "write_file", "args": {"content": f"{SLOW}{token}{i}$"}, "action": "deny"} for i in range(3)]
    for budget in (pattern_search.Budget(), pattern_search.Deadline()):
        decision = Policy(rules).decide("write_file", {"path": "a.txt", "content": "!"}, budget)
        assert decision.action == ALLOW, decision


@pytest.mark.parametrize("failing", ["refused", "over the load limit"])
def test_a_pattern_that_failed_to_load_denies_only_its_own_rule(slow_preparation, token, failing):
    slow_preparation[0] = 3 * LOAD_SECONDS
    bad = REFUSED if failing == "refused" else f"{SLOW}{token}$"
    rules = [{"tool": "write_file", "args": {"content": f"^ok-{token}$"}, "action": "deny", "reason": "kept"},
             {"tool": "edit_file", "args": {"new_text": bad}, "action": "allow"},
             {"tool": "write_file", "action": "allow"},
             {"tool": "edit_file", "action": "allow"}]
    policy = Policy(rules)
    edit = policy.decide("edit_file", {"path": "a.txt", "old_text": "x", "new_text": "y"})
    assert edit.action == DENY and "a policy rule could not be decided" in edit.reason, edit
    kept = policy.decide("write_file", {"path": "a.txt", "content": f"ok-{token}"})
    assert (kept.action, kept.reason) == (DENY, "kept")
    assert policy.decide("write_file", {"path": "a.txt", "content": "other"}).action == ALLOW
    assert list(policy.load().failed) == [bad], "the load does not record the pattern it could not prepare"


def test_loading_counts_every_pattern_against_one_load_limit(slow_preparation, token):
    """Five patterns that each take 0.6 s to prepare, under a 2 s load limit: the first three are prepared, the
    last two are recorded as not prepared, and only their rules deny."""
    slow_preparation[0] = 0.6
    patterns = [f"{SLOW}{token}{i}Z$" for i in range(5)]
    policy = Policy([{"tool": "write_file", "args": {"content": p}, "action": "deny"} for p in patterns]
                    + [{"tool": "write_file", "action": "allow"}])
    assert list(policy.load().failed) == patterns[3:]
    decision = policy.decide("write_file", {"path": "a.txt", "content": "!"}, pattern_search.Deadline())
    assert decision.action == DENY and decision.undecided and "could not be decided" in decision.reason, decision


def test_the_runner_loads_a_policy_before_deciding_so_its_decisions_only_match(tmp_path, monkeypatch, token):
    """The runner's decisions (a tool call, read_artifact's availability) load a new rule set as a job of its own;
    the decision that follows only matches."""
    import asyncio
    import threading

    from harness.manager import Manager
    from test_daemon import make_cfg

    rules = [{"tool": "write_file", "args": {"content": f"^{token}-write$"}, "action": "deny", "reason": "rule"},
             {"tool": "read_artifact", "args": {"artifact_id": f"^{token}-artifact$"}, "action": "deny"}]
    inside, prepared_inside, loads = threading.local(), [], []
    real_decide, real_prepare_all = Policy.decide, policy_module._prepare_all

    def decide(self, *args, **kwargs):
        inside.on = True
        try:
            return real_decide(self, *args, **kwargs)
        finally:
            inside.on = False

    def prepare_all(patterns):
        loads.append(patterns)
        if getattr(inside, "on", False):
            prepared_inside.append(patterns)
        return real_prepare_all(patterns)

    monkeypatch.setattr(Policy, "decide", decide)
    monkeypatch.setattr(policy_module, "_prepare_all", prepare_all)
    m = Manager(make_cfg(tmp_path, rules=rules))
    sid = "s-load"
    m.db.sessions.insert_session({"id": sid, "title": "t", "project": "guarded", "target": "tower", "model": "m",
                                  "backend": "local", "status": "running", "workspace": str(tmp_path),
                                  "created_at": 1.0, "updated_at": 1.0, "context": [], "run": {"run_id": "r"}})
    s = m.db.sessions.get_session(sid)
    try:
        write = asyncio.run(m.runner._decide_off_loop(s, "write_file", {"path": "a.txt", "content": f"{token}-write"}))
        asyncio.run(m.runner.refresh_artifact_availability(s))
    finally:
        m.runner.policy_checks.close()
        m.db.close()
    assert (write.action, write.reason) == (DENY, "rule"), write
    assert loads, "the rule set was never loaded"
    assert prepared_inside == [], "a decision prepared the rule set's patterns"


@pytest.fixture
def short_load(monkeypatch):
    """A short load limit, so a load that waits for the turn to prepare gives up quickly."""
    monkeypatch.setattr(policy_module, "LOAD_SECONDS", 0.3, raising=False)


@contextlib.contextmanager
def turn_to_prepare_held():
    """Another preparation holds pattern_search's one turn to prepare until the block ends."""
    assert pattern_search._PREPARING.acquire(timeout=30), "the turn to prepare was not free"
    try:
        yield
    finally:
        pattern_search._PREPARING.release()


def _rules(token):
    return [{"tool": "write_file", "args": {"content": f"^{token}-ok$"}, "action": "allow"},
            {"tool": "write_file", "action": "deny", "reason": "fallback"}]


def test_a_rule_set_loaded_while_the_turn_to_prepare_was_held_is_prepared_again_once_it_is_free(
        monkeypatch, short_load, token):
    """The runner's path: a load that waits past the load limit for the turn to prepare denies the rules it could
    not prepare, and a later decision loads the rule set again and decides by them."""
    import asyncio

    from harness.policy_checks import PolicyChecks

    monkeypatch.setattr(policy_module, "RETRY_SECONDS", 0.0, raising=False)
    args = {"path": "a.txt", "content": f"{token}-ok"}
    checks = PolicyChecks(workers=1)

    def decide(policy):
        return asyncio.run(checks.decide("s-held", lambda budget: policy.decide("write_file", args, budget), policy))

    try:
        with turn_to_prepare_held():
            held = decide(Policy(_rules(token)))
        assert held.action == DENY and held.undecided, held
        after = decide(Policy(_rules(token)))
        assert after.action == ALLOW, after
    finally:
        checks.close()
    assert Policy(_rules(token)).decide("write_file", args).action == ALLOW
    assert not Policy(_rules(token)).load().failed


def test_patterns_not_prepared_within_the_load_limit_are_tried_again_after_the_retry_interval(monkeypatch, token):
    """Within the retry interval a load keeps what it could not prepare as denied; after it, a load (never a
    decision) prepares only those patterns again. A pattern the matcher refused stays refused without being prepared
    again."""
    clock, slow, prepared = [5000.0], [True], []
    monkeypatch.setattr(policy_module, "time", types.SimpleNamespace(monotonic=lambda: clock[0]), raising=False)
    monkeypatch.setattr(policy_module, "RETRY_SECONDS", 30.0, raising=False)
    real_prepare = pattern_search._prepare

    def prepare(pattern, *rest):
        prepared.append(pattern)
        if slow[0] and token in pattern:
            raise pattern_search.SearchTimeLimit("the pattern ran past its time limit")
        return real_prepare(pattern, *rest)

    monkeypatch.setattr(pattern_search, "_prepare", prepare)
    rules = _rules(token) + [{"tool": "edit_file", "args": {"new_text": REFUSED}, "action": "allow"}]
    args = {"path": "a.txt", "content": f"{token}-ok"}
    first = Policy(rules)
    assert first.decide("write_file", args).undecided
    assert list(first.load().failed) == [f"^{token}-ok$", REFUSED]
    slow[0] = False
    clock[0] += 10.0
    prepared.clear()
    soon = Policy(rules)
    assert list(soon.load().failed) == [f"^{token}-ok$", REFUSED], "a load within the retry interval prepared again"
    assert soon.decide("write_file", args).undecided
    assert prepared == [], prepared
    clock[0] += 30.0
    assert Policy(rules).decide("write_file", args).undecided, "a decision prepared the rule set's patterns"
    assert prepared == [], prepared
    later = Policy(rules)
    assert list(later.load().failed) == [REFUSED]
    assert later.decide("write_file", args).action == ALLOW
    assert prepared == [f"^{token}-ok$"], prepared
