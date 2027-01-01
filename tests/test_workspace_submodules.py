"""Git calls in a workspace leave submodules alone: none of them starts git inside a checked-out submodule or uses the
submodule's own settings, and a changed submodule pointer still shows and is still committed."""

from __future__ import annotations

import ast
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git

from harness import changes, checkpoints, clone, projects, repomap, state
from harness.checkpointer import Checkpointer
from harness.config import Project
from macrunner import harness_runner

IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    """No settings of this computer's user or system: only what a test sets."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):   # the same commit ids in every run, but for a date given
        monkeypatch.setenv(key, os.environ.get(key, "@1700000000 +0000"))


def sh(repo: Path, *args: str, check: bool = True, input_: str = "") -> str:
    """Plain git, as the session's own shell runs it."""
    done = subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True,
                          input=input_, timeout=60)
    return done.stdout.strip()


def make_repo(path: Path, message: str = "one") -> Path:
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    (path / "f").write_text("1\n", encoding="utf-8")
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", message)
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
    make_repo(case.lib, "one of its own")       # never the source's commit, also when both have the same date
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
@pytest.mark.parametrize("absorbed", [False, True], ids=["own-git-dir", "in-git-modules"])
def test_taking_a_login_out_leaves_a_submodule_alone(case, absorbed):
    address = "https://alice:madeup-t0ken@example.com/o/r"
    if absorbed:
        sh(case.ws, "submodule", "absorbgitdirs", "lib")
        assert (case.lib / ".git").is_file()
        sh(case.lib, "config", "remote.origin.url", address)
    sh(case.ws, "config", "remote.origin.url", address)
    settings = sh(case.lib, "config", "--local", "--list")
    case.marker.unlink(missing_ok=True)
    projects.drop_login(case.ws, address)
    assert not case.marker.exists()
    assert sh(case.ws, "config", "remote.origin.url") == "https://example.com/o/r"
    assert sh(case.lib, "config", "--local", "--list") == settings.replace("alice:madeup-t0ken@", "")
    assert projects.refresh_origin(case.project, case.ws) == ""
    assert not case.marker.exists()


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
@pytest.mark.parametrize("key", ["partialclonefilter", "promisor"])
def test_no_setting_that_names_where_missing_objects_are_reaches_git(tmp_path, monkeypatch, key):
    """The first lock, without the second one: a git that doesn't know the variable asks nobody either."""
    ws, asked = make_repo(tmp_path / "ws"), tmp_path / "asked"
    blob = sh(ws, "rev-parse", "HEAD:f")
    (ws / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    make_repo(tmp_path / "address")
    address = f"file://{tmp_path / 'address'}"      # git takes no name that starts with `/`
    sh(ws, "config", f"remote.{address}.{key}", {"partialclonefilter": "blob:none", "promisor": "true"}[key])
    (ws / "f").write_text("2\n", encoding="utf-8")
    monkeypatch.setattr(projects, "NO_LAZY_FETCH", {})
    monkeypatch.setenv("GIT_TRACE", str(asked))
    assert projects.git(ws, "diff", check=False, read_only=True).code != 0
    assert "fetch" not in asked.read_text(encoding="utf-8")


@needs_host_git
@pytest.mark.parametrize("env", [None, projects._isolate_env, clone.isolated_clone_env])
def test_git_itself_is_told_to_fetch_no_missing_object(tmp_path, env):
    """The second lock: here git reads the repository's own config, which names a remote to ask."""
    ws = make_repo(tmp_path / "ws")
    blob = sh(ws, "rev-parse", "HEAD:f")
    (ws / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    asked = tmp_path / "asked"
    for key, value in (("remote.o.url", "ssh://nowhere.invalid/x"), ("remote.o.promisor", "true"),
                       ("core.sshCommand", f'echo >> "{asked}"; false')):
        sh(ws, "config", key, value)
    assert projects._run(["-C", str(ws), "log", "-p"], env=env and env(), check=False).code != 0
    assert not asked.exists()
    sh(ws, "log", "-p", check=False)
    assert asked.exists()       # plain git asks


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


@needs_host_git
def test_a_submodule_in_conflict_that_is_not_checked_out_is_refused_as_git_add_refuses_it(tmp_path):
    """Its pointer must not get lost: nobody has decided which one counts."""
    ws = make_repo(tmp_path / "ws")
    commits = [sh(ws, "commit-tree", "HEAD^{tree}", "-m", name) for name in ("base", "side", "main")]
    (ws / "lib").mkdir()
    for branch, commit in zip(("base", "side", "main"), commits, strict=True):
        sh(ws, "checkout", "-q", *(("-b", branch, "base") if branch == "side" else ("-B", branch)))
        sh(ws, "update-index", "--add", "--cacheinfo", f"160000,{commit},lib")
        sh(ws, "commit", "-q", "-m", branch)
        if branch == "side":
            sh(ws, "checkout", "-q", "base")
    sh(ws, "merge", "-q", "side", check=False)
    staged = index_of(ws)
    assert len(staged) == 4 and not (ws / "lib" / ".git").exists()
    with pytest.raises(subprocess.CalledProcessError):
        sh(ws, "add", "-A")
    with pytest.raises(projects.GitError, match="lib"):
        projects.snapshot(ws, "work")
    assert index_of(ws) == staged


PLACES = ["nothing", "file", "link", "empty folder", "folder", "repository"]
ENTRIES = {"-": "", "file": "100644", "link": "120000", "submodule": "160000"}


@needs_host_git
@pytest.mark.parametrize("place", PLACES)
def test_whatever_the_index_holds_and_whatever_lies_there_is_staged_as_git_add_does(tmp_path, place):
    """Every combination of the last commit's entry and the index's (or of a conflict's three sides) with what lies at
    the path now. Where `git add -A` needs a second run, one is enough here."""
    base = make_repo(tmp_path / "base")
    blob, commit = sh(base, "rev-parse", "HEAD:f"), sh(base, "rev-parse", "HEAD")
    ids = {"100644": blob, "120000": blob, "160000": commit}
    cases = [(head, (index,)) for head in ENTRIES for index in (*ENTRIES, "marked")]
    cases += [("-", sides) for sides in itertools.product(ENTRIES, repeat=3) if any(side != "-" for side in sides)]
    wrong = []
    for number, (head, index) in enumerate(cases):
        ws, plain = tmp_path / f"ws{number}", tmp_path / f"plain{number}"
        shutil.copytree(base, ws)
        path = ws / "p"
        if head != "-":
            sh(ws, "update-index", "--add", "--cacheinfo", f"{ENTRIES[head]},{ids[ENTRIES[head]]},p")
            sh(ws, "commit", "-q", "-m", "p")
            sh(ws, "rm", "-q", "--cached", "p")
        if index == ("marked",):
            path.write_text("", encoding="utf-8")
            sh(ws, "add", "-N", "p")
            path.unlink()
        else:
            stages = enumerate(index, 1) if len(index) == 3 else [(0, index[0])]
            sh(ws, "update-index", "--index-info", input_="".join(
                f"{ENTRIES[entry]} {ids[ENTRIES[entry]]} {stage}\tp\n" for stage, entry in stages if entry != "-"))
        if place == "file":
            path.write_text("new\n", encoding="utf-8")
        elif place == "link":
            path.symlink_to("f")
        elif place == "repository":
            shutil.copytree(base, path)
        elif place != "nothing":
            path.mkdir()
            if place == "folder":
                (path / "a").write_text("1\n", encoding="utf-8")
        shutil.copytree(ws, plain, symlinks=True)
        runs = [subprocess.run(["git", "-C", str(plain), "add", "-A"], capture_output=True).returncode for _ in "12"]
        ours = projects.git(ws, "add", "-A", check=False)
        if (ours.code == 0) != (runs == [0, 0]) or (ours.code == 0 and index_of(ws) != index_of(plain)):
            wrong.append((head, index, runs, index_of(plain), ours.code, ours.text, index_of(ws)))
    assert wrong == []


# What an owner can set for `git status` to print otherwise.
STATUS_SETTINGS = {
    "status.showStash": "true", "status.branch": "true", "status.aheadBehind": "true", "status.short": "true",
    "status.renames": "copies", "status.relativePaths": "true", "status.showUntrackedFiles": "no",
    "status.displayCommentPrefix": "true", "column.ui": "always", "column.status": "always", "color.ui": "always",
    "color.status": "always", "core.quotePath": "true", "advice.statusHints": "true",
}


@needs_host_git
@pytest.mark.parametrize("settings", [[key] for key in STATUS_SETTINGS] + [list(STATUS_SETTINGS)],
                         ids=lambda settings: settings[0] if len(settings) == 1 else "all")
def test_no_setting_of_the_owners_changes_what_is_staged(tmp_path, monkeypatch, settings):
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    ws = make_repo(tmp_path / "ws")
    (ws / ".gitignore").write_text("ignored\n1\n", encoding="utf-8")
    (ws / "moved").write_text("some text\n" * 9, encoding="utf-8")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "two")
    sh(ws, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    for key, value in (("branch.main.remote", "origin"), ("branch.main.merge", "refs/heads/main")):
        sh(ws, "config", key, value)
    (ws / "f").write_text("stashed\n", encoding="utf-8")
    sh(ws, "stash", "-q")
    (ws / "moved").rename(ws / "é b")
    (ws / "1").write_text("ignored\n", encoding="utf-8")       # the stash's line is `# stash 1`
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    for key in settings:
        sh(ws, "config", "--global", key, STATUS_SETTINGS[key])
    assert projects.snapshot(ws, "work") is True
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    assert sh(ws, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", "HEAD").splitlines() == [
        ".gitignore", "f", "é b"]


@needs_host_git
def test_a_new_file_alone_is_saved_whatever_the_owner_wants_to_see(tmp_path, monkeypatch):
    config = tmp_path / "gitconfig"
    config.write_text("[status]\n\tshowUntrackedFiles = no\n", encoding="utf-8")
    ws = make_repo(tmp_path / "ws")
    (ws / "new").write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert projects.snapshot(ws, "work") is True
    assert sh(ws, "ls-tree", "-r", "--name-only", "HEAD").split() == ["f", "new"]


@needs_host_git
def test_a_folder_named_like_the_number_of_stashes_is_saved(tmp_path, monkeypatch):
    config = tmp_path / "gitconfig"
    config.write_text("[status]\n\tshowStash = true\n", encoding="utf-8")
    ws = make_repo(tmp_path / "ws")
    (ws / "f").write_text("stashed\n", encoding="utf-8")
    sh(ws, "stash", "-q")
    (ws / "1").mkdir()
    (ws / "1" / "a").write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert projects.snapshot(ws, "work") is True
    assert sh(ws, "ls-tree", "-r", "--name-only", "HEAD").split() == ["1/a", "f"]


@needs_host_git
@pytest.mark.parametrize("line", ["# stash 1", "! 1"])
def test_a_line_about_something_else_stages_nothing(tmp_path, monkeypatch, line):
    ws, real = make_repo(tmp_path / "ws"), projects._run
    (ws / "1").mkdir()

    def run(args, **kwargs):
        result = real(args, **kwargs)
        return projects.GitResult(0, f"{line}\0", "") if "--porcelain=v2" in args else result
    monkeypatch.setattr(projects, "_run", run)
    projects.git(ws, "add", "-A")
    assert [entry.split("\t")[1] for entry in index_of(ws)] == ["f"]


@needs_host_git
@pytest.mark.parametrize("line", ["2 R. N... 100644 100644 100644 a a R100 1", "1 .M N... 1", "u UU 1", "3 1", "x", "#1"])
def test_a_line_that_is_not_understood_is_an_error(tmp_path, monkeypatch, line):
    ws, real = make_repo(tmp_path / "ws"), projects._run
    monkeypatch.setattr(projects, "_run", lambda args, **kwargs: projects.GitResult(0, f"{line}\0", "")
                        if "--porcelain=v2" in args else real(args, **kwargs))
    with pytest.raises(projects.GitError, match="list of changed files"):
        projects.git(ws, "add", "-A")


def test_refused_names_are_read_from_what_git_says():
    given = projects._breaks_first(["fine", "git~1", "x", "a/git~1", "x\ny", "two\nlines/git~1", "x\ny/git~1", "y",
                                    "x\nIgnoring path y/git~1", "z/git~1"])
    refused = [path for path in given if path.endswith("git~1")]
    said = "".join(f"warning: about line endings\nIgnoring path {path}\n" for path in refused)
    assert projects._refused_names(said, given) == refused and len(refused) == 6
    assert projects._refused_names(said.replace("warning: about line endings\n", ""), given) == refused
    assert projects._refused_names(said, ["not there"]) == []


@needs_host_git
def test_a_name_that_begins_like_another_is_told_apart(tmp_path):
    ws = make_repo(tmp_path / "ws")
    for name in ("x", "x\ny/git~1", "x\nz"):
        (ws / name).parent.mkdir(exist_ok=True)
        (ws / name).write_text("1\n", encoding="utf-8")
    with pytest.raises(projects.NotSaved) as caught:
        projects.snapshot(ws, "work")
    assert f"left out: {'x' + chr(10) + 'y/git~1'!r}. Rename" in str(caught.value)
    assert sh(ws, "ls-tree", "-z", "--name-only", "HEAD").split("\0") == ["f", "x", "x\nz", ""]


@needs_host_git
def test_a_file_that_came_back_is_not_called_refused(tmp_path, monkeypatch):
    ws, real = make_repo(tmp_path / "ws"), projects._run
    for name in ("came back", "git~1", "stays"):
        (ws / name).write_text("1\n", encoding="utf-8")

    def run(args, **kwargs):
        storing = "--add" in args
        if storing:
            (ws / "came back").unlink()
        result = real(args, **kwargs)
        if storing:
            (ws / "came back").write_text("2\n", encoding="utf-8")
        return result
    monkeypatch.setattr(projects, "_run", run)
    with pytest.raises(projects.NotSaved, match="git~1") as caught:
        projects.snapshot(ws, "work")
    assert "came back" not in str(caught.value) and "stays" not in str(caught.value)


MANY_NAMES = """
import resource, sys
from pathlib import Path
from harness import projects
resource.setrlimit(resource.RLIMIT_AS, (768 << 20,) * 2)
ws = Path(sys.argv[1])
try:
    projects.snapshot(ws, "work")
except projects.NotSaved as e:
    print(e)
"""


@needs_host_git
def test_many_refused_names_and_line_breaks_take_little_memory_and_time(tmp_path):
    """In a process of its own, with a limit on both."""
    ws = make_repo(tmp_path / "ws")
    for number in range(200):
        (ws / ("x" + "\n" * number)).write_text("1\n", encoding="utf-8")
    for number in range(4000):
        (ws / f"d{number}").mkdir()
        (ws / f"d{number}" / "git~1").write_text("1\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-c", MANY_NAMES, str(ws)], capture_output=True, text=True, timeout=60,
                          cwd=Path(projects.__file__).parents[1], check=False)
    assert done.returncode == 0, done.stderr[-500:]
    assert "and 3990 more" in done.stdout
    assert len(sh(ws, "ls-tree", "--name-only", "-z", "HEAD").split("\0")) == 202


# ---------------------------------------------------------------- git's own tidying

TIDY_CALLS = {
    "snapshot": lambda case: projects.snapshot(case.ws, "work"),
    "refresh": lambda case: projects.refresh_origin(case.project, case.ws),
    "member refresh": lambda case: clone.isolated_refresh_origin(case.ws, case.source, case.root),
    "publish": lambda case: projects.publish_local(case.project, case.ws, "agent/s1"),
    "merge": lambda case: projects.git(case.ws, "merge", "--quiet", "refs/heads/next"),
    "commit-tree": lambda case: projects.git(case.ws, "commit-tree", "-m", "x", "HEAD^{tree}"),
    "update-ref": lambda case: projects.git(case.ws, "update-ref", "refs/heads/x", "HEAD"),
    "reset": lambda case: projects.git(case.ws, "reset", "-q", "HEAD"),
}


@needs_host_git
@pytest.mark.parametrize("background", ["true", "false"])
@pytest.mark.parametrize("call", TIDY_CALLS)
def test_a_host_call_starts_no_tidying(tmp_path, monkeypatch, call, background):
    """Whatever the owner's or the workspace's own settings say."""
    source, ws = make_repo(tmp_path / "source"), tmp_path / "ws"
    case = SimpleNamespace(root=tmp_path, source=source, ws=ws, project=Project(name="p", repo=str(source)))
    projects.prepare(case.project, ws, "s1")
    sh(ws, "update-ref", "refs/heads/next", sh(ws, "commit-tree", "-m", "next", "-p", "HEAD", "HEAD^{tree}"))
    (source / "f").write_text("2\n", encoding="utf-8")
    sh(source, "commit", "-q", "-a", "-m", "two")
    (ws / "new").write_text("1\n", encoding="utf-8")
    loose = ws / ".git" / "objects" / "17"      # where git counts to guess how many there are
    loose.mkdir(exist_ok=True)
    made_up = {f"{number:038x}" for number in range(40)}
    for name in made_up:
        (loose / name).touch()
    config, trace = tmp_path / "gitconfig", tmp_path / "trace"
    trace.mkdir()
    for file in (config, ws / ".git" / "config"):
        for key, value in (("gc.auto", "1"), ("maintenance.auto", "true"), ("gc.autoDetach", background),
                           ("maintenance.autoDetach", background), ("fetch.writeCommitGraph", "true"),
                           ("gc.writeCommitGraph", "true")):
            sh(ws, "config", "--file", str(file), key, value)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    TIDY_CALLS[call](case)
    events = [json.loads(line) for file in trace.iterdir() for line in file.read_text(encoding="utf-8").splitlines()]
    started = [(event["sid"], event["argv"]) for event in events if event["event"] == "start"]
    # What a push starts in the owner's repository is that one's own affair.
    owners = tuple(sid for sid, argv in started if "receive-pack" in " ".join(argv))
    assert started and bool(owners) is (call == "publish")
    assert [argv for sid, argv in started if not sid.startswith(owners or "-")
            and {"gc", "maintenance", "repack", "prune", "commit-graph"} & set(argv)] == []
    assert not (ws / ".git" / "objects" / "info" / "commit-graphs").exists()
    assert made_up <= {path.name for path in loose.iterdir()}       # a real object's id can begin with 17 too


# ---------------------------------------------------------------- the snapshot's commit

def last_commit(ws: Path) -> list[str]:
    """What the last commit holds, and what HEAD's and the branch's reflog say of it, without the times."""
    logs = [log.read_text(encoding="utf-8").splitlines()[-1] if log.exists() else ""
            for log in (ws / ".git" / "logs" / "HEAD", ws / ".git" / "logs" / "refs" / "heads" / "main")]
    # `<old> <new> <name> <email> <time> <zone>\t<message>`: whether there was an old one, then who and what
    said = [re.sub(r"^(0{40})?\w* \w+ (.*>) \d+ \S+", r"\1 \2", line) for line in logs]
    return [sh(ws, "log", "-1", "--format=%T|%P|%an|%ae|%cn|%ce|%G?|%B"), sh(ws, "rev-parse", "HEAD:"),
            sh(ws, "symbolic-ref", "-q", "HEAD", check=False), sh(ws, "status", "--porcelain"), *said]


def unborn(ws: Path) -> None:
    ws.mkdir()
    sh(ws, "init", "-q", "-b", "main")


def born(ws: Path) -> None:
    make_repo(ws)


def detached(ws: Path) -> None:
    make_repo(ws)
    sh(ws, "checkout", "-q", "--detach")


def packed(ws: Path) -> None:
    make_repo(ws)
    sh(ws, "pack-refs", "--all")


@needs_host_git
@pytest.mark.parametrize("own_name", [False, True], ids=["agent", "own name"])
@pytest.mark.parametrize("start", [unborn, born, detached, packed], ids=lambda start: start.__name__)
def test_the_commit_is_the_one_git_makes(tmp_path, monkeypatch, start, own_name):
    ws, plain, ran = tmp_path / "ws", tmp_path / "plain", tmp_path / "ran"
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-02T03:04:05+0100")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-02T03:04:05+0100")
    start(ws)
    (ws / "new").write_text("1\n", encoding="utf-8")
    shutil.copytree(ws, plain, symlinks=True)
    for hook in ("pre-commit", "commit-msg", "prepare-commit-msg", "post-commit", "reference-transaction"):
        path = ws / ".git" / "hooks" / hook
        path.parent.mkdir(exist_ok=True)
        path.write_text(f'#!/bin/sh\necho {hook} >> "{ran}"\n', encoding="utf-8")
        path.chmod(0o755)
    if not own_name:        # the server's environment names nobody, so the agent's name counts
        for key in IDENTITY:
            monkeypatch.delenv(key)
    assert projects.snapshot(ws, "work\n\nand why") is True
    assert not ran.exists()
    sh(plain, "add", "-A")
    sh(plain, "-c", f"user.name={projects.AGENT_NAME}", "-c", f"user.email={projects.AGENT_EMAIL}",
       "commit", "-q", "--no-verify", "--no-gpg-sign", "-m", "work\n\nand why")
    shutil.rmtree(ws / ".git" / "hooks")
    assert last_commit(ws) == last_commit(plain)
    assert sh(ws, "rev-parse", "HEAD") == sh(plain, "rev-parse", "HEAD")
    assert projects.snapshot(ws, "again") is False


