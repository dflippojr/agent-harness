"""The filters in the git settings of the host's owner or system (Git LFS, say) take no part when the host checks out
the files of a workspace. A fork has the files of the checkpoint, and its commits stay as they are."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git

from harness import checkpoints, clone, projects
from harness.changes import workspace_changes
from harness.checkpointer import Checkpointer
from harness.config import Project

pytestmark = needs_host_git
IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}


def sh(cwd: Path, *args: str) -> str:
    """Git as in a session's container: without the host's settings."""
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


@pytest.fixture(params=["system", "owner"])
def case(request, tmp_path, monkeypatch):
    """A session's workspace with a file in the form that filter `big` gives it in a commit (`stored:<text>`), and a
    host whose git settings have that filter. Like Git LFS it is required, and here it can't get any content."""
    root, marker = tmp_path / "root", tmp_path / "smudged"
    (root / "store").mkdir(parents=True)
    settings = root / "settings"
    settings.write_text(f'[filter "big"]\n\tsmudge = "touch \'{marker}\'; false"\n\tclean = sed s/^/stored:/\n'
                        "\trequired = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM" if request.param == "system" else "GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL" if request.param == "system" else "GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):   # the same commit ids in every run, but for a date given
        monkeypatch.setenv(key, os.environ.get(key, "@1700000000 +0000"))
    source, ws = root / "source", root / "workspaces" / "s1"
    source.mkdir()
    sh(source, "init", "-q", "-b", "main")
    (source / "f").write_text("1\n", encoding="utf-8")
    sh(source, "add", "-A")
    sh(source, "commit", "-q", "-m", "one")
    project = Project(name="p", repo=str(source))
    fields = projects.prepare(project, ws, "s1")
    (ws / ".gitattributes").write_text("*.bin filter=big\n", encoding="utf-8")
    (ws / "a.bin").write_text("stored:one\n", encoding="utf-8")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "a file for the filter")
    return SimpleNamespace(root=root, ws=ws, source=source, project=project, marker=marker, branch=fields["branch"],
                           head=sh(ws, "rev-parse", "HEAD"), store=checkpoints.Store(root / "store" / "s1"))


def fork(case, turn_sha: str) -> Path:
    """`Checkpointer.prepare_fork` for a session at this checkpoint."""
    ws = case.root / "workspaces" / "s2"
    ckpt = {"head": case.head, "sha": turn_sha}
    this = SimpleNamespace(refuse_host_git_fork=lambda *a: None, checkpoint=lambda *a: ckpt,
                           store=lambda s: case.store, _fork_clone=Checkpointer._fork_clone,
                           _compare_content=Checkpointer._compare_content)
    Checkpointer.prepare_fork(this, {"id": "s1", "workspace": str(case.ws), "base_branch": "main"}, 1, "s2", ws)
    return ws


def host_status(ws: Path) -> str:
    return projects.git(ws, "status", "--porcelain", read_only=True).out


def test_a_fork_starts_no_filter_of_the_host(case):
    ws = fork(case, case.store.snapshot(case.ws, "s1", 1, case.head, case.branch))
    assert not case.marker.exists()
    assert (ws / "a.bin").read_text(encoding="utf-8") == "stored:one\n"
    assert sh(ws, "rev-parse", "HEAD") == case.head and sh(ws, "status", "--porcelain") == ""


def test_a_fork_has_the_files_of_the_checkpoint_and_the_commit_of_the_session(case):
    """The file is in the workspace as a person uses it, and its stored form is in the commit."""
    (case.ws / "a.bin").write_text("one\n", encoding="utf-8")
    ws = fork(case, case.store.snapshot(case.ws, "s1", 1, case.head, case.branch))
    assert (ws / "a.bin").read_text(encoding="utf-8") == "one\n"
    assert host_status(ws) == ""
    assert projects.snapshot(ws, "work") is False       # nothing has changed since the commit
    assert sh(ws, "show", "HEAD:a.bin") == "stored:one"


def test_a_fork_keeps_work_that_is_not_committed(case):
    (case.ws / "a.bin").write_text("two\n", encoding="utf-8")
    (case.ws / "f").write_text("changed\n", encoding="utf-8")
    (case.ws / "new").write_text("new\n", encoding="utf-8")
    ws = fork(case, case.store.snapshot(case.ws, "s1", 1, case.head, case.branch))
    assert host_status(ws).split("\n") == [" M a.bin", " M f", "?? new", ""]
    assert projects.snapshot(ws, "work") is True
    assert sh(ws, "show", "HEAD:a.bin") == "stored:two"


@pytest.mark.parametrize("text", ["one\n", "another:on\n"], ids=["another size", "the same size"])
def test_a_fork_works_when_a_filter_fails(case, text):
    """At worst it shows the file as changed."""
    (case.ws / "a.bin").write_text(text, encoding="utf-8")
    sha = case.store.snapshot(case.ws, "s1", 1, case.head, case.branch)
    (case.root / "settings").write_text('[filter "big"]\n\tsmudge = false\n\tclean = false\n\trequired = true\n',
                                        encoding="utf-8")
    ws = fork(case, sha)
    assert (ws / "a.bin").read_text(encoding="utf-8") == text
    assert sh(ws, "rev-parse", "HEAD") == case.head
    if text == "one\n":     # of another size, so git sees the change without the filter
        assert host_status(ws) == " M a.bin\n"


def test_a_project_with_a_filter_looks_the_same_in_a_new_session(case):
    settings = case.root / "settings"
    settings.write_text('[filter "big"]\n\tsmudge = sed s/^stored://\n\tclean = sed s/^/stored:/\n', encoding="utf-8")
    (case.source / ".gitattributes").write_text("*.bin filter=big\n", encoding="utf-8")
    (case.source / "b.bin").write_text("stored:b\n", encoding="utf-8")
    sh(case.source, "add", "-A")
    sh(case.source, "commit", "-q", "-m", "stored")
    ws = case.root / "workspaces" / "s3"
    projects.prepare(case.project, ws, "s3")
    assert (ws / "b.bin").read_text(encoding="utf-8") == "b\n"
    assert host_status(ws) == "" and projects.snapshot(ws, "work") is False


@pytest.mark.parametrize("call", ["save", "status", "changes", "rewind", "refresh", "member refresh"])
def test_no_other_call_in_a_workspace_makes_files_with_a_filter(case, call):
    sha = case.store.snapshot(case.ws, "s1", 1, case.head, case.branch)
    (case.ws / "a.bin").write_text("two\n", encoding="utf-8")
    (case.ws / "new.bin").write_text("three\n", encoding="utf-8")
    if call == "save":
        assert projects.snapshot(case.ws, "work") is True
        assert sh(case.ws, "show", "HEAD:new.bin") == "stored:three"
    elif call == "status":
        assert "a.bin" in host_status(case.ws)
    elif call == "changes":
        workspace_changes(case.ws)
    elif call == "rewind":
        checkpoints.reset_branch(case.ws, case.head, case.branch)
        assert case.store.restore(case.ws, sha) == []
        assert (case.ws / "a.bin").read_text(encoding="utf-8") == "stored:one\n"
    elif call == "refresh":
        assert projects.refresh_origin(case.project, case.ws) == ""
    else:
        assert clone.isolated_refresh_origin(case.ws, case.source, case.root) == ""
    assert not case.marker.exists()
