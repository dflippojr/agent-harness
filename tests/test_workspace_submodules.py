"""Git calls in a workspace leave submodules alone: none of them starts git inside a checked-out submodule or uses the
submodule's own settings, and a changed submodule pointer still shows and is still committed."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import pytest
from host_git import needs_host_git

from harness import changes, checkpoints, clone, projects, repomap, state
from harness.checkpointer import Checkpointer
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


# ---------------------------------------------------------------- what a person sees stays as it was

@needs_host_git
def test_a_moved_pointer_shows_and_is_committed(case):
    sh(case.lib, "-c", "core.hooksPath=", "-c", "core.fsmonitor=", "-c", "filter.z.clean=",
       "commit", "-q", "-am", "two")
    case.marker.unlink(missing_ok=True)
    moved_to = sh(case.lib, "rev-parse", "HEAD")
    assert state.git_porcelain(case.ws) == [" M lib"]
    assert "Subproject commit " + moved_to in changes.workspace_changes(case.ws)["repos"][0]["diff"]
    assert projects.snapshot(case.ws, "work") is True
    assert sh(case.ws, "rev-parse", "HEAD:lib") == moved_to
    assert not case.marker.exists()


@needs_host_git
@pytest.mark.parametrize("ignore", ["none", "untracked", "dirty", "all"])
def test_uncommitted_work_inside_a_submodule_is_no_change_to_save(case, ignore):
    sh(case.ws, "config", "-f", ".gitmodules", "submodule.lib.ignore", ignore)
    sh(case.ws, "commit", "-q", "-m", "ignore", ".gitmodules", check=False)
    case.marker.unlink(missing_ok=True)
    before = sh(case.ws, "rev-parse", "HEAD")
    (case.lib / "new").write_text("1\n", encoding="utf-8")
    assert projects.snapshot(case.ws, "work") is False
    assert sh(case.ws, "rev-parse", "HEAD") == before
    assert (case.lib / "f").read_text(encoding="utf-8") == "2\n"
    assert not case.marker.exists()


@needs_host_git
def test_ignore_all_still_hides_a_moved_pointer_from_the_snapshot(tmp_path):
    ws = make_repo(tmp_path / "ws")
    lib = make_repo(ws / "lib")
    (ws / ".gitmodules").write_text('[submodule "a.b"]\n\tpath = lib\n\turl = ./x\n\tignore = all\n', encoding="utf-8")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "a submodule")
    edit(lib)
    sh(lib, "commit", "-q", "-am", "two")
    assert projects.snapshot(ws, "work") is False
    (ws / "own").write_text("1\n", encoding="utf-8")   # with another change the pointer goes along, as `add -A` does it
    assert projects.snapshot(ws, "work") is True
    assert sh(ws, "rev-parse", "HEAD:lib") == sh(lib, "rev-parse", "HEAD")


def index_of(ws: Path) -> list[str]:
    return sh(ws, "-c", "core.fsmonitor=", "ls-files", "--stage").splitlines()


@needs_host_git
def test_a_change_that_staging_undoes_leaves_nothing_to_commit(case):
    """The workspace has a change until everything is staged; then there is none."""
    (case.ws / "f").write_text("staged\n", encoding="utf-8")
    sh(case.ws, "add", "f")
    (case.ws / "f").write_text("1\n", encoding="utf-8")
    case.marker.unlink(missing_ok=True)
    before = sh(case.ws, "rev-parse", "HEAD")
    try:
        saved = projects.snapshot(case.ws, "work")
    finally:
        assert not case.marker.exists()
    assert saved is False and sh(case.ws, "rev-parse", "HEAD") == before


@needs_host_git
@pytest.mark.parametrize("name", ["git~1", "folder/GIT~1", ".gitmodules"])
def test_a_name_git_refuses_is_named_and_the_rest_is_committed(case, name):
    if name == ".gitmodules":       # refused as a link
        (case.ws / name).unlink()
        (case.ws / name).symlink_to("f")
    else:
        (case.ws / name).parent.mkdir(exist_ok=True)
        (case.ws / name).write_text("1\n", encoding="utf-8")
    case.marker.unlink(missing_ok=True)
    before = sh(case.ws, "rev-parse", "HEAD")
    with pytest.raises(projects.GitError, match=re.escape(name)):    # nothing else to commit
        projects.snapshot(case.ws, "work")
    assert not case.marker.exists()
    assert sh(case.ws, "rev-parse", "HEAD") == before
    (case.ws / "new").write_text("1\n", encoding="utf-8")
    with pytest.raises(projects.GitError, match=re.escape(name)):
        projects.snapshot(case.ws, "work")
    assert not case.marker.exists()
    assert sh(case.ws, "show", "--format=%P", "--name-only", "HEAD").split() == [before, "new"]


@needs_host_git
def test_gitmodules_hides_no_ordinary_file(tmp_path):
    ws = make_repo(tmp_path / "ws")
    (ws / ".gitmodules").write_text('[submodule "a"]\n\tpath = f\n\tignore = all\n', encoding="utf-8")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "a list")
    (ws / "f").write_text("mine\n", encoding="utf-8")
    assert projects.snapshot(ws, "work") is True
    assert sh(ws, "show", "HEAD:f") == "mine"


@needs_host_git
@pytest.mark.parametrize("key", ["partialclonefilter", "promisor"])
def test_a_missing_object_is_fetched_from_nowhere(tmp_path, monkeypatch, key):
    """Neither from an address in the workspace's config nor from anywhere else."""
    ws = make_repo(tmp_path / "ws")
    blob = sh(ws, "rev-parse", "HEAD:f")
    (ws / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    (ws / "f").write_text("mine\n", encoding="utf-8")
    sh(ws, "config", f"remote.ssh://nowhere.invalid/x.{key}", "true")
    sh(ws, "config", "extensions.partialClone", "ssh://nowhere.invalid/x")
    asked, trace = tmp_path / "asked", tmp_path / "trace"
    trace.mkdir()
    monkeypatch.setenv("GIT_SSH_COMMAND", f'echo >> "{asked}"; false')
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    projects.git(ws, "diff", check=False, read_only=True)
    projects.git(ws, "log", "-p", check=False)
    with suppress(projects.GitError):
        changes.workspace_changes(ws)
    started = [json.loads(line) for file in trace.iterdir() for line in file.read_text(encoding="utf-8").splitlines()]
    assert not asked.exists()
    assert not [e for e in started if e["event"] == "start" and "fetch" in e["argv"]]


@needs_host_git
def test_a_repository_in_the_place_of_a_file_is_staged_at_once(tmp_path):
    ws = make_repo(tmp_path / "ws")
    (ws / "f").unlink()
    inner = make_repo(ws / "f")
    assert projects.git(ws, "add", "-A").code == 0
    assert index_of(ws) == [f"160000 {sh(inner, 'rev-parse', 'HEAD')} 0\tf"]


@needs_host_git
@pytest.mark.parametrize("repository", [False, True])
def test_a_folder_in_the_place_of_an_unmerged_file_is_staged(tmp_path, repository):
    ws = make_repo(tmp_path / "ws")
    sh(ws, "checkout", "-q", "-b", "side")
    (ws / "f").write_text("side\n", encoding="utf-8")
    sh(ws, "commit", "-q", "-am", "side")
    sh(ws, "checkout", "-q", "main")
    (ws / "f").write_text("main\n", encoding="utf-8")
    sh(ws, "commit", "-q", "-am", "main")
    sh(ws, "merge", "-q", "side", check=False)
    assert len(index_of(ws)) == 3
    (ws / "f").unlink()
    if repository:
        make_repo(ws / "f")
    else:
        (ws / "f").mkdir()
        (ws / "f" / "new").write_text("1\n", encoding="utf-8")
    plain = tmp_path / "plain"
    shutil.copytree(ws, plain, symlinks=True)
    sh(plain, "add", "-A")
    assert projects.git(ws, "add", "-A").code == 0
    assert index_of(ws) == index_of(plain) != []


def _many_changes(ws: Path) -> None:
    """A repository with each kind of change `git add -A` stages."""
    make_repo(ws)
    names = ["modified", "deleted", "renamed", "staged-gone", "to-folder", "folder/a", "folder/b", "linked/a", "mode",
             "both", "ours-gone", "repo/x", "sp ace", 'quo"te', "new\nline"]
    for name in names:
        (ws / name).parent.mkdir(exist_ok=True)
        (ws / name).write_text(f"{name}\n", encoding="utf-8")
    (ws / ".gitignore").write_text("ignored\n", encoding="utf-8")
    for name in ("moved", "still", "removed"):
        make_repo(ws / name)
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "base")
    sh(ws, "checkout", "-q", "-b", "side")
    (ws / "both").write_text("side\n", encoding="utf-8")
    (ws / "ours-gone").write_text("side\n", encoding="utf-8")
    sh(ws, "commit", "-q", "-am", "side")
    sh(ws, "checkout", "-q", "main")
    (ws / "both").write_text("main\n", encoding="utf-8")
    (ws / "ours-gone").unlink()
    sh(ws, "commit", "-q", "-am", "main")
    sh(ws, "merge", "-q", "side", check=False)      # leaves `both` and `ours-gone` unmerged

    for name in ("modified", "sp ace", 'quo"te', "new\nline"):
        (ws / name).write_text("changed\n", encoding="utf-8")
    (ws / "deleted").unlink()
    (ws / "renamed").rename(ws / "renamed-to")
    (ws / "staged-new").write_text("1\n", encoding="utf-8")
    sh(ws, "add", "staged-new")
    (ws / "staged-new").write_text("2\n", encoding="utf-8")
    (ws / "staged-then-gone").write_text("1\n", encoding="utf-8")
    sh(ws, "add", "staged-then-gone")
    (ws / "staged-then-gone").unlink()
    sh(ws, "rm", "-q", "--cached", "staged-gone")
    (ws / "intended").write_text("1\n", encoding="utf-8")
    sh(ws, "add", "-N", "intended")
    (ws / "to-folder").unlink()
    (ws / "to-folder").mkdir()
    (ws / "to-folder" / "a").write_text("1\n", encoding="utf-8")
    shutil.rmtree(ws / "folder")
    (ws / "folder").write_text("now a file\n", encoding="utf-8")
    shutil.rmtree(ws / "linked")
    (ws / "linked").symlink_to("new-folder")
    (ws / "new-folder").mkdir()
    (ws / "new-folder" / "a").write_text("1\n", encoding="utf-8")
    (ws / "mode").chmod(0o755)
    (ws / "ignored").write_text("1\n", encoding="utf-8")
    with open(os.fsencode(ws) + b"/latin-\xe9", "wb") as handle:
        handle.write(b"1\n")
    shutil.rmtree(ws / "repo")
    make_repo(ws / "repo")       # a repository where a tracked folder was
    make_repo(ws / "new-repo")
    edit(ws / "moved")
    sh(ws / "moved", "commit", "-q", "-am", "two")
    edit(ws / "still")
    shutil.rmtree(ws / "removed")


