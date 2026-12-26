"""What one host call takes from a workspace's objects folder: each file once, up to a number of bytes and of names, and
also what the workspace keeps in another of its folders. And forks, which get their commits by a push."""

from __future__ import annotations

import asyncio
import contextvars
import errno
import os
import subprocess
from pathlib import Path

import pytest
from host_git import needs_host_git
from test_checkpoints import two_edits
from test_daemon import Script, call
from test_phase3 import finished, project_cfg
from test_phase4 import executor
from test_workspace_objects import (SID, TEXT, Steps, committed, name_it, nothing_from_there, plain_git,  # noqa: F401
                                    prepared, repository, sh)

import harness_runner
from harness import projects
from harness.llm import Completion
from harness.manager import HarnessError, Manager

pytestmark = needs_host_git
KB = 1024


# ---------------------------------------------------------------- files that can't be linked

def without_links(monkeypatch, names: int | None = 0) -> None:
    """The workspace's files can't get another name. A copy of the host's can have `names` more, or any number."""
    real, made = os.link, {}

    def link(src, dst, **kwargs):
        if kwargs.get("src_dir_fd") is not None:
            raise OSError(errno.EMLINK, os.strerror(errno.EMLINK))
        made[src] = made.get(src, 0) + 1
        if names is not None and made[src] > names:
            raise OSError(errno.EMLINK, os.strerror(errno.EMLINK))
        return real(src, dst, **kwargs)
    monkeypatch.setattr(os, "link", link)


def copies_of(monkeypatch, wanted: set[str]) -> list[str]:
    real, copied = projects._copy_file, []

    def copy(source, name, *args):
        if name in wanted:
            copied.append(name)
        return real(source, name, *args)
    monkeypatch.setattr(projects, "_copy_file", copy)
    return copied


def many_names(objects: Path, count: int, size: int = 60 * KB, folder: str = "ab") -> set[str]:
    """One file in `objects` with `count` names, each like an object's."""
    (objects / folder).mkdir(exist_ok=True)
    names = [f"{number:038x}" for number in range(count)]
    (objects / folder / names[0]).write_bytes(os.urandom(size))
    for name in names[1:]:
        os.link(objects / folder / names[0], objects / folder / name)
    return set(names)


@pytest.mark.parametrize("names, copies", [(None, 1), (9, 5), (0, 50)])
def test_a_file_with_many_names_is_copied_once(tmp_path, monkeypatch, names, copies):
    """And again when the copy can have no more names."""
    case = prepared(tmp_path / "case")
    wanted = many_names(case.objects, 50)
    without_links(monkeypatch, names)
    copied = copies_of(monkeypatch, wanted)
    assert "?? new" in projects.git(case.ws, "status", "--porcelain", read_only=True).out
    assert len(copied) == copies


def test_a_large_file_with_many_names_is_held_open_once(tmp_path, monkeypatch):
    if not projects._BY_HANDLE:
        pytest.skip("Linux only")
    case = prepared(tmp_path / "case")
    wanted = many_names(case.objects, 50, projects._HELD_FROM)
    without_links(monkeypatch)
    copied, held = copies_of(monkeypatch, wanted), []
    real = projects._HeldFiles.keep
    monkeypatch.setattr(projects._HeldFiles, "keep", lambda self, *args: held.append(args) or real(self, *args))
    projects.git(case.ws, "status", "--porcelain", read_only=True)
    assert copied == [] and len(held) == 1 and projects._FILES.in_all() == 0