@needs_host_git
def test_an_empty_repository_has_nothing_to_commit(tmp_path):
    ws = tmp_path / "ws"
    unborn(ws)
    (ws / "gone").write_text("1\n", encoding="utf-8")
    sh(ws, "add", "gone")
    (ws / "gone").unlink()
    assert projects.snapshot(ws, "work") is False
    assert sh(ws, "for-each-ref") == ""


@needs_host_git
def test_a_branch_that_moved_during_the_commit_stays(case, monkeypatch):
    (case.ws / "new").write_text("1\n", encoding="utf-8")
    real, moved = projects._run, []

    def run(args, **kwargs):
        if "commit-tree" in args and not moved:
            moved.append(sh(case.ws, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "the session's own"))
            sh(case.ws, "update-ref", "HEAD", moved[0])
        return real(args, **kwargs)
    monkeypatch.setattr(projects, "_run", run)
    with pytest.raises(projects.GitError, match="changed during this operation"):
        projects.snapshot(case.ws, "work")
    assert [sh(case.ws, "rev-parse", "HEAD")] == moved


@needs_host_git
@pytest.mark.parametrize("unborn_branch", [False, True])
def test_the_commit_only_follows_the_commit_it_was_made_for(tmp_path, monkeypatch, unborn_branch):
    """The branch moves in the host's own copy, between reading it and writing it: the old value is named."""
    ws = tmp_path / "ws"
    (unborn if unborn_branch else make_repo)(ws)
    (ws / "new").write_text("1\n", encoding="utf-8")
    real, moved = projects._run, []

    def run(args, **kwargs):
        if "update-ref" in args and not moved:
            flags = args[:args.index("update-ref")]
            flags = flags[:-4] if flags[-4] == "-c" else flags
            moved.append(real([*flags, "commit-tree", "-m", "another", real([*flags, "write-tree"], **kwargs).out.strip()],
                              **kwargs).out.strip())
            real([*flags, "update-ref", "HEAD", moved[0]], **kwargs)
        return real(args, **kwargs)
    monkeypatch.setattr(projects, "_run", run)
    with pytest.raises(projects.GitError, match="update-ref failed"):
        projects.snapshot(ws, "work")
    assert moved


