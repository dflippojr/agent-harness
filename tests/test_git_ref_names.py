"""Host git calls in a workspace write and read its refs inside it: a ref name that isn't one, a symbolic ref that
leads to one, and a link in the git folder are refused, before git runs."""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest
from host_git import needs_host_git

from harness import changes, checkpoints, projects
from harness.checkpointer import Checkpointer
from harness.config import Project

pytestmark = needs_host_git
IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):   # the same commit ids in every run, but for a date given
        monkeypatch.setenv(key, os.environ.get(key, "@1700000000 +0000"))


def sh(cwd: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


@dataclass
class Case:
    root: Path
    project: Project
    ws: Path
    commit: str
    outside: Path

    def named(self, name: str) -> str:
        """`refs/heads/...` for a file outside, from any git folder: up to the root and down again."""
        return "refs/heads/" + "../" * 40 + (self.outside / name).relative_to("/").as_posix()

    def git(self, name: str) -> Path:
        return self.ws / ".git" / name


@pytest.fixture
def case(tmp_path, monkeypatch) -> Case:
    source, ws, outside = tmp_path / "source", tmp_path / "ws", tmp_path / "outside"
    source.mkdir()
    sh(source, "init", "-q", "-b", "main")
    (source / "f").write_text("1\n", encoding="utf-8")
    sh(source, "add", "-A")
    sh(source, "commit", "-q", "-m", "one")
    project = Project(name="p", repo=str(source))
    projects.prepare(project, ws, "s1")
    commit = sh(ws, "rev-parse", "HEAD")
    outside.mkdir()
    (outside / "there").write_text(commit + "\n", encoding="utf-8")     # a commit id, as a ref would hold it
    (outside / "text").write_text("not a ref\n", encoding="utf-8")
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    (ws / "new").write_text("mine\n", encoding="utf-8")
    return Case(tmp_path, project, ws, commit, outside)


def fork(case: Case) -> None:
    Checkpointer._fork_clone({"workspace": str(case.ws), "branch": "agent/s1", "base_branch": "main"},
                             {"head": case.commit}, "s2", case.root / "fork")


def rewind(case: Case) -> None:
    head, branch = checkpoints.head_and_branch(case.ws)
    state = checkpoints.git_state(case.ws, branch)
    checkpoints.reset_branch(case.ws, head or case.commit, branch or "agent/s1")
    checkpoints.put_git_state(case.ws, state)


CALLS = {
    "snapshot": lambda c: projects.snapshot(c.ws, "work"),
    "checkpoint": lambda c: checkpoints.Store(c.root / "store").snapshot(
        c.ws, "s1", 1, *checkpoints.head_and_branch(c.ws)),
    "rewind": rewind,
    "reset": lambda c: projects.git(c.ws, "reset", "-q", c.commit),
    "publish": lambda c: projects.publish_local(c.project, c.ws, "agent/s1"),
    "refresh": lambda c: projects.refresh_origin(c.project, c.ws),
    "fork": fork,
    "changes": lambda c: changes.workspace_changes(c.ws, c.commit),
    "head": lambda c: projects.head(c.ws),
}


def outside_now(case: Case) -> dict[str, bytes | None]:
    return {path.relative_to(case.root).as_posix(): path.read_bytes() if path.is_file() else None
            for folder in ("outside", "temp") for path in (case.root / folder).rglob("*")}


def run(case: Case, call: str) -> str:
    """The error of `call`, or "". Nothing outside the workspace may have changed."""
    before, error = outside_now(case), ""
    try:
        result = CALLS[call](case)
        error = result if isinstance(result, str) and call == "refresh" else ""     # it returns its error
    except projects.GitError as e:
        error = str(e)
    assert outside_now(case) == before
    return error


def head_names(case: Case, name: str) -> None:
    case.git("HEAD").write_text(f"ref: {case.named(name)}\n", encoding="utf-8")


def branch_leads_there(case: Case, name: str) -> None:
    case.git("refs/heads/agent/s1").write_text(f"ref: {case.named(name)}\n", encoding="utf-8")


def branch_leads_there_in_steps(case: Case, name: str) -> None:
    case.git("refs/heads/agent/s1").write_text("ref: refs/heads/two\n", encoding="utf-8")
    case.git("refs/heads/two").write_text("ref:   refs/tags/three\n", encoding="utf-8")
    case.git("refs/tags/three").write_text(f"ref: {case.named(name)}\n", encoding="utf-8")


def old_head_leads_there(case: Case, name: str) -> None:
    case.git("ORIG_HEAD").write_text(f"ref: {case.named(name)}\n", encoding="utf-8")


def packed_name(case: Case, name: str) -> None:
    sh(case.ws, "pack-refs", "--all")
    with case.git("packed-refs").open("a", encoding="utf-8") as packed:
        packed.write(f"{case.commit} {case.named(name)}\n")


SHAPES = [head_names, branch_leads_there, branch_leads_there_in_steps, old_head_leads_there, packed_name]


@pytest.mark.parametrize("name", ["new", "folder/new", "there", "text"])
@pytest.mark.parametrize("shape", SHAPES, ids=lambda shape: shape.__name__)
@pytest.mark.parametrize("call", CALLS)
def test_a_ref_that_leads_out_of_the_workspace_changes_nothing_there(case, call, shape, name):
    shape(case, name)
    error = run(case, call)
    if call in ("snapshot", "reset", "publish", "refresh", "fork", "head"):
        assert "refusing" in error


@pytest.mark.parametrize("shape", [head_names, branch_leads_there, branch_leads_there_in_steps],
                         ids=lambda shape: shape.__name__)
def test_no_checkpoint_takes_its_commit_from_outside(case, shape):
    shape(case, "there")
    assert checkpoints.head_and_branch(case.ws) == ("", "")


def test_a_loop_of_symbolic_refs_ends_in_an_error(case):
    case.git("refs/heads/agent/s1").write_text("ref: refs/heads/two\n", encoding="utf-8")
    case.git("refs/heads/two").write_text("ref: refs/heads/agent/s1\n", encoding="utf-8")
    before = {name: case.git(f"refs/heads/{name}").read_bytes() for name in ("agent/s1", "two")}
    assert run(case, "snapshot")
    assert {name: case.git(f"refs/heads/{name}").read_bytes() for name in ("agent/s1", "two")} == before


def test_a_branch_that_names_another_one_still_works(case):
    sh(case.ws, "branch", "two")
    case.git("refs/heads/agent/s1").write_text("ref: refs/heads/two\n", encoding="utf-8")
    assert run(case, "snapshot") == ""
    assert sh(case.ws, "log", "-1", "--format=%s %P", "refs/heads/two") == f"work {case.commit}"
    assert case.git("refs/heads/agent/s1").read_text(encoding="utf-8") == "ref: refs/heads/two\n"


# ---------------------------------------------------------------- links in the git folder

def link(name: str, target: str):
    def shape(case: Case) -> None:
        path = case.git(name)
        if path.is_dir():
            path.rename(case.root / "held")
        elif path.exists():
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(case.outside / target)
    shape.__name__ = f"{name} to {target}"
    return shape


def git_file(case: Case) -> None:
    case.git("").rename(case.outside / "git")
    (case.ws / ".git").write_text(f"gitdir: {case.outside / 'git'}\n", encoding="utf-8")


def common_dir(case: Case) -> None:
    case.git("commondir").write_text("../../outside\n", encoding="utf-8")


LINKS = [link("refs", "."), link("refs/heads", "."), link("refs/heads/agent/s1", "there"), link("logs", "."),
         link("HEAD", "there"), link("packed-refs", "text"), link("index", "new"), link("index", "text"),
         link("objects", "."), link("objects/pack", "."), link("objects/info", "."), git_file, common_dir,
         link("objects/*", ".")]


@pytest.mark.parametrize("shape", LINKS, ids=lambda shape: shape.__name__)
@pytest.mark.parametrize("call", [call for call in CALLS if call != "fork"])
def test_a_link_in_the_git_folder_changes_nothing_outside(case, call, shape):
    if shape is LINKS[-1]:
        for number in range(256):   # wherever the next object goes
            path = case.git(f"objects/{number:02x}")
            if not path.exists():
                path.symlink_to(case.outside)
    else:
        shape(case)
    run(case, call)


@pytest.mark.parametrize("shape", [link("HEAD", "there"), link("HEAD", "text"), link("index", "text")],
                         ids=lambda shape: shape.__name__)
def test_a_rewind_keeps_no_copy_of_an_outside_file(case, shape):
    shape(case)
    with pytest.raises(projects.GitError):
        checkpoints.git_state(case.ws, "agent/s1")


# ---------------------------------------------------------------- the rule for names

NAMES = ["refs/heads/a", "refs/heads/a/b", "refs/heads/a-b.c", "refs/heads/é", "refs/heads/@", "refs/heads/-a",
         "refs/heads/a@b", "refs/heads/a{b", "refs/heads/%2e", "refs/remotes/origin/HEAD", "refs/heads/a.lock.b",
         "refs/heads/..", "refs/heads/a..b", "refs/heads/../a", "refs/heads/a/../b", "refs/heads/.a", "refs/heads/a/.b",
         "refs/heads/a.", "refs/heads/a.lock", "refs/heads/a.lock/b", "refs/heads//a", "refs/heads/a/", "refs/heads/",
         "refs/heads/a b", "refs/heads/a~b", "refs/heads/a^b", "refs/heads/a:b", "refs/heads/a?b", "refs/heads/a*b",
         "refs/heads/a[b", "refs/heads/a\\b", "refs/heads/a@{b", "refs/heads/a\tb", "refs/heads/a\x7fb", "refs/heads/a\nb",
         "/refs/heads/a", "refs", "refs/", "heads", "HEAD", "@", "", "a/b", "../a/b"]


@pytest.mark.parametrize("name", NAMES)
def test_a_ref_name_is_one_that_git_takes(name):
    git_takes = subprocess.run(["git", "check-ref-format", name], capture_output=True).returncode == 0
    assert projects._under_refs(name) is (git_takes and name.startswith("refs/"))
