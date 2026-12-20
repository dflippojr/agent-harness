"""Whether read_artifact is offered depends on the session's own workspace when a rule reads it.

An answer that depends only on the rules (the policy's fingerprint and the tool) may be kept and reused by every
session with those rules. An answer from a rule that looks at the workspace (workspace_read, which checks for links
along the path) is decided again for each session at each refresh, on the policy pool, and never shared: two
workspaces with identical rules get their own answers, and a link made after one answer changes the next.
Synthetic data only.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from harness.manager import Manager
from test_daemon import make_cfg

PROBE_NAME = "0" * 64  # the artifact id the availability check supplies
RULES = [{"tool": "read_artifact", "workspace_read": "artifact_id", "action": "allow"},
         {"tool": "read_artifact", "action": "deny"}]
PURE_RULES = [{"tool": "read_artifact", "action": "allow"}]


def _session(sid: str, workspace) -> dict:
    return {"id": sid, "kind": "agent", "backend": "local", "target": "tower", "project": "guarded",
            "workspace": str(workspace)}


def _link_out(workspace, outside) -> None:
    try:
        os.symlink(outside, workspace / PROBE_NAME, target_is_directory=True)
    except OSError as e:  # Windows without the right to make links
        pytest.skip(f"cannot make a symlink here: {e}")


@pytest.fixture
def manager(tmp_path):
    managers = []

    def make(rules):
        m = Manager(make_cfg(tmp_path, rules=rules))
        managers.append(m)
        return m
    yield make
    for m in managers:
        m.runner.policy_checks.close()
        m.db.close()


def _offered(runner, s) -> bool:
    asyncio.run(runner.refresh_artifact_availability(s))
    return runner.artifact_tool_available(s)


def test_identical_rules_on_two_workspaces_give_each_its_own_answer(manager, tmp_path):
    runner = manager(RULES).runner
    a, b, outside = tmp_path / "ws-a", tmp_path / "ws-b", tmp_path / "outside"
    for folder in (a, b, outside):
        folder.mkdir()
    _link_out(b, outside)
    sa, sb = _session("s-a", a), _session("s-b", b)
    assert runner.policy(sa).fingerprint() == runner.policy(sb).fingerprint()
    assert _offered(runner, sa) is True
    assert _offered(runner, sb) is False, "a workspace with a link was offered read_artifact on another's answer"
    assert _offered(runner, sa) is True


def test_a_link_made_after_an_answer_changes_the_next_answer(manager, tmp_path):
    runner = manager(RULES).runner
    a, outside = tmp_path / "ws-a", tmp_path / "outside"
    a.mkdir()
    outside.mkdir()
    s = _session("s-a", a)
    assert _offered(runner, s) is True
    _link_out(a, outside)
    assert _offered(runner, s) is False, "a link made after the first answer was not seen"


def test_an_answer_that_depends_only_on_the_rules_is_kept(manager, tmp_path, monkeypatch):
    runner = manager(PURE_RULES).runner
    a, b = tmp_path / "ws-a", tmp_path / "ws-b"
    a.mkdir()
    b.mkdir()
    assert _offered(runner, _session("s-a", a)) is True
    calls = []
    real = runner._policy_decide

    async def counting(*args):
        calls.append(args)
        return await real(*args)

    monkeypatch.setattr(runner, "_policy_decide", counting)
    assert _offered(runner, _session("s-b", b)) is True
    assert calls == [], "an answer that depends only on the rules was decided again"