@needs_host_git
def test_what_the_work_tree_does_after_staging_starts_nothing(case, monkeypatch):
    """The agent's git empties the index between the staging and the commit: the save starts again, and still doesn't
    look into the submodule."""
    (case.ws / "f").write_text("mine\n", encoding="utf-8")
    real, rounds = projects._add_all, []

    def add_all(*args):
        result = real(*args)
        if not rounds:
            sh(case.ws, "-c", "core.hooksPath=", "reset", "-q")
            case.marker.unlink(missing_ok=True)
        rounds.append(result)
        return result
    monkeypatch.setattr(projects, "_add_all", add_all)
    assert projects.snapshot(case.ws, "work") is True
    assert len(rounds) == 2 and not case.marker.exists()
    assert sh(case.ws, "show", "HEAD:f") == "mine"


@needs_host_git
def test_the_end_of_a_run_saves_the_rest_and_says_what_is_missing(case):
    base = sh(case.ws, "rev-parse", "HEAD")
    sh(case.ws, "checkout", "-q", "-b", "work")
    for name in ("new", "git~1"):
        (case.ws / name).write_text("1\n", encoding="utf-8")
    saved = projects.save_work(case.ws, "work")
    assert saved.pop("auto_commit") is True and "'git~1'" in saved.pop("not_saved") and saved == {}
    assert len(projects.commits_ahead(case.ws, base)) == 1
    assert sh(case.ws, "show", "HEAD:new") == "1"
    saved = projects.save_work(case.ws, "again")
    assert saved.pop("auto_commit") is False and "'git~1'" in saved["not_saved"]
    (case.ws / "git~1").unlink()
    assert projects.save_work(case.ws, "again") == {"auto_commit": False}