@needs_host_git
def test_everything_is_staged_as_git_add_does(tmp_path):
    ws, plain = tmp_path / "ws", tmp_path / "plain"
    _many_changes(ws)
    shutil.copytree(ws, plain, symlinks=True)
    sh(plain, "add", "-A")
    assert projects.git(ws, "add", "-A").code == 0
    staged = sh(ws, "ls-files", "--stage")
    assert staged == sh(plain, "ls-files", "--stage")
    listed = {line.split("\t", 1)[1]: line.split()[0] for line in staged.splitlines()}
    assert {name for name, mode in listed.items() if mode == "160000"} == {"moved", "still", "new-repo"}
    assert listed["linked"] == "120000" and "to-folder/a" in listed and "ignored" not in listed
    assert not {"deleted", "renamed", "folder/a", "repo/x", "staged-then-gone", "removed"} & set(listed)


@needs_host_git
def test_a_repository_without_a_commit_is_refused_as_git_add_refuses_it(tmp_path):
    ws = make_repo(tmp_path / "ws")
    (ws / "empty").mkdir()
    sh(ws / "empty", "init", "-q")
    assert projects.git(ws, "add", "-A", check=False).code != 0
    with pytest.raises(subprocess.CalledProcessError):
        sh(ws, "add", "-A")


