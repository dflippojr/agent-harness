"""Merges into one project: each puts its own work on the base, says "merged" only when that is there, and leaves everything
else in the project's repository alone. The steps are held in place: a merge stops before each of its git commands in turn
while something else happens. Most tests run a second time without the harness's own lock, since another program's git knows
nothing of it. Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from harness import projects
from harness.config import Project
from harness.llm import Completion
from harness.runner import when_repository_is_free

from host_git import needs_host_git
from test_api import make_client, wait_for
from test_daemon import call
from test_secret_scan import make_repo
from waits import scaled

pytestmark = needs_host_git

LOCK = pytest.mark.parametrize("lock", [True, False], ids=["lock", "no lock"])
KIND = pytest.mark.parametrize("bare", [False, True], ids=["checkout", "bare"])


def sh(repo: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check)
    return done.stdout.strip()


class Session:
    def __init__(self, place: Place, sid: str, files: dict[str, str]):
        self.place, self.sid, self.branch, self.ws = place, sid, f"agent/{sid}", place.root / f"ws-{sid}"
        self.files, self.said = files, ""
        made = projects.prepare(place.project, self.ws, sid)
        self.base, self.start = made["base_branch"], made["base_commit"]
        for name, text in files.items():
            (self.ws / name).write_text(text)

    def merge(self, project: Project | None = None) -> dict | None:
        """What the merge answers, or None when it is refused."""
        self.result = None
        try:
            self.result = projects.merge(project or self.place.project, self.ws, self.sid, self.branch, self.base,
                                         f"Work of {self.sid}", start=self.start)
            self.said = self.result["message"]
        except projects.GitError as e:
            self.said = e.shown
        return self.result

    def check(self) -> bool:
        """Whether it is merged. Then its commit is on the base and holds its files and no others. If it isn't, its
        branch is still there with all of its work."""
        if self.result is None:
            assert sh(self.place.repo, "rev-parse", self.branch) == sh(self.ws, "rev-parse", self.branch), self.said
            return False
        assert self.result["merged"] is True, self.result
        made = self.result["commit"]
        assert made[:10] in self.said
        assert sh(self.place.repo, "merge-base", "--is-ancestor", made, "main") == ""
        assert sh(self.place.repo, "log", "-1", "--format=%s", made) == f"Work of {self.sid}"
        assert set(sh(self.place.repo, "show", "--name-only", "--format=", made).split()) == set(self.files)
        for name, text in self.files.items():
            assert sh(self.place.repo, "show", f"main:{name}") == text.strip()
        return True


TEMPLATES: dict[bool, Path] = {}


@pytest.fixture(scope="module", autouse=True)
def templates(tmp_path_factory):
    root = tmp_path_factory.mktemp("templates")
    for bare in (False, True):
        repo = TEMPLATES[bare] = root / ("bare" if bare else "checkout")
        subprocess.run(["git", "init", "-q", "-b", "main", *(["--bare"] if bare else []), str(repo)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@t.example"), ("gc.auto", "0"), ("maintenance.auto", "false")):
            sh(repo, "config", key, value)
    checkout = TEMPLATES[False]
    for name in ("README", "theirs.txt"):
        (checkout / name).write_text("start\n")
    sh(checkout, "add", "-A")
    sh(checkout, "commit", "-qm", "Start")
    sh(checkout, "push", "-q", str(TEMPLATES[True]), "main")


class Place:
    """A project with a repository, either a checkout or a bare one."""

    def __init__(self, root: Path, bare: bool = False):
        self.root, self.repo, self.count = root, root / "source", 0
        root.mkdir(exist_ok=True)
        if bare:
            self.repo = root / "bare.git"
        shutil.copytree(TEMPLATES[bare], self.repo, symlinks=True)
        self.project = Project(name="p", repo=str(self.repo))

    def session(self, files: dict[str, str] | None = None) -> Session:
        self.count += 1
        sid = f"s{self.count:03}"
        return Session(self, sid, files or {f"{sid}.txt": f"{sid}\n"})

    def branches(self) -> list[str]:
        return sh(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


class Steps:
    """Calls `before(n)` before the n-th git command that a thread runs for a merge in the project's repository."""

    def __init__(self, monkeypatch, before):
        self.counts: dict[str, int] = {}
        real = projects.git

        def git(repo, *args, **kwargs):
            name = threading.current_thread().name
            if name in self.counts and (kwargs.get("trusted") or args[0] == "push"):
                self.counts[name] += 1
                before(name, self.counts[name])
            return real(repo, *args, **kwargs)
        monkeypatch.setattr(projects, "git", git)


def without_the_lock(monkeypatch, lock: bool) -> None:
    if not lock:
        monkeypatch.setattr(projects, "hold_repository", lambda *_, **__: contextlib.nullcontext(), raising=False)


def at_every_step(monkeypatch, tmp_path: Path, bare: bool, meanwhile, after) -> int:
    """One merge for each of its git steps, in a repository of its own: `meanwhile(place)` runs before that step, and
    `after(place, session, step)` when the merge is over."""
    step = 0
    while True:
        step += 1
        place = Place(tmp_path / f"r{step}", bare)
        session = place.session()

        def before(_name: str, n: int, step=step, place=place) -> None:
            if n == step:
                meanwhile(place)
        with monkeypatch.context() as patch:
            steps = Steps(patch, before)
            steps.counts["MainThread"] = 0
            session.merge()
        after(place, session, step)
        shutil.rmtree(place.root)
        if steps.counts["MainThread"] < step:
            return step