@needs_host_git
def test_the_mac_runner_saves_the_rest_and_says_what_is_missing(case):
    sid = "0123456789"
    ws, branch = case.root / "workspaces" / sid, f"agent/{sid}"
    base = sh(case.source, "rev-parse", "HEAD")
    projects.prepare(case.project, ws, sid)
    for name in ("new", "git~1"):
        (ws / name).write_text("1\n", encoding="utf-8")
    runner = harness_runner.Executor(ws.parent, [case.root], None, case.root, min_free_gb=0)
    info = runner.op_save_branch({"session": sid, "repo": str(case.source), "branch": branch,
                                  "base_commit": base})
    assert "'git~1'" in info["not_saved"] and info["auto_commit"] and info["published"]
    assert sh(case.source, "show", f"{branch}:new") == "1"


@needs_host_git
def test_new_files_outside_a_sparse_checkout_are_committed(tmp_path):
    ws = make_repo(tmp_path / "ws")
    for name in ("in/a", "out/a"):
        (ws / name).parent.mkdir()
        (ws / name).write_text("1\n", encoding="utf-8")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "two folders")
    sh(ws, "sparse-checkout", "set", "in")
    assert not (ws / "out").exists()
    (ws / "out").mkdir()
    (ws / "out" / "new").write_text("1\n", encoding="utf-8")
    assert projects.snapshot(ws, "work") is True
    assert sh(ws, "ls-tree", "-r", "--name-only", "HEAD").split() == ["f", "in/a", "out/a", "out/new"]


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
    "status": (), "diff": ("HEAD",), "log": ("-p",), "show": ("HEAD",),
    "fetch": ("-q", "SOURCE", "+refs/heads/*:refs/remotes/origin/*"), "push": ("-q", "SOURCE", "HEAD:refs/heads/x"),
    "clone": ("-q", "SOURCE", "copy"), "checkout": ("-q", "-f", "HEAD~1"), "reset": ("-q", "--hard", "HEAD~1"),
    "read-tree": ("-u", "--reset", "HEAD~1"), "add": ("-A",), "cat-file": ("-p", "HEAD:"),
    "checkout-index": ("-f", "-a"), "commit-tree": ("HEAD^{tree}", "-m", "x"), "config": ("--list",),
    "diff-tree": ("-r", "HEAD~1", "HEAD"), "for-each-ref": (), "gc": ("--quiet",), "hash-object": ("-w", "f"),
    "init": ("-q", "other"), "ls-files": ("--stage", "--modified", "--others"), "ls-remote": ("SOURCE",),
    "ls-tree": ("-r", "HEAD"),
    "merge": ("-q", "--ff-only", "HEAD"), "merge-base": ("HEAD", "HEAD~1"),
    "merge-tree": ("--write-tree", "HEAD", "HEAD~1"), "mktree": (), "pack-refs": ("--all",),
    "pack-objects": ("-q", "--all", "made"),
    "reflog": ("expire", "--all"), "remote": ("update",), "rev-list": ("--objects", "HEAD"), "rev-parse": ("HEAD",),
    "symbolic-ref": ("HEAD",), "update-index": ("--add", "--remove", "--", "lib", "f"),
    "update-ref": ("refs/heads/x", "HEAD"), "write-tree": (),
}