def test_what_a_call_copies_has_a_limit(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    without_links(monkeypatch)
    monkeypatch.setattr(projects, "_COPIED", 200 * KB, raising=False)
    assert projects.git(case.ws, "rev-parse", "HEAD", read_only=True).code == 0
    for number in range(4):
        many_names(case.objects, 1, folder=f"a{number}")
    with pytest.raises(projects.GitError, match="git gc"):
        projects.git(case.ws, "rev-parse", "HEAD", read_only=True)
    assert projects._BYTES.in_all() == 0 and not list(case.root.glob("harness-*"))


def test_calls_at_the_same_time_have_a_limit_together(tmp_path, monkeypatch):
    one, two = prepared(tmp_path / "one"), prepared(tmp_path / "two")
    for case in (one, two):
        many_names(case.objects, 1)
    without_links(monkeypatch)
    monkeypatch.setattr(projects, "_COPIED_IN_ALL", 330 * KB, raising=False)
    with projects.shared_reads():
        projects.git(one.ws, "rev-parse", "HEAD", read_only=True)
        with pytest.raises(projects.GitError, match="try again") as error:
            contextvars.Context().run(projects.git, two.ws, "rev-parse", "HEAD", read_only=True)     # another call
        assert error.value.status == 503
    assert projects._BYTES.in_all() == 0
    assert projects.git(two.ws, "rev-parse", "HEAD", read_only=True).code == 0


def test_repositories_that_are_read_together_have_one_limit(tmp_path, monkeypatch):
    """The Changes view of a workspace with several of them, all with names of the same file."""
    ws = tmp_path / "ws"
    inner = [repository(ws / f"r{number}", {"f": "1\n"}) for number in range(3)]
    names = many_names(inner[0] / ".git" / "objects", 20)
    for repo in inner[1:]:
        (repo / ".git" / "objects" / "ab").mkdir(exist_ok=True)
        for name in names:
            os.link(inner[0] / ".git" / "objects" / "ab" / name, repo / ".git" / "objects" / "ab" / name)
    without_links(monkeypatch, None)
    copied = copies_of(monkeypatch, names)
    with projects.shared_reads():
        for repo in inner:
            projects.git(repo, "rev-parse", "HEAD", read_only=True)
    assert len(copied) == 1
    monkeypatch.setattr(projects, "_NAMES", 70, raising=False)
    projects.git(inner[0], "rev-parse", "HEAD", read_only=True)
    with pytest.raises(projects.GitError, match="git gc"), projects.shared_reads():
        for repo in inner:
            projects.git(repo, "rev-parse", "HEAD", read_only=True)


# ---------------------------------------------------------------- the number of names

def fill(case, where: str) -> None:
    folder = case.objects / {"objects": "ab", "other files": "ab", "folders": "", "packs": "pack"}[where]
    folder.mkdir(exist_ok=True)
    for number in range(300):
        name = {"objects": f"{number:038x}", "packs": f"pack-{number:040x}.pack"}.get(where, f"other{number}")
        (folder / name).mkdir() if where == "folders" else (folder / name).touch()


@pytest.mark.parametrize("where", ["objects", "other files", "folders", "packs"])
def test_the_names_that_a_call_reads_have_a_limit(tmp_path, monkeypatch, where):
    case = prepared(tmp_path / "case")
    monkeypatch.setattr(projects, "_NAMES", 200, raising=False)
    assert projects.git(case.ws, "rev-parse", "HEAD", read_only=True).code == 0
    fill(case, where)
    with pytest.raises(projects.GitError, match="more than 200.*git gc"):
        projects.git(case.ws, "rev-parse", "HEAD", read_only=True)
    assert not list(case.root.glob("harness-*"))


def test_a_real_workspace_is_far_below_the_limits():
    assert projects._NAMES >= 2 * 50_000            # objects in files of their own
    assert projects._COPIED >= 100_000 * 40 * KB    # each of them copied
    assert projects._COPIED_IN_ALL >= 4 * projects._COPIED     # what one session can get


def test_a_workspace_over_a_limit_says_so_until_git_gc(tmp_path, monkeypatch):
    """In the view, the scan, a merge and a cleanup. The next run starts all the same, so the agent can do it."""
    source = repository(tmp_path / "source", {"f": "1\n"})

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        junk = ws / ".git" / "objects" / "ab"
        junk.mkdir(exist_ok=True)
        for number in range(3000):
            (junk / f"other{number}").touch()
        monkeypatch.setattr(projects, "_NAMES", 2000, raising=False)
        for read in (lambda: m.changes(sid), lambda: m.review(sid, "merge")):
            with pytest.raises((HarnessError, projects.GitError), match="git gc"):
                await read()
        assert "git gc" in m.maintenance.unsaved_work(m.db.sessions.get_session(sid))
        m.db.sessions.patch_run(sid, origin_refreshed=False)
        await m.runner._prepare_repo(m.db.sessions.get_session(sid))
        said = [event["data"]["message"] for event in m.db.sessions.events(sid) if event["type"] == "error"]
        assert [text for text in said if "could not refresh origin" in text and "git gc" in text], said
        assert (await m.review(sid, "discard"))["review"] == "discarded" and not ws.exists()
        await m.stop()
    asyncio.run(body())


# ---------------------------------------------------------------- objects in another folder of the workspace

def test_a_clone_that_borrows_from_its_own_workspace(tmp_path):
    case = prepared(tmp_path / "case")
    sh(case.ws, "clone", "-q", "--shared", ".", "inner")
    inner = case.ws / "inner"
    lent = inner / ".git" / "objects" / "info" / "alternates"
    lent.write_text("../../../.git/objects\n", encoding="utf-8")
    committed(inner, {"mine": "1\n"})
    with projects.session_workspace(case.ws):
        assert projects.git(inner, "status", "--porcelain", read_only=True, within=case.ws).out == ""
        assert projects.git(inner, "show", "HEAD:f", read_only=True, within=case.ws).out == "1\n"


def test_objects_that_were_moved_inside_the_workspace(tmp_path):
    case = prepared(tmp_path / "case")
    os.rename(case.objects, case.ws / ".git" / "kept")
    (case.objects / "info").mkdir(parents=True)
    name_it(case, "../kept")
    assert projects.git(case.ws, "show", "HEAD:f", read_only=True).out == "1\n"
    assert projects.snapshot(case.ws, "work") is True
    assert sh(case.ws, "show", "HEAD:new") == "new"


@pytest.mark.parametrize("way", ["a link", "a link on the way", "a folder that names another", "back out"])
def test_a_folder_that_leads_out_of_the_workspace(tmp_path, way):
    case = prepared(tmp_path / "case")
    if way == "a link":
        (case.ws / "lent").symlink_to(case.theirs)
        name_it(case, "../../lent")
    elif way == "a link on the way":
        (case.ws / "lent").symlink_to(case.other)
        name_it(case, "../../lent/.git/objects")
    elif way == "a folder that names another":
        (case.ws / "lent" / "info").mkdir(parents=True)
        (case.ws / "lent" / "info" / "alternates").write_text(f"{case.theirs}\n", encoding="utf-8")
        name_it(case, "../../lent")
    else:
        name_it(case, "../../../other/.git/objects")
    assert sh(case.ws, "show", f"{case.commit}:s") == TEXT
    said = projects.git(case.ws, "show", f"{case.commit}:s", read_only=True, check=False)
    assert said.code != 0
    nothing_from_there(case, said.text)


@pytest.mark.parametrize("what", ["the folder", "a folder in it"])
def test_a_folder_that_becomes_a_link_at_any_step(tmp_path, what):
    def lending(root: Path):
        case = prepared(root)
        lent = case.ws / ".git" / "lent" / "objects"
        lent.parent.mkdir()
        sh(case.root, "clone", "-q", "--bare", "source", "bare")
        os.rename(case.root / "bare" / "objects", lent)
        first = sh(case.source, "rev-parse", "HEAD")
        for sha in case.ids:        # so that each folder of theirs is there to be swapped
            (lent / sha[:2]).mkdir(exist_ok=True)
        name_it(case, "../lent/objects")
        return case, lent, first

    def swap(case, lent: Path) -> None:
        if what == "the folder":
            os.rename(lent, case.root / "held")
            lent.symlink_to(case.theirs)
            return
        for name in {sha[:2] for sha in case.ids}:
            os.rename(lent / name, case.root / f"held-{name}")
            (lent / name).symlink_to(case.theirs / name)

    def show(case) -> str:
        return projects.git(case.ws, "show", f"{case.commit}:s", read_only=True, check=False).text
    case, lent, first = lending(tmp_path / "whole")
    with pytest.MonkeyPatch.context() as patch:
        steps = Steps(patch, 0, None)
        assert projects.git(case.ws, "cat-file", "-t", first, read_only=True).out == "commit\n"
    assert steps.count > 10
    for at in range(1, steps.count + 1):
        case, lent, _ = lending(tmp_path / str(at))
        with pytest.MonkeyPatch.context() as patch:
            Steps(patch, at, lambda case=case, lent=lent: swap(case, lent))
            nothing_from_there(case, show(case))
        assert TEXT in sh(case.ws, "show", f"{case.commit}:s")


# ---------------------------------------------------------------- forks

def hooks_that_note(root: Path, kind: str, monkeypatch) -> Path:
    """The owner's own git settings, with hooks for every repository, or with a template that has some."""
    ran, folder = root / "ran", root / ("hooks" if kind == "core.hooksPath" else "template/hooks")
    folder.mkdir(parents=True)
    for name in ("pre-receive", "update", "post-receive", "post-update", "reference-transaction", "pre-push",
                 "post-checkout", "proc-receive", "push-to-checkout"):
        (folder / name).write_text(f'#!/bin/sh\necho {name} >> "{ran}"\ncat > /dev/null\n', encoding="utf-8")
        (folder / name).chmod(0o755)
    config = root / "gitconfig"
    value = folder if kind == "core.hooksPath" else folder.parent
    subprocess.run(["git", "config", "--file", str(config), kind, str(value)], check=True)
    subprocess.run(["git", "config", "--file", str(config), "push.followTags", "true"], check=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    return ran


@pytest.mark.parametrize("kind", ["core.hooksPath", "init.templateDir"])
def test_a_fork_runs_no_hooks(tmp_path, monkeypatch, kind):
    from harness.checkpointer import Checkpointer
    case = prepared(tmp_path / "case")
    sh(case.ws, "tag", "-a", "-m", "t", "tagged")
    ran = hooks_that_note(tmp_path, kind, monkeypatch)
    repository(tmp_path / "try", {"f": "1\n"})
    assert ran.exists()         # git goes by these settings
    ran.unlink()
    head = projects.git(case.ws, "rev-parse", "HEAD", read_only=True).out.strip()
    Checkpointer._fork_clone({"workspace": str(case.ws)}, {"head": head}, "fedcba9876", case.root / "fork")
    assert not ran.exists() and not (case.root / "fork" / ".git" / "hooks").exists()
    assert sh(case.root / "fork", "for-each-ref", "--format=%(refname)") == "refs/heads/agent/fedcba9876"


def test_a_session_with_a_shallow_source_can_be_forked(tmp_path):
    full = committed(repository(tmp_path / "full", {"app.py": "VALUE = 1\n"}), {"g": "1\n"})
    source = tmp_path / "source"
    sh(tmp_path, "clone", "-q", "--depth", "1", f"file://{full}", str(source))

    async def body():
        steps = [Completion(tool_calls=[call("write_file", 0, path="app.py", content="VALUE = 2\n")]),
                 Completion(content="done")]
        m = Manager(project_cfg(tmp_path, str(source)), chat=Script(steps))
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        assert (Path(s["workspace"]) / ".git" / "shallow").exists()
        fork = await finished(m, (await m.fork(s["id"], 1, "go on"))["id"])
        assert fork["status"] == "done", fork["stop_reason"]
        ws = Path(fork["workspace"])
        assert sh(ws, "fsck") == "" and sh(ws, "rev-list", "--count", "HEAD") == "2"
        assert (ws / ".git" / "shallow").read_text() == (source / ".git" / "shallow").read_text()
        (ws / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        assert "+VALUE = 3" in (await m.changes(fork["id"]))["repos"][0]["diff"]
        assert (await m.review(fork["id"], "merge"))["review"] == "merged"
        assert (source / "app.py").read_text(encoding="utf-8") == "VALUE = 3\n"
        await m.stop()
    asyncio.run(body())


# ---------------------------------------------------------------- a project that names another repository by now

def test_a_session_borrows_from_the_source_it_was_cloned_from(tmp_path):
    """The record of the clone says which one that was."""
    from harness.runner import remote_source
    lender = repository(tmp_path / "lender", {"f": "1\n"})
    for name in ("first", "second"):
        sh(tmp_path, "clone", "-q", "--shared", str(lender), name)

    async def body():
        m = Manager(project_cfg(tmp_path, str(tmp_path / "first")), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        found = m.runner.session_workspace(Path(s["workspace"]))
        assert found is not None and len(found.borrows()) == 1
        assert remote_source(m.db, s, m.cfg.projects["proj"]) == {"repo": str(tmp_path / "first"), "base_only": False}
        m.cfg.projects["proj"].repo = str(tmp_path / "second")
        assert found.borrows() == ()
        assert remote_source(m.db, s, m.cfg.projects["proj"]) == {"repo": str(tmp_path / "second"), "base_only": True}
        assert remote_source(m.db, s, None) == {"repo": "", "base_only": False}
        await m.stop()
    asyncio.run(body())

    ex = executor(tmp_path, [tmp_path])     # `base_only`: a runner lets the workspace borrow nothing
    given = {"session": SID, "repo": str(tmp_path / "first"), "base_only": False}
    given |= ex.handle("r", "prepare", given)
    assert ex.handle("r", "changes", given)["repos"][0]["base"]
    other = sh(committed(tmp_path / "second", {"s": f"{TEXT}\n"}), "rev-parse", "HEAD")
    (ex.workspaces / SID / ".git" / "refs" / "heads" / given["branch"]).write_text(f"{other}\n", encoding="utf-8")
    asked = {**given, "repo": str(tmp_path / "second"), "snapshot": False}
    assert TEXT in str(ex.handle("r", "scan_input", {**asked, "base_only": False}))
    with pytest.raises(harness_runner.OpError) as error:
        ex.handle("r", "scan_input", {**asked, "base_only": True})
    assert TEXT not in str(error.value)