# ---------------------------------------------------------------- each host call, for each layout

RECURSE = """[submodule]
    recurse = true
[fetch]
    recurseSubmodules = true
[push]
    recurseSubmodules = on-demand
[status]
    submoduleSummary = true
[diff]
    submodule = log
    ignoreSubmodules = none
"""


def registered(case: Case) -> None:
    pass


def nested(case: Case) -> None:
    """A submodule in the submodule, both with settings and uncommitted work."""
    deep = make_repo(case.lib / "deep")
    (case.lib / ".gitmodules").write_text('[submodule "deep"]\n\tpath = deep\n\turl = ./x\n'
                                          "\tfetchRecurseSubmodules = true\n", encoding="utf-8")
    plain = ("-c", "core.hooksPath=", "-c", "core.fsmonitor=", "-c", "filter.z.clean=")
    sh(case.lib, *plain, "add", ".gitmodules", "deep")
    sh(case.lib, *plain, "commit", "-q", "-m", "a submodule")
    sh(case.ws, *plain, "commit", "-q", "-m", "moved", "lib")
    use_own_settings(case, deep)
    edit(deep)


def unregistered(case: Case) -> None:
    """In the index, but in no `.gitmodules`."""
    sh(case.ws, "rm", "-q", "-f", ".gitmodules")
    sh(case.ws, "commit", "-q", "-m", "no .gitmodules")