# Each time a branch that can be fast-forwarded to, but not over the uncommitted work.
FAILS_ALSO = {"merge": ("ahead",), "checkout": ("ahead",), "read-tree": ("-m", "-u", "HEAD", "ahead"),
              "reset": ("--merge", "ahead")}
# The same commands with nothing to do, and so that they fail: git then prints other things, a status for one.
NOTHING_TO_DO = {
    "status": ("-s", "--", "none"), "diff": ("--cached",), "log": ("-p", "HEAD..HEAD"), "show": ("-s", "HEAD"),
    "fetch": ("SOURCE", "HEAD"), "push": ("SOURCE", "HEAD:refs/heads/there"), "clone": ("-n", "SOURCE", "copy"),
    "checkout": ("HEAD",), "reset": (), "read-tree": ("-m", "-u", "HEAD"), "add": ("--", "f"),
    "cat-file": ("-t", "HEAD"), "checkout-index": ("-a",), "commit-tree": ("HEAD^{tree}", "-p", "HEAD", "-m", "x"),
    "config": ("--get", "core.bare"), "diff-tree": ("-p", "HEAD", "HEAD"), "for-each-ref": ("refs/none",),
    "gc": ("--auto",), "hash-object": ("f",), "init": (), "ls-files": ("--", "none"),
    "ls-remote": ("SOURCE", "none"), "ls-tree": ("HEAD", "none"),
    "merge": ("--ff-only", "HEAD~1"), "merge-base": ("HEAD", "HEAD"), "merge-tree": ("--write-tree", "HEAD", "HEAD"),
    "mktree": (), "pack-refs": (), "reflog": (),
    "pack-objects": ("-q", "made"),
    "remote": (), "rev-list": ("HEAD..HEAD",), "rev-parse": ("--git-dir",), "symbolic-ref": ("-q", "HEAD"),
    "update-index": ("--refresh", "-q"), "update-ref": ("HEAD", "HEAD"), "write-tree": (),
}
FAILS = {
    "status": ("--none",), "diff": ("none",), "log": ("none",), "show": ("none",),
    "fetch": ("SOURCE", "none"), "push": ("SOURCE", "HEAD~1:refs/heads/there"), "clone": ("none", "copy"),
    "checkout": ("side",), "reset": ("--merge", "side"), "read-tree": ("-m", "-u", "HEAD", "side"),
    "add": ("--", "none"), "cat-file": ("-e", "HEAD:none"), "checkout-index": ("none",),
    "commit-tree": ("none", "-m", "x"), "config": ("--get", "no.key"), "diff-tree": ("none",),
    "for-each-ref": ("--none",), "gc": ("--none",), "hash-object": ("none",), "init": ("f",),
    "ls-files": ("--error-unmatch", "none"), "ls-remote": ("--exit-code", "SOURCE", "none"),
    "ls-tree": ("none",), "merge": ("side",), "merge-base": ("HEAD", "none"), "merge-tree": ("--write-tree", "HEAD", "side"),
    "mktree": ("--none",), "pack-objects": ("--none",), "pack-refs": ("--none",), "reflog": ("--none",),
    "remote": ("show", "none"),
    "rev-list": ("none",), "rev-parse": ("--verify", "none"), "symbolic-ref": ("none",),
    "update-index": ("--refresh",), "update-ref": ("HEAD", "none"), "write-tree": ("--prefix=none/",),
}


