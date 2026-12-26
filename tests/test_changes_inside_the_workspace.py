"""The Changes view, the secret scan and the gate of a merge list the repositories inside the workspace: its root, or
those in its folders."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from host_git import needs_host_git
from test_api import make_client, wait_for
from test_phase4 import executor

from harness import changes
from harness.config import Project
from harness.llm import Completion

pytestmark = needs_host_git
ELSEWHERE = "text of a repository elsewhere"
SUBJECT = "a commit elsewhere"
CALLS = {
    "view": changes.workspace_changes,
    "scan": lambda ws, base: changes.repo_diffs(ws, base, strict=True),
    "merge": lambda ws, base: changes.repo_diffs(ws, base, strict=True, net=True),
}
ROOTS = ["a repository", "no longer one", "never one"]
TARGETS = ["repository", "folder above it"]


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


@pytest.fixture
def elsewhere(tmp_path) -> Path:
    """A repository outside of the workspace: with a commit that isn't pushed, a changed file and a new one."""
    path = repository(tmp_path / "elsewhere" / "repo")
    sh(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    sh(path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    (path / "g").write_text(f"{ELSEWHERE}\n", encoding="utf-8")
    sh(path, "add", "g")
    sh(path, "commit", "-q", "-m", SUBJECT)
    return changed(path, ELSEWHERE)


def link_to(elsewhere: Path, link: Path, target: str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(elsewhere if target == "repository" else elsewhere.parent)


def only_inside(said: str) -> bool:
    return ELSEWHERE not in said and SUBJECT not in said


# ---------------------------------------------------------------- links in the workspace

@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("place", ["link", "folder/link"])
def test_the_repositories_in_the_folders_of_a_workspace_are_listed(tmp_path, elsewhere, call, target, place):
    ws = tmp_path / "ws"
    changed(repository(ws / "mine"), "mine")
    link_to(elsewhere, ws / place, target)
    said = json.dumps(CALLS[call](ws, None), default=str)
    assert only_inside(said) and "+mine" in said
    assert changes.find_repos(ws) == [ws / "mine"]


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("root", ROOTS)
def test_the_server_lists_the_repositories_of_a_session(tmp_path, elsewhere, root, target):
    """In the view with its scan, and in a merge."""
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    source = repository(tmp_path / "source")
    m.cfg.projects["proj"] = Project(name="proj", repo=str(source))
    with client:
        sid = client.post("/sessions", json={"prompt": "hi", "project": "scratch" if root == "never one" else "proj"}
                          ).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        ws = Path(m.db.sessions.get_session(sid)["workspace"])
        link_to(elsewhere, ws / "link", target)
        if root == "no longer one":
            (ws / ".git").rename(ws / "moved")
        assert (ws / ".git").exists() is (root == "a repository")
        view = client.get(f"/sessions/{sid}/changes")
        merge = client.post(f"/sessions/{sid}/review/merge")
        assert view.status_code == 200 and only_inside(view.text) and only_inside(merge.text)
        assert [repo["path"] for repo in view.json()["repos"]] == (["."] if root == "a repository" else [])
        assert (merge.status_code == 200) is (root == "a repository")
        assert only_inside(sh(source, "log", "-p", "--all"))


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("root", ROOTS)
def test_a_runner_lists_the_repositories_of_a_session(tmp_path, elsewhere, root, target):
    """In its answer to `changes`, and in the input of the scan for the view and for a merge."""
    runner, sid = executor(tmp_path, []), "0123456789"
    ws = runner.workspace(sid)
    ws.mkdir(parents=True)
    base = None if root == "never one" else sh(repository(ws), "rev-parse", "HEAD")
    if root == "no longer one":
        (ws / ".git").rename(ws / "moved")
    link_to(elsewhere, ws / "link", target)
    given = {"session": sid, "repo": "", "base_commit": base}
    view = runner.handle("r", "changes", given)
    assert only_inside(json.dumps(view)) and [repo["path"] for repo in view["repos"]] == (
        ["."] if root == "a repository" else [])
    for asked in ({**given, "snapshot": False}, {**given, "net": True}):
        if root == "a repository":
            assert only_inside(json.dumps(runner.handle("r", "scan_input", asked), default=str))
            continue
        with pytest.raises(Exception, match="not a git repository") as refused:
            runner.handle("r", "scan_input", asked)
        assert only_inside(str(refused.value))


# ---------------------------------------------------------------- what a `.git` leads to

@pytest.mark.parametrize("call", ["view", "scan"])
@pytest.mark.parametrize("where", ["the root", "a folder"])
@pytest.mark.parametrize("kind", ["a link", "a link to a file", "a file", "a file with a relative path", "a commondir"])
def test_a_git_folder_is_inside_the_repository(tmp_path, elsewhere, call, where, kind):
    ws = tmp_path / "ws"
    repo = ws if where == "the root" else ws / "folder"
    repo.mkdir(parents=True)
    git = repo / ".git"
    if kind == "a link":
        git.symlink_to(elsewhere / ".git")
    elif kind == "a link to a file":
        (tmp_path / "pointer").write_text(f"gitdir: {elsewhere}/.git\n", encoding="utf-8")
        git.symlink_to(tmp_path / "pointer")
    elif kind == "a commondir":
        repository(repo)
        (git / "commondir").write_text(f"{elsewhere}/.git\n", encoding="utf-8")
    else:
        path = elsewhere / ".git" if kind == "a file" else Path(os.path.relpath(elsewhere / ".git", repo))
        git.write_text(f"gitdir: {path}\n", encoding="utf-8")
    try:
        said = json.dumps(CALLS[call](ws, None), default=str)
    except changes.GitError as e:
        said = str(e)
    assert only_inside(said)


# ---------------------------------------------------------------- ordinary workspaces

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