def untracked(case: Case) -> None:
    """A `.git` folder in a place git doesn't track at all."""
    sh(case.ws, "rm", "-q", "--cached", "lib", ".gitmodules")
    sh(case.ws, "commit", "-q", "-m", "no submodule")


def pointer_file(case: Case) -> None:
    """`.git` is a file, as `git submodule add` makes it."""
    target = case.ws / ".git" / "modules" / "lib"
    target.parent.mkdir()
    shutil.move(str(case.lib / ".git"), str(target))
    (case.lib / ".git").write_text("gitdir: ../.git/modules/lib\n", encoding="utf-8")


def pointer_elsewhere(case: Case) -> None:
    """`.git` is a file that names a folder outside the workspace."""
    shutil.move(str(case.lib / ".git"), str(case.root / "elsewhere"))
    (case.lib / ".git").write_text(f"gitdir: {case.root / 'elsewhere'}\n", encoding="utf-8")


def _publish(case: Case) -> None:
    projects.publish_local(case.project, case.ws, "work", "HEAD")
    assert sh(case.source, "rev-parse", "work") == sh(case.ws, "rev-parse", "HEAD")


def _push(case: Case) -> None:
    projects.push(Project(name="p", repo=case.source.as_uri()), case.ws, "work", "HEAD")
    assert sh(case.source, "rev-parse", "work") == sh(case.ws, "rev-parse", "HEAD")


def _refresh(case: Case) -> None:
    assert projects.refresh_origin(case.project, case.ws) == ""


def _member_refresh(case: Case) -> None:
    assert clone.isolated_refresh_origin(case.ws, case.source, case.root) == ""


def _member_prepare(case: Case) -> None:
    assert clone.isolated_prepare(case.root / "copy", case.ws, "s1", case.root)["branch"] == "agent/s1"


def _prepare(case: Case) -> None:
    assert projects.prepare(Project(name="p", repo=str(case.ws)), case.root / "copy", "s1")["branch"] == "agent/s1"


def _merge(case: Case) -> None:
    sh(case.source, "reset", "-q", "--hard", "HEAD~1")   # the workspace changes the same file
    projects.merge(case.project, case.ws, "s1", "work", "main", "title")


def _checkpoint(case: Case) -> None:
    store = checkpoints.Store(case.root / "store")
    for turn in (1, 2):
        sha = store.snapshot(case.ws, "s1", turn, "", "")
    (case.ws / "f").write_text("later\n", encoding="utf-8")
    store.restore(case.ws, sha)     # what it restores is tests/test_checkpoints.py's subject
    assert (case.ws / "f").read_text(encoding="utf-8") == "mine\n"
    store.reclaim()