def test_every_listed_command_has_a_case():
    assert set(COMMANDS) == set(NOTHING_TO_DO) == set(FAILS) == set(projects._WORKSPACE_COMMANDS)


@needs_host_git
@pytest.mark.parametrize(("does", "command"), [
    *((does, command) for does in ("something", "nothing", "fails") for command in COMMANDS),
    *(("fails on work", command) for command in FAILS_ALSO)])
def test_a_listed_command_leaves_submodules_alone(case, monkeypatch, command, does):
    sh(case.ws, "config", "submodule.lib.active", "true")
    sh(case.source, "branch", "there", "main")
    if does == "nothing":
        sh(case.ws, "push", "-q", str(case.source), "+HEAD:refs/heads/there")
    if does.startswith("fails"):
        # `side` and `ahead` change the file with uncommitted work, and move the submodule's pointer.
        blob = sh(case.ws, "hash-object", "-w", "--stdin", input_="side\n")
        tree = sh(case.ws, "mktree", input_=f"100644 blob {blob}\tf\n"
                                            f"160000 commit {sh(case.ws, 'rev-parse', 'HEAD')}\tlib\n")
        for branch, parent in (("side", "HEAD~1"), ("ahead", "HEAD")):
            sh(case.ws, "branch", branch, sh(case.ws, "commit-tree", tree, "-p", parent, "-m", branch))
    if does != "nothing" or command == "status":
        (case.ws / "f").write_text("mine\n", encoding="utf-8")
    config, trace, own = case.root / "gitconfig", case.root / "trace", None
    config.write_text(RECURSE, encoding="utf-8")
    trace.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_TRACE2_EVENT": str(trace)}
    if command == "add":
        own = case.root / "index"
        env["GIT_INDEX_FILE"] = str(own)
    args = [arg.replace("SOURCE", str(case.source))
            for arg in {"something": COMMANDS, "nothing": NOTHING_TO_DO, "fails": FAILS, "fails on work": FAILS_ALSO}[
                does][command]]
    case.marker.unlink(missing_ok=True)
    result = projects._run(["-C", str(case.ws), command, *args], env=env, own_index=own, check=False)
    assert (result.code != 0) is does.startswith("fails"), result.text
    assert not case.marker.exists(), case.marker.read_text(encoding="utf-8")
    assert started_inside(trace, case) == []


