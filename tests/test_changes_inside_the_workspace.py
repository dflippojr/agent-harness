"""The Changes view lists the repositories inside the workspace: its root, or those in its folders."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from host_git import needs_host_git

from harness import changes

pytestmark = needs_host_git


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "a")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "a@example.com")


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


def repository(path: Path, text: str = "1\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    sh(path, "init", "-q", "-b", "main")
    (path / "f").write_text(text, encoding="utf-8")
    sh(path, "add", "f")
    sh(path, "commit", "-q", "-m", "one")
    return path


def changed(path: Path, text: str) -> Path:
    (path / "f").write_text(f"{text}\n", encoding="utf-8")
    (path / "new").write_text(f"{text}\n", encoding="utf-8")
    return path


def paths_and_diffs(ws: Path) -> dict[str, str]:
    return {repo["path"]: repo["diff"] for repo in changes.workspace_changes(ws)["repos"]}


def test_nested_repositories_are_listed(tmp_path):
    ws = tmp_path / "ws"
    for name in ("one", "folder/two", "folder/deep/three"):
        changed(repository(ws / name), name)
    said = paths_and_diffs(ws)
    assert list(said) == ["folder/two", "one"]      # two levels
    assert all(f"+{name}" in diff and "new file mode" in diff for name, diff in said.items())


def test_a_submodule_is_shown_in_its_repository(tmp_path):
    ws = tmp_path / "ws"
    outer = repository(ws / "outer")
    sh(outer, "submodule", "--quiet", "add", str(repository(tmp_path / "library")), "sub")
    sh(outer, "commit", "-q", "-m", "sub")
    changed(outer / "sub", "mine")
    [(path, diff)] = paths_and_diffs(ws).items()
    assert path == "outer" and "b/sub/f" in diff and "b/sub/new" in diff and "+mine" in diff


def test_a_worktree_is_listed_beside_its_repository(tmp_path):
    ws = tmp_path / "ws"
    main = repository(ws / "main")
    sh(main, "worktree", "add", "-q", str(ws / "tree"))
    changed(main, "mine")
    said = paths_and_diffs(ws)
    assert list(said) == ["main", "tree"] and "+mine" in said["main"]


@pytest.mark.parametrize("root", ["a repository", "never one"])
def test_a_workspace_below_a_link_is_listed(tmp_path, root):
    """As when the owner keeps the folder with the workspaces on another disk."""
    ws = tmp_path / "disk" / "ws"
    changed(repository(ws if root == "a repository" else ws / "mine"), "mine")
    (tmp_path / "data").symlink_to(tmp_path / "disk")
    [(path, diff)] = paths_and_diffs(tmp_path / "data" / "ws").items()
    assert path == ("." if root == "a repository" else "mine") and "+mine" in diff