def _rewind_branch(case: Case) -> None:
    before = checkpoints.git_state(case.ws, "work")
    checkpoints.reset_branch(case.ws, sh(case.ws, "rev-parse", "HEAD~1"), "work")
    checkpoints.put_git_state(case.ws, before)
    assert checkpoints.head_and_branch(case.ws)[1] == "work"


def _fork(case: Case) -> None:
    head = sh(case.ws, "rev-parse", "HEAD")
    Checkpointer._fork_clone({"workspace": str(case.ws)}, {"head": head}, "s2", case.root / "fork")
    assert sh(case.root / "fork", "rev-parse", "HEAD") == head


def _run_state(case: Case) -> None:
    baseline = state.snapshot_git_baseline(case.ws)
    assert baseline is not None
    (case.ws / "f").write_text("later\n", encoding="utf-8")
    assert state.files_modified_since(case.ws, baseline) == ["f"]


CALLS = {
    "refresh": _refresh, "member refresh": _member_refresh, "publish": _publish, "push": _push, "merge": _merge,
    "prepare": _prepare, "member prepare": _member_prepare, "checkpoint": _checkpoint, "fork": _fork,
    "rewind the branch": _rewind_branch, "run state": _run_state,
    "snapshot": lambda case: projects.snapshot(case.ws, "work"),
    "stage": lambda case: projects.git(case.ws, "add", "-A"),
    "head": lambda case: projects.head(case.ws),
    "commits ahead": lambda case: projects.commits_ahead(case.ws, "HEAD~1"),
    "changes": lambda case: changes.workspace_changes(case.ws),
    "changes for a merge": lambda case: changes.repo_diffs(case.ws, "HEAD~1", strict=True, net=True),
    "repo map": lambda case: repomap._git_files(case.ws),
}


def started_inside(trace: Path, case: Case) -> list[str]:
    """The processes git itself started in another directory than its own, a submodule's: from git's own trace."""
    found = []
    for file in trace.iterdir():
        for line in file.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event["event"] == "child_start" and (event.get("cd") or "").startswith(("lib", str(case.lib))):
                found.append(f"{event['cd']}: {' '.join(event['argv'])}")
    return found


@needs_host_git
@pytest.mark.parametrize("layout", [registered, nested, unregistered, untracked, pointer_file, pointer_elsewhere],
                         ids=lambda layout: layout.__name__)
@pytest.mark.parametrize("call", CALLS)
def test_a_host_call_leaves_submodules_alone(case, monkeypatch, layout, call):
    sh(case.ws, "checkout", "-q", "-b", "work")
    layout(case)
    (case.ws / "f").write_text("mine\n", encoding="utf-8")
    config = case.root / "gitconfig"     # the owner's own config asks for submodules wherever it can
    config.write_text(RECURSE, encoding="utf-8")
    trace = case.root / "trace"
    trace.mkdir()
    case.marker.unlink(missing_ok=True)
    with monkeypatch.context() as during:
        during.setenv("GIT_CONFIG_GLOBAL", str(config))
        during.setenv("GIT_TRACE2_EVENT", str(trace))
        CALLS[call](case)
    assert not case.marker.exists(), case.marker.read_text(encoding="utf-8")
    assert started_inside(trace, case) == []
    if "member" not in call:             # a member's environment has no GIT_* variable of the server's
        assert any(trace.iterdir())


@needs_host_git
def test_a_kept_checkpoint_index_with_a_nested_repository_is_rebuilt(case):
    store = checkpoints.Store(case.root / "store")
    shutil.move(str(case.lib), str(case.root / "aside"))
    store.snapshot(case.ws, "s1", 1, "", "")
    shutil.move(str(case.root / "aside"), str(case.lib))
    head = sh(case.lib, "rev-parse", "HEAD")
    subprocess.run(["git", "--git-dir", str(store.repo), "update-index", "--add", "--cacheinfo", f"160000,{head},lib"],
                   check=True, env={**os.environ, "GIT_INDEX_FILE": str(store.base / "index")})
    assert projects.holds_submodule(store.base / "index")
    sha = store.snapshot(case.ws, "s1", 2, "", "")
    assert not case.marker.exists()
    assert "lib/f" in sh(store.repo, "ls-tree", "-r", "--name-only", sha).splitlines()