@needs_host_git
def test_the_save_of_a_resolved_merge_leaves_submodules_alone(case, monkeypatch):
    """Both sides moved the submodule's pointer, and git itself would look into it to compare them."""
    plain = ("-c", "core.hooksPath=", "-c", "core.fsmonitor=", "-c", "filter.z.clean=")
    begun, first = sh(case.ws, "rev-parse", "HEAD"), sh(case.lib, "rev-parse", "HEAD")
    second = sh(case.lib, *plain, "commit-tree", "HEAD^{tree}", "-p", first, "-m", "two")
    third = sh(case.lib, *plain, "commit-tree", "HEAD^{tree}", "-p", first, "-m", "three")
    sides = []
    for text, pointer in (("ours", second), ("theirs", third)):
        blob = sh(case.ws, "hash-object", "-w", "--stdin", input_=f"{text}\n")
        tree = sh(case.ws, "mktree", input_=f"100644 blob {blob}\tf\n160000 commit {pointer}\tlib\n")
        sides.append(sh(case.ws, "commit-tree", tree, "-p", begun, "-m", text))
    sh(case.ws, *plain, "reset", "-q", "--hard", sides[0])
    sh(case.ws, *plain, "merge", sides[1], check=False)
    (case.ws / "f").write_text("both\n", encoding="utf-8")
    sh(case.ws, "update-index", "--cacheinfo", f"160000,{third},lib")
    sh(case.lib, *plain, "update-ref", "HEAD", third)
    config, trace = case.root / "gitconfig", case.root / "trace"
    config.write_text(RECURSE, encoding="utf-8")
    trace.mkdir()
    case.marker.unlink(missing_ok=True)
    with monkeypatch.context() as during:
        during.setenv("GIT_CONFIG_GLOBAL", str(config))
        during.setenv("GIT_TRACE2_EVENT", str(trace))
        assert projects.snapshot(case.ws, "work") is True
    assert not case.marker.exists(), case.marker.read_text(encoding="utf-8")
    assert started_inside(trace, case) == []
    assert sh(case.ws, "log", "-1", "--format=%P").split() == sides
    assert sh(case.ws, "rev-parse", "HEAD:lib") == third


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
    (), ("-C", "x"), ("submodule", "update"), ("stash",), ("pull",), ("commit", "-m", "x"),
    ("-c", "a.b=c", "worktree", "add", "x"),
    ("fetch", "--recurse-submodules"), ("push", "--recurse-submodules=on-demand", "x"),
    ("ls-files", "--recurse-submodules"), ("status", "--ignore-submodules=none"), ("status", "--ignore-submodules"),
    ("diff", "--submodule=log"), ("log", "--submodule"), ("merge", "--no-ff", "x"), ("checkout", "--no-quiet"),
    ("checkout", "-m", "x"), ("checkout", "-qm", "x"), ("checkout", "--merge", "x"),
    ("checkout", "--conflict=diff3", "x"), ("add", "-A"),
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
    assert args[at:] == ["status", "--ignore-submodules=dirty", "--no-show-stash", "-z"]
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
    ("harness/tools.py", "git_clone"): "runs inside the session's sandbox",
    ("harness/policy.py", "_git_command"): "takes a command apart, starts nothing",
}
# The functions of `harness.projects` that work on the owner's source repository, where git runs as given.
ON_THE_SOURCE = {"_is_bare", "head", "_delete_branch", "_merge_saved", "_saved_tip", "_squash_commit", "git", "borrowed",
                 "_source_objects", "hold_repository", "_refuse_unless_ready", "_squashed_tree", "_land", "_own_merge",
                 "_delete_merged", "_lacks", "_names", "_changes_again", "_taken_out",
                 "merge"}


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