# Two merges ---------------------------------------------------------------------------------------------------
@LOCK
@KIND
def test_a_merge_that_comes_at_any_step_of_another(tmp_path, monkeypatch, bare, lock):
    without_the_lock(monkeypatch, lock)
    waiting: list = []

    def meanwhile(place: Place) -> None:
        other = place.session()
        thread = threading.Thread(target=other.merge)
        thread.start()
        thread.join(0.15 if lock else 60)       # with the lock it waits, so the first goes on
        waiting[:] = [other, thread]

    def after(place: Place, session: Session, _step: int) -> None:
        merged = [session.check()]
        if waiting:
            waiting[1].join(60)
            merged.append(waiting[0].check())
            waiting.clear()
        assert not lock or all(merged), session.said
        if not bare:
            assert sh(place.repo, "status", "--short") == ""
    assert at_every_step(monkeypatch, tmp_path, bare, meanwhile, after) > 5


@KIND
def test_two_merges_that_take_turns_step_by_step_without_the_lock(tmp_path, monkeypatch, bare):
    """The second starts after some steps of the first, and from then on each does one step while the other waits."""
    without_the_lock(monkeypatch, False)
    for head_start in range(1, 14):
        place = Place(tmp_path / f"r{head_start}", bare)
        both = [place.session(), place.session()]
        turn, state = threading.Condition(), {"next": 0, "over": set()}

        def before(name: str, n: int, turn=turn, state=state, head_start=head_start) -> None:
            me = int(name)
            with turn:
                if me == 0 and n <= head_start:
                    return
                if (me, n) != (1, 1):
                    state["next"] = 1 - me
                    turn.notify_all()
                assert turn.wait_for(lambda: state["next"] == me or state["over"], 30)

        def run(me: int, both=both, turn=turn, state=state) -> None:
            both[me].merge()
            with turn:
                state["over"].add(me)
                turn.notify_all()
        with monkeypatch.context() as patch:
            Steps(patch, before).counts.update({"0": 0, "1": 0})
            threads = [threading.Thread(target=run, args=(me,), name=str(me)) for me in (0, 1)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        for session in both:
            session.check()
        if not bare:
            assert sh(place.repo, "status", "--short") == ""
        shutil.rmtree(place.root)


# A person who works in the folder -----------------------------------------------------------------------------
def stage(place: Place) -> None:
    (place.repo / "mine.txt").write_text("mine\n")
    sh(place.repo, "add", "mine.txt")


def edit(place: Place) -> None:
    (place.repo / "theirs.txt").write_text("mine\n")


def stage_the_same_name(place: Place) -> None:
    (place.repo / "s001.txt").write_text("mine\n")
    sh(place.repo, "add", "s001.txt")


def commit(place: Place) -> None:
    stage(place)
    sh(place.repo, "commit", "-qm", "By hand")


def switch(place: Place) -> None:
    sh(place.repo, "checkout", "-q", "-b", "side")
    stage(place)


@pytest.mark.parametrize("does, name", [(stage, "mine.txt"), (edit, "theirs.txt"), (stage_the_same_name, "s001.txt"),
                                        (commit, "mine.txt"), (switch, "mine.txt")], ids=lambda v: getattr(v, "__name__", ""))
def test_what_a_person_does_in_the_folder_at_any_step_stays(tmp_path, monkeypatch, does, name):
    done: list = []

    def meanwhile(place: Place) -> None:
        if does is stage_the_same_name and (place.repo / name).exists():
            return      # the merge has put its own there
        does(place)
        done.append(place)

    def after(place: Place, session: Session, step: int) -> None:
        session.check()
        if place not in done:
            return
        assert (place.repo / name).read_text() == "mine\n"
        if does in (stage, stage_the_same_name, switch):
            assert sh(place.repo, "diff", "--cached", "--name-only") == name, step
        elif does is edit:
            assert sh(place.repo, "status", "--short").strip() == f"M {name}", step
        else:
            assert sh(place.repo, "show", f"main:{name}") == "mine" and session.result, session.said
            assert sh(place.repo, "status", "--short") == "", step
    at_every_step(monkeypatch, tmp_path, False, meanwhile, after)
    assert done


@pytest.mark.parametrize("held", ["index.lock", "refs/heads/main.lock"])
def test_a_merge_that_git_refuses_leaves_nothing_behind(tmp_path, held):
    place = Place(tmp_path)
    session, before = place.session(), sh(place.repo, "rev-parse", "main")
    edit(place)
    (place.repo / ".git" / held).touch()
    assert session.merge() is None and "another git is at work" in session.said
    session.check()
    (place.repo / ".git" / held).unlink()
    assert sh(place.repo, "rev-parse", "main") == before
    assert sh(place.repo, "status", "--short").strip() == "M theirs.txt"
    assert session.merge() and session.check()
    assert (place.repo / "theirs.txt").read_text() == "mine\n"


@pytest.mark.parametrize("staged", ["", "mine.txt", "their file isn't in the index", "their change isn't in the index"])
def test_a_base_that_moves_while_git_moves_the_files(tmp_path, monkeypatch, staged):
    """Another program's git moves the base after this one moved the files, so git can't move the branch any more."""
    place = Place(tmp_path)
    session, real = place.session(), projects.git
    name = "theirs.txt" if "change" in staged else "s002.txt"
    theirs = place.session({name: "s002\n"})
    projects.snapshot(theirs.ws, "theirs")
    sh(place.repo, "fetch", "-q", str(theirs.ws), theirs.branch)
    came: list[str] = []

    def git(repo, *args, **kwargs):
        if "--ff-only" in args and not came:
            sh(place.repo, "read-tree", "-m", "-u", "HEAD", args[-1])
            came.append(sh(place.repo, "rev-parse", "FETCH_HEAD"))
            sh(place.repo, "update-ref", "refs/heads/main", came[0])
            if staged == "mine.txt":
                stage(place)
            elif staged:
                (place.repo / name).write_text("s002\n")
            return projects.GitResult(128, "", "fatal: cannot lock ref 'HEAD'")
        return real(repo, *args, **kwargs)
    monkeypatch.setattr(projects, "git", git)
    session.merge()
    session.check()
    if staged == "mine.txt":
        assert session.result is None and "staged changes" in session.said
        assert (place.repo / "mine.txt").read_text() == "mine\n"
        assert sh(place.repo, "status", "--short") == "A  mine.txt"
    elif staged:        # git did that, and only a person can tell what it should be
        assert session.result is None and "s001.txt" not in sh(place.repo, "status", "--short")
        assert (place.repo / name).read_text() == "s002\n" and not (place.repo / "s001.txt").exists()
        # The refusal says how to put it right, and that a commit would take their work from the base again.
        assert sh(place.repo, "diff", "--cached", "--name-only") == name
        assert session.merge() is None and "staged changes" in session.said and "`git reset -- <file>`" in session.said
        assert "`git diff --cached`" in session.said
        sh(place.repo, "reset", "-q", "--", name)
        assert sh(place.repo, "status", "--short") == "" and (place.repo / name).read_text() == "s002\n"
        assert session.merge() and session.check()
    else:
        assert session.result and sh(place.repo, "status", "--short") == ""
    assert sh(place.repo, "merge-base", "--is-ancestor", came[0], "main") == ""


def test_changes_that_are_in_the_way_stay(tmp_path):
    place = Place(tmp_path)
    session = place.session({"theirs.txt": "session\n"})
    edit(place)
    assert session.merge() is None and "not committed are in the way" in session.said
    session.check()
    assert (place.repo / "theirs.txt").read_text() == "mine\n"
    assert sh(place.repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("held", [False, True], ids=["", "the branch is locked"])
def test_an_ignored_file_of_a_person_stays(tmp_path, held):
    place = Place(tmp_path)
    (place.repo / ".git" / "info").mkdir(exist_ok=True)
    (place.repo / ".git" / "info" / "exclude").write_text(".env\nkept/log\n")
    session = place.session({".env": "session\n", "kept": "session\n"})
    (place.repo / ".env").write_text("mine\n")
    (place.repo / "kept").mkdir()
    (place.repo / "kept" / "log").write_text("mine\n")
    if held:
        (place.repo / ".git" / "refs" / "heads" / "main.lock").touch()
    stays(session, "not committed are in the way: ", "'.env'")
    assert session.result is None
    assert (place.repo / ".env").read_text() == (place.repo / "kept" / "log").read_text() == "mine\n"
    assert sh(place.repo, "status", "--short") == ""


def test_a_refusal_brings_back_no_file_that_a_person_deleted(tmp_path):
    """Git refused before it moved anything, so there is nothing to take back."""
    place = Place(tmp_path)
    (place.repo / "folder").mkdir()
    for name in "ab":
        (place.repo / "folder" / name).write_text(f"{name}\n")
    sh(place.repo, "add", "-A")
    sh(place.repo, "commit", "-qm", "A folder")
    (place.repo / ".git" / "info").mkdir(exist_ok=True)
    (place.repo / ".git" / "info" / "exclude").write_text("*.log\n")
    session = place.session()
    shutil.rmtree(session.ws / "folder")
    (session.ws / "folder").write_text("a file now\n")
    (place.repo / "folder" / "my.log").write_text("mine\n")
    (place.repo / "folder" / "a").unlink()
    stays(session, "not committed are in the way: 'folder'")
    assert sh(place.repo, "status", "--short") == "D folder/a"
    assert (place.repo / "folder" / "my.log").read_text() == "mine\n"


def test_a_name_with_a_line_break_cuts_no_list(tmp_path):
    place = Place(tmp_path)
    names = ["a", "new\nline", "two\n\nmore", "z"]
    session = place.session(dict.fromkeys(names, "session\n"))
    for name in names:
        (place.repo / name).write_text("mine\n")
    stays(session, f": {projects.several([projects.named(name) for name in names])}. Commit them there")


def test_a_submodule_that_was_moved_is_taken_back_too(tmp_path):
    """The repository's own setting hides such a change from `git diff`."""
    place = Place(tmp_path)
    old, new = (sh(place.repo, "commit-tree", "-m", text, "main^{tree}") for text in ("Old", "New"))
    sh(place.repo, "update-index", "--add", "--cacheinfo", f"160000,{old},lib")
    sh(place.repo, "commit", "-qm", "A submodule")
    sh(place.repo, "config", "diff.ignoreSubmodules", "all")
    session = place.session()
    (session.ws / "s001.txt").unlink()
    sh(session.ws, "update-index", "--cacheinfo", f"160000,{new},lib")
    sh(session.ws, "commit", "-qm", "Move it")
    lock = place.repo / ".git" / "refs" / "heads" / "main.lock"
    lock.touch()
    stays(session, "")
    lock.unlink()
    assert sh(place.repo, "ls-files", "-s", "lib").split()[1] == old
    sh(place.repo, "update-index", "--cacheinfo", f"160000,{new},lib")
    stays(session, "has staged changes")
    sh(place.repo, "update-index", "--cacheinfo", f"160000,{old},lib")
    assert session.merge()["merged"] and sh(place.repo, "rev-parse", "main:lib") == new


def test_a_merge_that_stops_half_way_says_that_files_can_be_left(tmp_path):
    place = Place(tmp_path)
    sh(place.repo, "config", "filter.broken.smudge", "false")
    sh(place.repo, "config", "filter.broken.required", "true")
    (place.repo / ".git" / "info").mkdir(exist_ok=True)
    (place.repo / ".git" / "info" / "attributes").write_text("*.bin filter=broken\n")
    stays(place.session({"a": "session\n", "z.bin": "session\n"}), "can be left in the folder")


@KIND
def test_what_a_hook_says_is_no_file_name(tmp_path, bare):
    place = Place(tmp_path, bare)
    session = place.session()
    hook = place.repo / ("hooks" if bare else ".git/hooks") / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\n[ "$1" = prepared ] || exit 0\nwhile read a b c; do [ "$c" != refs/heads/main ] || '
                    '{ printf "\\t/srv/private\\n" >&2; exit 1; }; done\n')
    hook.chmod(0o755)
    stays(session, "")
    assert session.result is None and "private" not in session.said
    assert ("folder of the project's repository" in session.said) == (not bare)     # a bare one has no files


def test_a_session_that_took_main_in_after_its_merge(tmp_path):
    """All of it is on main, but no commit there is this work alone, so the branch stays."""
    place = Place(tmp_path)
    session = place.session()
    session.merge()
    sh(session.ws, "pull", "-q", "--no-rebase", str(place.repo), "main")
    stays(session, "nothing was added to main", "the branch agent/s001 stays")


def test_a_branch_that_is_set_to_squash_its_merges(tmp_path):
    place = Place(tmp_path)
    sh(place.repo, "config", "branch.main.mergeOptions", "--squash")
    session = place.session()
    assert session.merge() and session.check() and sh(place.repo, "status", "--short") == ""


@KIND
def test_a_base_that_does_not_take_the_commit_is_not_called_merged(tmp_path, monkeypatch, bare):
    place = Place(tmp_path, bare)
    session, before, real = place.session(), sh(place.repo, "rev-parse", "main"), projects.git

    def git(repo, *args, **kwargs):
        """Git says yes to the last step and does nothing."""
        if kwargs.get("trusted") and (args[0] == "commit" or "--ff-only" in args or
                                      (args[0] == "update-ref" and "refs/heads/main" in args)):
            return projects.GitResult(0, "", "")
        return real(repo, *args, **kwargs)
    monkeypatch.setattr(projects, "git", git)
    assert session.merge() is None and "nothing was merged" in session.said
    session.check()
    assert sh(place.repo, "rev-parse", "main") == before


@KIND
def test_a_branch_that_got_a_commit_meanwhile_stays(tmp_path, monkeypatch, bare):
    later: list[str] = []

    def meanwhile(place: Place) -> None:
        if "agent/s001" in place.branches():
            tree = sh(place.repo, "rev-parse", "agent/s001^{tree}")
            later[:] = [sh(place.repo, "commit-tree", "-p", "agent/s001", "-m", "Later", tree)]
            sh(place.repo, "update-ref", "refs/heads/agent/s001", later[0])

    def after(place: Place, session: Session, _step: int) -> None:
        if later:
            assert sh(place.repo, "rev-parse", "agent/s001") == later.pop()
            assert session.result is None or (session.result["merged"] and "was not deleted" in session.said)
    at_every_step(monkeypatch, tmp_path, bare, meanwhile, after)


# Merging again ------------------------------------------------------------------------------------------------
@KIND
def test_merging_again_names_the_sessions_own_commit(tmp_path, bare):
    place = Place(tmp_path, bare)
    first, second = place.session(), place.session()
    own = first.merge()["commit"]
    second.merge()
    base = sh(place.repo, "rev-parse", "main")
    for _ in range(2):
        again = first.merge()
        assert again["merged"] is True and again["commit"] == own and "already" in again["message"]
        assert own[:10] in again["message"]
    assert sh(place.repo, "rev-parse", "main") == base and place.branches() == ["main"]


def stays(session: Session, *words: str) -> None:
    """Nothing went to the base, and the session's branch is there with all of its work."""
    place, base = session.place, sh(session.place.repo, "rev-parse", "main")
    answer = session.merge()
    assert (answer is None or answer["merged"] is False) and all(word in session.said for word in words), session.said
    assert "are already on" not in session.said
    assert sh(place.repo, "rev-parse", session.branch) == sh(session.ws, "rev-parse", "HEAD")
    assert sh(place.repo, "rev-parse", "main") == base


@KIND
@pytest.mark.parametrize("reverted", [False, True])
def test_merging_again_after_the_base_changed_the_same_lines(tmp_path, bare, reverted):
    """Git can't tell whether the work is still in there, so it is a conflict like any other."""
    place = Place(tmp_path, bare)
    first = place.session({"README": "one\n", "more.txt": "more\n"})
    own = first.merge()["commit"]
    if reverted:
        place.session({"README": "start\n", "more.txt": ""}).merge()
    place.session({"README": "two\n"}).merge()
    stays(first, "merge conflicts in 'README'", f"was merged before as {own[:10]}")
    assert sh(place.repo, "show", "main:README") == "two"


@KIND
@pytest.mark.parametrize("how", ["the session took it back", "main took it back"])
def test_a_merge_that_adds_nothing_keeps_the_branch(tmp_path, bare, how):
    place = Place(tmp_path, bare)
    session = place.session()
    own = session.merge()["commit"]
    if how == "the session took it back":
        (session.ws / "s001.txt").unlink()
    else:
        sh(session.ws, "pull", "-q", "--no-rebase", str(place.repo), "main")
        clone = tmp_path / "clone"
        subprocess.run(["git", "clone", "-q", str(place.repo), str(clone)], check=True)
        sh(clone, "-c", "user.name=t", "-c", "user.email=t@t.example", "revert", "--no-edit", own)
        if bare:
            sh(clone, "push", "-q", "origin", "main")
        else:
            sh(place.repo, "pull", "-q", str(clone), "main")
    stays(session, "nothing was added to main", "the branch agent/s001 stays")


@KIND
def test_a_branch_that_is_gone_already_needs_no_note(tmp_path, monkeypatch, bare):
    gone: list = []

    def meanwhile(place: Place) -> None:
        if gone or sh(place.repo, "show", "main:s001.txt", check=False):
            gone.append(sh(place.repo, "update-ref", "-d", "refs/heads/agent/s001"))

    def after(_place: Place, session: Session, _step: int) -> None:
        assert session.result and "not deleted" not in session.said
        gone.clear()
    at_every_step(monkeypatch, tmp_path, bare, meanwhile, after)


def take_main_in(session: Session) -> None:
    projects.snapshot(session.ws, "work")
    sh(session.ws, "pull", "-q", "--no-rebase", str(session.place.repo), "main")


def on_main(place: Place, *args: str) -> None:
    """A person's git changes the base branch."""
    clone = place.root / "clone"
    shutil.rmtree(clone, ignore_errors=True)
    subprocess.run(["git", "clone", "-q", str(place.repo), str(clone)], check=True)
    sh(clone, "-c", "user.name=t", "-c", "user.email=t@t.example", *args)
    if sh(place.repo, "rev-parse", "--is-bare-repository") == "true":
        sh(clone, "push", "-q", "origin", "main")
    else:
        sh(place.repo, "pull", "-q", str(clone), "main")


def add(session: Session, name: str) -> None:
    (session.ws / name).write_text(f"{name}\n")


def cannot_tell(names: str, branch: str = "agent/s001") -> str:
    return f". The branch {branch} stays: git can't tell whether main has all that is in it" + (f"; look at {names}" if names else "")


@KIND
def test_one_of_two_merges_that_was_reverted(tmp_path, bare):
    """The last merge is exactly what came after the session took main in, and not all that the session did."""
    place = Place(tmp_path, bare)
    session = place.session({"x": "x\n"})
    own = session.merge()["commit"]
    take_main_in(session)
    add(session, "y")
    assert session.merge()["merged"]
    on_main(place, "revert", "--no-edit", own)
    for _ in range(2):
        stays(session, "nothing was added to main", "the branch agent/s001 stays")


OLD_GIT = pytest.mark.parametrize("old_git", [False, True], ids=["git", "old git"])


def without_merge_tree(monkeypatch, old_git: bool) -> None:
    if old_git:         # before 2.38, `merge-tree` knows no --write-tree
        real = projects.git
        monkeypatch.setattr(projects, "git", lambda repo, *args, **kwargs: (
            projects.GitResult(129, "", "usage: git merge-tree") if args[0] == "merge-tree" else real(repo, *args, **kwargs)))


@KIND
@OLD_GIT
def test_a_merge_after_an_earlier_one_was_reverted(tmp_path, monkeypatch, bare, old_git):
    """What is new gets there. What was reverted doesn't, and the branch has it still."""
    without_merge_tree(monkeypatch, old_git)
    place = Place(tmp_path, bare)
    session = place.session({"x": "x\n"})
    own = session.merge()["commit"]
    take_main_in(session)
    on_main(place, "revert", "--no-edit", own)
    add(session, "y")
    done = session.merge()
    assert done["merged"] and session.said.endswith(cannot_tell("'x'"))
    assert sh(place.repo, "ls-tree", "--name-only", "main").split() == ["README", "theirs.txt", "y"]
    assert sh(place.repo, "show", "agent/s001:x") == "x"


@KIND
def test_work_that_a_person_merged_and_reverted(tmp_path, bare):
    place = Place(tmp_path, bare)
    session = place.session({"x": "x\n"})
    projects.snapshot(session.ws, "work")
    projects.publish_local(place.project, session.ws, session.branch)
    on_main(place, "merge", "-q", "--ff-only", "origin/agent/s001")
    on_main(place, "revert", "--no-edit", "HEAD")
    stays(session, "no commits beyond the base", cannot_tell("'x'"))


@KIND
def test_what_a_session_took_back_and_merged_again(tmp_path, bare):
    place = Place(tmp_path, bare)
    session = place.session({"n": "n\n"})
    assert session.merge()
    (session.ws / "n").unlink()
    add(session, "o")
    assert session.merge()["merged"] and place.branches() == ["main"]
    stays(session, "nothing was added to main")
    assert sh(place.repo, "show", "main:n") == "n"


@KIND
def test_a_file_that_somebody_changed_after_the_merge(tmp_path, bare):
    """All of the session's lines are on main still, but its file isn't there as it left it: the branch stays."""
    place = Place(tmp_path, bare)
    lines = "".join(f"{i}\n" for i in range(9))
    assert place.session({"x": lines}).merge()
    session = place.session({"x": f"mine\n{lines}"})
    assert session.merge()
    other = place.session()
    with (other.ws / "x").open("a") as file:
        file.write("more\n")
    assert other.merge()
    stays(session, "nothing was added to main")


@KIND
def test_others_who_change_main_meanwhile_keep_no_branch(tmp_path, bare):
    place = Place(tmp_path, bare)
    lines = [f"{i}\n" for i in range(20)]
    assert place.session({"x": "".join(lines)}).merge()
    session = place.session({"x": "".join(["mine\n", *lines[1:]])})
    assert place.session({"x": "".join([*lines[:-1], "theirs\n"])}).merge()
    take_main_in(session)
    assert place.session({"x": "".join([*lines[:10], "more\n", *lines[11:-1], "theirs\n"]), "README": "new\n"}).merge()
    add(session, "y")
    assert session.merge()["merged"] and place.branches() == ["main"]


@KIND
@pytest.mark.parametrize("works", [True, False], ids=["", "a session without work"])
def test_a_changelog_that_others_changed_twice(tmp_path, bare, works):
    """Nobody reverted anything, so the answer doesn't say so."""
    place = Place(tmp_path, bare)
    session = place.session()
    if not works:
        (session.ws / "s001.txt").unlink()
    for text in ("one\nstart\n", "two\none\nstart\n"):
        if text.startswith("two"):
            take_main_in(session)
        assert place.session({"README": text}).merge()["merged"]
    if works:
        assert session.merge()["merged"] and session.said.startswith("squash-merged into main")
    else:
        stays(session, "nothing to merge")
    assert session.said.endswith(cannot_tell("'README'")) and session.branch in place.branches()
    if works:
        assert session.merge() and "already squash-merged" in session.said and session.said.endswith(cannot_tell("'README'"))


@KIND
@pytest.mark.parametrize("what", ["a file as at the start", "a new file of others", "one line of two"])
def test_a_reverted_merge_that_had_put_something_back(tmp_path, bare, what):
    """Compared with the session's start, it did nothing there."""
    place = Place(tmp_path, bare)
    lines = [f"{i}\n" for i in range(20)]
    assert place.session({"notes": "".join(lines)}).merge()
    session = place.session()
    (session.ws / "s002.txt").unlink()
    name = "new" if what == "a new file of others" else "notes"
    theirs = "new\n" if name == "new" else "".join(["theirs\n", *lines[1:]])
    if what == "one line of two":
        (session.ws / name).write_text("".join([*lines[:-1], "mine\n"]))
        assert session.merge()["merged"]
        take_main_in(session)
        theirs = theirs.replace("19\n", "mine\n")
    assert place.session({name: theirs}).merge()["merged"]
    take_main_in(session)
    if name == "new":
        (session.ws / name).unlink()
    else:
        (session.ws / name).write_text((session.ws / name).read_text().replace("theirs\n", "0\n"))
    own = session.merge()["commit"]
    take_main_in(session)
    on_main(place, "revert", "--no-edit", own)
    add(session, "y")
    assert session.merge()["merged"] and session.said.endswith(cannot_tell(f"'{name}'", session.branch)), session.said
    assert session.branch in place.branches()


@KIND
def test_what_a_session_changed_itself_after_a_merge_keeps_no_branch(tmp_path, bare):
    place = Place(tmp_path, bare)
    session = place.session({"x": "one\n", "z": "z\n"})
    assert session.merge()
    take_main_in(session)
    (session.ws / "x").write_text("two\n")
    (session.ws / "z").unlink()
    assert session.merge()["merged"] and place.branches() == ["main"]


@KIND
def test_a_session_whose_start_is_not_known_keeps_its_branch(tmp_path, bare):
    place = Place(tmp_path, bare)
    session = place.session()
    session.start = ""
    assert session.merge()["merged"]
    assert session.said.endswith(cannot_tell(""))
    stays(session, "nothing was added to main")


def test_a_branch_whose_commit_is_not_known_is_not_merged(tmp_path):
    place = Place(tmp_path)
    session = place.session()
    projects.publish_local(place.project, session.ws, session.branch)
    with pytest.raises(projects.Refusal, match="nothing was merged"):
        projects._merge_saved(place.repo, session.sid, session.branch, "main", "Work", "", session.start)
    assert session.branch in place.branches()


def test_work_that_was_taken_back_is_merged_again(tmp_path):
    place = Place(tmp_path)
    session = place.session()
    own = session.merge()["commit"]
    sh(place.repo, "revert", "--no-edit", own)
    assert session.merge()["commit"] != own and session.check()


@KIND
def test_changes_that_are_on_the_base_by_other_means(tmp_path, bare):
    place = Place(tmp_path, bare)
    session, twin = place.session({"same.txt": "same\n"}), place.session({"same.txt": "same\n"})
    other = twin.merge()["commit"]
    done = session.merge()
    assert done["merged"] is False and other[:10] not in done["message"]
    stays(session, "nothing was added to main")


@KIND
def test_a_conflict_names_the_files_and_changes_nothing(tmp_path, bare):
    place = Place(tmp_path, bare)
    first, second = place.session({"README": "one\n"}), place.session({"README": "two\n"})
    assert first.merge()
    base = sh(place.repo, "rev-parse", "main")
    assert second.merge() is None and second.said.startswith("merge conflicts in 'README'. Ask the agent to merge")
    second.check()
    assert sh(place.repo, "rev-parse", "main") == base
    assert bare or sh(place.repo, "status", "--short") == ""


@KIND
def test_a_conflict_that_names_no_file_is_refused(tmp_path, bare):
    place = Place(tmp_path, bare)
    start = place.session({f"dir-{i}": f"{i}\n" * 9 for i in range(4)})
    (start.ws / "dir").mkdir()
    for i in range(4):
        (start.ws / f"dir-{i}").rename(start.ws / "dir" / str(i))
    assert start.merge()
    session, split = place.session(), place.session()
    (session.ws / "dir" / "new").write_text("new\n")
    for i in range(4):          # half of the folder goes to one place, half to another: where does the new file belong?
        (split.ws / f"part{i % 2}").mkdir(exist_ok=True)
        (split.ws / "dir" / str(i)).rename(split.ws / f"part{i % 2}" / str(i))
    assert split.merge()
    stays(session, "")
    assert session.result is None and (bare or "merge conflict" in session.said)
    assert bare or sh(place.repo, "status", "--short") == ""


@KIND
@pytest.mark.parametrize("since", ["before", "after"])
def test_a_tag_with_the_name_of_the_base_branch(tmp_path, bare, since):
    place = Place(tmp_path, bare)
    if since == "before":
        sh(place.repo, "tag", "main")
    session = place.session()
    if since == "after":
        sh(place.repo, "tag", "main")
    assert session.merge(), session.said
    assert sh(place.repo, "show", "refs/heads/main:s001.txt") == "s001"
    assert session.branch not in place.branches()
    assert bare or sh(place.repo, "status", "--short") == ""


@KIND
@OLD_GIT
def test_the_projects_attributes_count(tmp_path, monkeypatch, bare, old_git):
    without_merge_tree(monkeypatch, old_git)
    place = Place(tmp_path, bare)
    place.session({".gitattributes": "list merge=union\n", "list": "start\n"}).merge()
    first, second = place.session({"list": "start\none\n"}), place.session({"list": "start\ntwo\n"})
    assert first.merge() and second.merge()
    assert sorted(sh(place.repo, "show", "main:list").split()) == ["one", "start", "two"]
    assert bare or sh(place.repo, "status", "--short") == ""
    assert len(sh(place.repo, "worktree", "list").splitlines()) == 1


def test_a_hook_that_runs_after_a_commit_still_runs(tmp_path):
    place = Place(tmp_path)
    hook = place.repo / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ngit log -1 --format=%s > ../hook-saw\n")
    hook.chmod(0o755)
    session = place.session()
    assert session.merge() and session.check()
    assert (tmp_path / "hook-saw").read_text() == "Work of s001\n"


def test_a_hook_holds_up_no_other_merge_and_cannot_undo_one(tmp_path, monkeypatch):
    """It runs once the merge is done and the lock is free, so the base may have gone on by then."""
    place = Place(tmp_path)
    first, second, real = place.session(), place.session(), projects.git

    def git(repo, *args, **kwargs):
        if args[:2] == ("hook", "run"):
            monkeypatch.setattr(projects, "git", real)
            assert first.branch not in place.branches()
            thread = threading.Thread(target=second.merge)
            thread.start()
            thread.join(30)
            assert not thread.is_alive() and second.check()
            raise subprocess.TimeoutExpired("git", 600)
        return real(repo, *args, **kwargs)
    monkeypatch.setattr(projects, "git", git)
    assert first.merge() and first.check() and set(first.result) == {"merged", "commit", "message"}


def test_a_commit_that_cannot_be_signed_is_not_made(tmp_path):
    place = Place(tmp_path)
    session, before = place.session(), sh(place.repo, "rev-parse", "main")
    sh(place.repo, "config", "commit.gpgsign", "true")
    sh(place.repo, "config", "gpg.program", "false")
    assert session.merge() is None
    session.check()
    assert sh(place.repo, "rev-parse", "main") == before and sh(place.repo, "status", "--short") == ""


# The lock -----------------------------------------------------------------------------------------------------
def names_of(place: Place, how: str) -> Path:
    other = place.root / "other"
    if how == "a link":
        other.symlink_to(place.repo, target_is_directory=True)
    elif how == "a linked worktree":
        sh(place.repo, "worktree", "add", "-q", "-b", "side", str(other))
    else:
        return place.repo / ".git"
    return other


@contextlib.contextmanager
def held_by_another_call(path: Path):
    ready, go = threading.Event(), threading.Event()

    def hold() -> None:
        with projects.hold_repository(path):
            ready.set()
            go.wait(30)
    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(10)
    try:
        yield
    finally:
        go.set()
        thread.join(10)


def waits_for_it(path: Path, act) -> None:
    done = threading.Event()
    thread = threading.Thread(target=lambda: (act(), done.set()))
    with held_by_another_call(path):
        thread.start()
        assert not done.wait(0.4)
    thread.join(30)
    assert done.is_set()


@pytest.mark.parametrize("how", ["a link", "a linked worktree", "its git folder"])
def test_every_path_to_one_repository_has_the_same_lock(tmp_path, how):
    place = Place(tmp_path / "one")
    session = place.session()
    waits_for_it(names_of(place, how), session.merge)
    assert session.check()
    other = Place(tmp_path / "two").session()
    with held_by_another_call(place.repo):      # another repository's merge doesn't wait
        assert other.merge() and other.check()


def test_saving_and_deleting_a_branch_wait_too(tmp_path):
    place = Place(tmp_path)
    session = place.session()
    projects.snapshot(session.ws, "work")
    waits_for_it(place.repo, lambda: projects.publish_local(place.project, session.ws, session.branch))
    assert session.branch in place.branches()
    waits_for_it(place.repo, lambda: projects.discard(place.project, session.branch))
    assert place.branches() == ["main"]


def test_a_merge_and_a_save_stop_waiting_and_an_erase_does_not(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "REPOSITORY_WAIT", 0.05)
    place = Place(tmp_path)
    session, busy = place.session(), "another call is working in the project's repository. Try again in a minute"
    projects.snapshot(session.ws, "work")
    with held_by_another_call(place.repo):
        assert session.merge() is None and session.said == busy
        with pytest.raises(projects.Refusal, match=busy):
            projects.publish_local(place.project, session.ws, session.branch)
    projects.publish_local(place.project, session.ws, session.branch)
    waits_for_it(place.repo, lambda: projects.discard(place.project, session.branch))
    assert place.branches() == ["main"]


@KIND
def test_a_session_that_starts_at_any_step_gets_a_whole_copy(tmp_path, monkeypatch, bare):
    def meanwhile(place: Place) -> None:
        copy = place.root / "copy"
        made = projects.prepare(place.project, copy, "new")
        assert made["base_commit"] in sh(place.repo, "rev-list", "main").split()
        assert sh(copy, "status", "--short") == "" and sh(copy, "fsck", "--connectivity-only", "--no-dangling") == ""
    at_every_step(monkeypatch, tmp_path, bare, meanwhile, lambda _place, session, _step: session.check())


# Through the API ----------------------------------------------------------------------------------------------
def test_the_session_keeps_the_commit_of_its_own_merge(tmp_path):
    steps = [step for name in "ab" for step in (
        Completion(tool_calls=[call("write_file", 0, path=f"{name}.txt", content="x\n")]), Completion(content="done"))]
    client, m, _ = make_client(tmp_path, steps)
    m.cfg.projects["proj"] = Project(name="proj", repo=str(make_repo(tmp_path / "src")))
    with client:
        ids = []
        for name in "ab":
            sid = client.post("/sessions", json={"prompt": name, "project": "proj"}).json()["id"]
            wait_for(lambda sid=sid: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
            (Path(m.db.sessions.get_session(sid)["workspace"]) / f"only-{name}").write_text("x\n")
            ids.append(sid)

        def merge(sid: str) -> tuple[str, str]:
            answer = client.post(f"/sessions/{sid}/review/merge").json()
            return answer["review"], answer["review_detail"]
        first, second, again = merge(ids[0]), merge(ids[1]), merge(ids[0])
        [own, theirs, now] = [re.findall(r"as ([0-9a-f]{10})", detail) for _, detail in (first, second, again)]
        assert [state for state, _ in (first, second, again)] == ["merged"] * 3
        assert own == now != theirs and "already" in again[1]


def test_calls_that_wait_for_a_repository_hold_no_thread(tmp_path, monkeypatch):
    """Everything else that the Server does needs these threads, of which there are few here."""
    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 1, raising=False)      # five threads
    monkeypatch.setattr(projects, "REPOSITORY_WAIT", 20.0)
    count = 9
    client, m, _ = make_client(tmp_path, [Completion(tool_calls=[call("write_file", 0, path="same.txt", content="x\n")]),
                                          Completion(content="done")])
    source = make_repo(tmp_path / "src")
    m.cfg.projects["proj"] = Project(name="proj", repo=str(source))
    with client:
        ids = [client.post("/sessions", json={"prompt": str(i), "project": "proj"}).json()["id"] for i in range(count)]
        for sid in ids:
            wait_for(lambda sid=sid: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        answers: list = []

        def review(sid: str, action: str) -> None:
            answers.append(client.post(f"/sessions/{sid}/review/{action}").status_code)
        threads = [threading.Thread(target=review, args=(sid, "merge" if i == 0 else "discard")) for i, sid in enumerate(ids)]
        with held_by_another_call(source):
            for thread in threads:
                thread.start()
            time.sleep(1.5)                     # all of them have come to the lock
            said: list = []
            asking = threading.Thread(target=lambda: said.append(client.get("/metrics").status_code))
            asking.start()
            asking.join(scaled(5))
            seen = list(said), list(answers)
        for thread in (*threads, asking):
            thread.join(60)
        assert seen == ([200], [])
        assert answers == [200] * count


def test_a_merge_gives_up_and_a_stopped_call_stops_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "REPOSITORY_WAIT", 0.2)
    place = Place(tmp_path)
    session, made = place.session(), []

    async def body() -> None:
        with pytest.raises(projects.RepositoryBusy, match="another call is working"):
            await when_repository_is_free(projects.discard, place.project, session.branch, wait=projects.REPOSITORY_WAIT)
        waiting = asyncio.create_task(when_repository_is_free(
            lambda: (projects.discard(place.project, session.branch), made.append(1)), wait=None))
        await asyncio.sleep(0.5)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    with held_by_another_call(place.repo):
        asyncio.run(asyncio.wait_for(body(), 30))
    assert made == []