# ---------------------------------------------------------------- one place decides it

COMMANDS = {
    "status": (), "diff": ("HEAD",), "log": ("-p",), "show": ("HEAD",), "commit": ("-q", "-a", "-m", "x"),
    "fetch": ("-q", "SOURCE", "+refs/heads/*:refs/remotes/origin/*"), "push": ("-q", "SOURCE", "HEAD:refs/heads/x"),
    "clone": ("-q", "SOURCE", "copy"), "checkout": ("-q", "-f", "HEAD~1"), "reset": ("-q", "--hard", "HEAD~1"),
    "read-tree": ("-u", "--reset", "HEAD~1"), "add": ("-A",), "cat-file": ("-e", "HEAD:lib"),
    "checkout-index": ("-f", "-a"), "commit-tree": ("HEAD^{tree}", "-m", "x"), "config": ("--list",),
    "diff-tree": ("-r", "HEAD~1", "HEAD"), "for-each-ref": (), "gc": ("--quiet",), "hash-object": ("-w", "f"),
    "init": ("-q", "other"), "ls-files": ("--stage", "--modified", "--others"), "ls-tree": ("-r", "HEAD"),
    "merge": ("-q", "--ff-only", "HEAD"), "merge-base": ("HEAD", "HEAD~1"), "mktree": (), "pack-refs": ("--all",),
    "reflog": ("expire", "--all"), "remote": ("update",), "rev-list": ("--objects", "HEAD"), "rev-parse": ("HEAD",),
    "symbolic-ref": ("HEAD",), "update-index": ("--add", "--remove", "--", "lib", "f"),
    "update-ref": ("refs/heads/x", "HEAD"), "write-tree": (),
}


def test_every_listed_command_has_a_case():
    assert set(COMMANDS) == set(projects._WORKSPACE_COMMANDS)


@needs_host_git
@pytest.mark.parametrize("command", COMMANDS)
def test_a_listed_command_leaves_submodules_alone(case, monkeypatch, command):
    sh(case.ws, "config", "submodule.lib.active", "true")
    (case.ws / "f").write_text("mine\n", encoding="utf-8")
    config, trace, own = case.root / "gitconfig", case.root / "trace", None
    config.write_text(RECURSE, encoding="utf-8")
    trace.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_TRACE2_EVENT": str(trace)}
    if command == "add":
        own = case.root / "index"
        env["GIT_INDEX_FILE"] = str(own)
    args = [arg.replace("SOURCE", str(case.source)) for arg in COMMANDS[command]]
    result = projects._run(["-C", str(case.ws), command, *args], env=env, own_index=own, check=False)
    assert result.code == 0, result.text
    assert not case.marker.exists(), case.marker.read_text(encoding="utf-8")
    assert started_inside(trace, case) == []


@needs_host_git
def test_an_alternate_is_not_asked_for_its_refs(case):
    """Objects borrowed from another repository are used without starting git there."""
    other = make_repo(case.root / "other")
    (case.ws / ".git" / "objects" / "info" / "alternates").write_text(f"{other}/.git/objects\n", encoding="utf-8")
    trace = case.root / "trace"
    trace.mkdir()
    env = {**projects._isolate_env(), "GIT_TRACE2_EVENT": str(trace)}
    projects._run(["-C", str(case.ws), "fetch", "-q", str(case.source), "main"], env=env)
    started = [json.loads(line) for file in trace.iterdir() for line in file.read_text(encoding="utf-8").splitlines()]
    assert not [e for e in started if e["event"] == "start" and "for-each-ref" in e["argv"]]


@pytest.mark.parametrize("args", [
    (), ("-C", "x"), ("submodule", "update"), ("stash",), ("pull",), ("-c", "a.b=c", "worktree", "add", "x"),
    ("fetch", "--recurse-submodules"), ("push", "--recurse-submodules=on-demand", "x"),
    ("ls-files", "--recurse-submodules"), ("status", "--ignore-submodules=none"), ("status", "--ignore-submodules"),
    ("diff", "--submodule=log"), ("log", "--submodule"), ("add", "-A"),
])
def test_a_command_that_would_go_into_submodules_is_refused(args):
    with pytest.raises(ValueError):
        projects.workspace_args(args)


