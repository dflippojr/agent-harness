"""The refresh of a member's repository waits for whatever else works in it. No session's workspace takes part, so this runs
on every system."""

from __future__ import annotations

import subprocess

from harness import member_github
from test_one_merge_at_a_time import waits_for_it


def test_the_refresh_of_a_members_repository_waits_too(tmp_path, monkeypatch):
    repo, seen = tmp_path / "repo", []
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setattr(member_github.ga, "git_executable", lambda _cfg: "git")
    monkeypatch.setattr(member_github.ga, "broker_env", lambda *_: None)
    monkeypatch.setattr(member_github.ga, "member_dir", lambda *_: tmp_path)
    waits_for_it(repo, lambda: seen.append(member_github._fast_forward(None, "u", repo)))
    assert seen == [""]
