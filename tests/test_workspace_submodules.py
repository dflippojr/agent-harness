"""Git calls in a workspace leave submodules alone: none of them starts git inside a checked-out submodule or uses the
submodule's own settings, and a changed submodule pointer still shows and is still committed."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from host_git import needs_host_git

from harness import clone, projects
from harness.config import Project

IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    """No settings of this computer's user or system: only what a test sets."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)


def sh(repo: Path, *args: str, check: bool = True) -> str:
    """Plain git, as the session's own shell runs it."""
    done = subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60)
    return done.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    (path / "f").write_text("1\n", encoding="utf-8")
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", "one")
    return path


@dataclass
class Case:
    root: Path
    source: Path
    ws: Path
    marker: Path

    @property
    def lib(self) -> Path:
        return self.ws / "lib"

    @property
    def project(self) -> Project:
        return Project(name="p", repo=str(self.source))


def use_own_settings(case: Case, repo: Path) -> None:
    """Settings of `repo` alone that name a program: running it leaves the marker file."""
    script = case.root / "program.sh"
    if not script.exists():
        # With arguments it stands in for ssh or a hook and fails; without, for a filter, and passes the content on.
        script.write_text(f'#!/bin/sh\necho "$PWD $*" >> "{case.marker}"\n[ $# -gt 0 ] && exit 1\nexec cat\n',
                          encoding="utf-8")
        script.chmod(0o755)
    for key in ("core.sshCommand", "core.fsmonitor", "core.alternateRefsCommand", "filter.z.clean", "filter.z.smudge",
                "diff.z.textconv", "diff.external"):
        sh(repo, "config", key, str(script))
    sh(repo, "config", "remote.origin.url", "ssh://nowhere.invalid/x")
    git_dir = Path(sh(repo, "rev-parse", "--absolute-git-dir"))
    for hook in ("post-index-change", "reference-transaction", "pre-push", "post-checkout"):
        (git_dir / "hooks").mkdir(exist_ok=True)
        (git_dir / "hooks" / hook).write_bytes(script.read_bytes())
        (git_dir / "hooks" / hook).chmod(0o755)
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info" / "attributes").write_text("* filter=z diff=z\n", encoding="utf-8")


def edit(repo: Path, text: str = "2\n") -> None:
    """Change `f` to a text of the same length: git takes another length for a change without reading the file."""
    (repo / "f").write_text(text, encoding="utf-8")
    os.utime(repo / "f", (1, 1))   # never the time in the index


@pytest.fixture
def case(tmp_path) -> Case:
    """A workspace whose submodule `lib` has settings of its own and uncommitted work, and a source that moved on."""
    source = make_repo(tmp_path / "source")
    ws = tmp_path / "ws"
    sh(tmp_path, "clone", "-q", str(source), str(ws))
    case = Case(tmp_path, source, ws, tmp_path / "marker")
    make_repo(case.lib)
    (ws / ".gitmodules").write_text('[submodule "lib"]\n\tpath = lib\n\turl = ./x\n\tfetchRecurseSubmodules = true\n'
                                    "\tignore = none\n", encoding="utf-8")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "a submodule")
    (source / "f").write_text("2\n", encoding="utf-8")
    sh(source, "commit", "-q", "-am", "two")
    use_own_settings(case, case.lib)
    edit(case.lib)
    return case


@needs_host_git
def test_the_fixture_settings_are_used_by_plain_git(case):
    sh(case.ws, "status", "--porcelain")
    assert case.marker.exists()
    case.marker.unlink()
    sh(case.ws, "fetch", "-q", str(case.source), "main", check=False)
    assert case.marker.exists()


@needs_host_git
def test_refresh_origin_leaves_a_submodule_alone(case):
    error = projects.refresh_origin(case.project, case.ws, "main")
    assert not case.marker.exists()
    assert error == ""
    assert sh(case.ws, "rev-parse", "origin/main") == sh(case.source, "rev-parse", "main")


@needs_host_git
def test_the_member_refresh_leaves_a_submodule_alone(case):
    error = clone.isolated_refresh_origin(case.ws, case.source, case.root)
    assert not case.marker.exists()
    assert error == ""
    assert sh(case.ws, "rev-parse", "origin/main") == sh(case.source, "rev-parse", "main")


@needs_host_git
def test_snapshot_leaves_a_submodule_alone(case):
    (case.ws / "new").write_text("1\n", encoding="utf-8")
    saved = projects.snapshot(case.ws, "work")
    assert not case.marker.exists()
    assert saved is True
    assert sh(case.ws, "show", "--format=", "--name-only", "HEAD") == "new"