def test_the_options_stand_after_the_callers_own():
    args = projects.workspace_args(["-c", "submodule.recurse=true", "-C", "status", "--literal-pathspecs",
                                    "status", "-z"])
    at = args.index("status", args.index("--literal-pathspecs"))
    assert args[:5] == ["-c", "submodule.recurse=true", "-C", "status", "--literal-pathspecs"]
    assert args.index("submodule.recurse=false") > args.index("submodule.recurse=true")
    assert args[at:] == ["status", "--ignore-submodules=dirty", "-z"]
    # What follows `--` is a path or a pattern, never an option.
    assert projects.workspace_args(["diff", "--", "--submodule=log"])[-1] == "--submodule=log"


def test_an_index_in_an_unknown_layout_counts_as_listing_a_submodule(tmp_path):
    index = tmp_path / "index"
    assert projects.holds_submodule(index) is False
    index.write_bytes(b"DIRC" + (4).to_bytes(4, "big") + bytes(4))
    assert projects.holds_submodule(index) is True


# Functions that start git, or only name it, without `workspace_args`, each with the reason it needs none.
NOT_IN_A_WORKSPACE = {
    ("harness/canary.py", "deployed_sha"): "reads the harness's own checkout",
    ("harness_modules/memory_library/service.py", "_refresh"): "the memory library's own clone",
    ("harness_modules/memory_library/service.py", "_git"): "the memory library's own clone",
    ("macrunner/harness_runner.py", "op_git_clone"): "runs inside the session's sandbox",
    ("harness/policy.py", "_git_command"): "takes a command apart, starts nothing",
}
# The functions of `harness.projects` that work on the owner's source repository, where git runs as given.
ON_THE_SOURCE = {"_is_bare", "head", "_delete_branch", "merge", "_squash_commit", "git"}


def _callee(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _is_git(node: ast.expr) -> bool:
    """The word `git`, a variable of that name, or the path `git_executable` finds."""
    return (isinstance(node, ast.Constant) and node.value == "git") or getattr(node, "id", "") == "git" or \
        (isinstance(node, ast.Call) and _callee(node) == "git_executable")


def calls_past_the_one_place(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The functions that build a git command line without `workspace_args`, and those that pass `trusted`."""
    past, trusted = set(), set()

    def look(node: ast.AST, function: str, protected: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
            protected = any(getattr(n, "id", getattr(n, "attr", "")) in ("workspace_args", "_run_clone")
                            for n in ast.walk(node))
        if isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) > 1 and _is_git(node.elts[0]) and not protected:
            past.add(function)
        if isinstance(node, ast.Call) and _callee(node) in ("git", "_run", "head") and \
                any(k.arg == "trusted" for k in node.keywords):
            trusted.add(function)
        for child in ast.iter_child_nodes(node):
            look(child, function, protected)

    look(tree, "", False)
    return past, trusted


def test_no_host_call_goes_past_the_one_place():
    repo = Path(projects.__file__).resolve().parent.parent
    past, trusted = set(), set()
    for package in ("harness", "harness_modules", "macrunner"):
        for file in sorted((repo / package).rglob("*.py")):
            name = file.relative_to(repo).as_posix()
            in_past, in_trusted = calls_past_the_one_place(ast.parse(file.read_text(encoding="utf-8")))
            past |= {(name, function) for function in in_past}
            trusted |= {(name, function) for function in in_trusted}
    assert past == set(NOT_IN_A_WORKSPACE)
    assert trusted == {("harness/projects.py", function) for function in ON_THE_SOURCE}


def test_the_scan_finds_a_call_that_goes_past():
    source = """
def a(ws): subprocess.run(["git", "-C", ws, "status"])
def b(cfg): cmd = [ga.git_executable(cfg), "fetch"]
def c(git): return (git, "add")
def d(ws): return _run(["status"], trusted=True)
def e(ws): subprocess.run(["git", *workspace_args(["status"])])
"""
    assert calls_past_the_one_place(ast.parse(source)) == ({"a", "b", "c"}, {"d"})
