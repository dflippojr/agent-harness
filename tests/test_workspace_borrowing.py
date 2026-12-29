"""A workspace that the harness cloned to borrow objects goes on borrowing from its project's source, and from there only;
and the workspace's own objects are all found, also where they can't be linked and while the agent's git packs them."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, cast

import pytest
from host_git import needs_host_git
from test_checkpoints import two_edits
from test_daemon import make_cfg
from test_phase3 import finished, project_cfg
from test_phase4 import executor
from test_workspace_objects import (SID, TEXT, Steps, committed, name_it, nothing_from_there, outcome, plain_git,  # noqa: F401
                                    prepared, repository, sh, take)

import harness_runner
from harness import projects
from harness.accounts import AccountService
from harness.config import Project
from harness.fileops import dir_size
from harness.manager import Manager
from harness.principal import OWNER_USER_ID
from harness.storage import ensure_user_dirs
from harness.tools import Workspace

pytestmark = needs_host_git


def plain_source(root: Path) -> Path:
    return repository(root / "source", {"f": "1\n"})


def borrowing_source(root: Path) -> Path:
    """A repository that has the first commit from another one, and a second of its own."""
    lender = repository(root / "lender", {"f": "1\n"})
    sh(root, "clone", "-q", "--shared", str(lender), "source")
    return committed(root / "source", {"g": "1\n"})


def relatively_borrowing_source(root: Path) -> Path:
    source = borrowing_source(root)
    (source / ".git" / "objects" / "info" / "alternates").write_text("../../../lender/.git/objects\n", encoding="utf-8")
    return source


def linked_worktree(root: Path) -> Path:
    main = repository(root / "main", {"f": "1\n"})
    sh(main, "worktree", "add", "-q", "-b", "side", "../source")
    return committed(root / "source", {"g": "1\n"})


def bare_source(root: Path) -> Path:
    repository(root / "seed", {"f": "1\n"})
    sh(root, "clone", "-q", "--bare", "seed", "source")
    return root / "source"


def source_behind_a_link(root: Path) -> Path:
    repository(root / "real", {"f": "1\n"})
    (root / "source").symlink_to(root / "real")
    return root / "source"


def oddly_named_source(root: Path) -> Path:
    return repository(root / 'a "source" \u00e4 #1', {"f": "1\n"})


SOURCES = {"a plain one": plain_source, "one that borrows": borrowing_source,
           "one that borrows by a relative path": relatively_borrowing_source, "a linked worktree": linked_worktree,
           "a bare one": bare_source, "one behind a link": source_behind_a_link, "an odd name": oddly_named_source}


def alternates(ws: Path) -> Path:
    return ws / ".git" / "objects" / "info" / "alternates"


# ---------------------------------------------------------------- the Mac Runner: clones that borrow from the source

@pytest.mark.parametrize("kind", SOURCES)
@pytest.mark.parametrize("made", ["now", "by git alone"])
def test_a_runners_clone_goes_on_borrowing(tmp_path, kind, made):
    source = SOURCES[kind](tmp_path)
    ex, ws = executor(tmp_path, [tmp_path]), tmp_path / "mac-workspaces" / SID
    given = {"session": SID, "repo": str(source), "base_only": False}
    if made == "now":
        info = ex.handle("r", "prepare", given)
    else:       # a workspace from before
        sh(tmp_path, "clone", "-q", "--shared", "--config", "core.autocrlf=false", str(source), str(ws))
        info = {"base_branch": sh(ws, "rev-parse", "--abbrev-ref", "HEAD"), "base_commit": sh(ws, "rev-parse", "HEAD"),
                "branch": f"agent/{SID}"}
        sh(ws, "checkout", "-q", "-b", info["branch"])
    assert alternates(ws).exists()
    given |= {"branch": info["branch"], "base_branch": info["base_branch"], "base_commit": info["base_commit"]}
    assert ex.handle("r", "refresh_origin", {**given, "base_branch": ""}) == ""
    (ws / "f").write_text("2\n", encoding="utf-8")
    [repo] = ex.handle("r", "changes", given)["repos"]
    assert "-1\n+2" in repo["diff"]
    saved = ex.handle("r", "save_branch", given)
    assert saved["auto_commit"] and saved["published"] and len(saved["commits"]) == 1
    assert sh(source, "show", f"{info['branch']}:f") == "2"
    scan = ex.handle("r", "scan_input", {**given, "net": True})
    assert "-1\n+2" in scan["diffs"][0]["diff"]
    assert ex.handle("r", "secret_published", {**given, "path": ".", "commit": info["base_commit"],
                                               "tips": [info["base_commit"]]}) is True
    merged = ex.handle("r", "merge", {**given, "title": "t", "expect_head": scan["head"]})
    assert merged["merged"] is True and sh(source, "show", f"{info['base_branch']}:f") == "2"
    assert sh(source, "for-each-ref", f"refs/heads/{info['branch']}") == ""     # it knows where the session began
    assert ex.handle("r", "cleanup_workspace", given) == {"removed": True} and not ws.exists()
    assert {path.name for path in ex.workspaces.iterdir()} == set()


def test_a_runners_clone_borrows_from_nowhere_else(tmp_path):
    case = prepared(tmp_path / "case")
    ex, ws = executor(tmp_path, [case.root]), tmp_path / "mac-workspaces" / SID
    given = {"session": SID, "repo": str(case.source), "base_only": False}
    info = ex.handle("r", "prepare", given)
    given |= {"branch": info["branch"], "base_commit": info["base_commit"]}
    case.ws, case.objects = ws, ws / ".git" / "objects"
    name_it(case, f"{case.source}/.git/objects\n{case.theirs}")
    (ws / ".git" / "refs" / "heads" / info["branch"]).write_text(f"{case.commit}\n", encoding="utf-8")
    assert sh(ws, "show", f"{case.commit}:s") == TEXT
    for op in ("changes", "scan_input", "save_branch", "cleanup_workspace"):
        try:
            said = json.dumps(ex.handle("r", op, given))
        except harness_runner.OpError as e:
            said = str(e)
        nothing_from_there(case, said)
    assert ws.exists()


def test_a_clone_of_the_base_branch_alone_borrows_nothing(tmp_path):
    source = plain_source(tmp_path)
    sh(source, "checkout", "-q", "-b", "side")
    side = sh(committed(source, {"s": f"{TEXT}\n"}), "rev-parse", "HEAD")
    sh(source, "checkout", "-q", "main")
    ex, ws = executor(tmp_path, [tmp_path]), tmp_path / "mac-workspaces" / SID
    given = {"session": SID, "repo": str(source), "base_branch": "main", "base_only": True}
    given |= ex.handle("r", "prepare", given)
    alternates(ws).write_text(f"{source}/.git/objects\n", encoding="utf-8")
    (ws / ".git" / "refs" / "heads" / given["branch"]).write_text(f"{side}\n", encoding="utf-8")
    for op in ("changes", "scan_input"):
        try:
            assert TEXT not in json.dumps(ex.handle("r", op, given))
        except harness_runner.OpError as e:
            assert TEXT not in str(e)
    with projects.session_workspace(ws, lambda: projects.borrowed(str(source), base_only=True)):
        assert projects.git(ws, "show", f"{side}:s", read_only=True, check=False).code != 0


def test_a_runner_says_so_when_the_server_does_not_name_the_source(tmp_path):
    ex, source = executor(tmp_path, [tmp_path]), plain_source(tmp_path)
    ex.handle("r", "prepare", {"session": SID, "repo": str(source), "base_only": False})
    for given in ({}, {"repo": str(source)}, {"repo": "", "base_only": False}):
        with pytest.raises(harness_runner.OpError, match="didn't say which repository"):
            ex.handle("r", "changes", {"session": SID, **given})
    assert ex.handle("r", "cleanup_workspace", {"session": SID, "repo": "", "base_only": False}) == {"removed": True}
    own = "abcdef0123"      # one that borrows nothing needs no source
    repository(ex.workspaces / own, {"f": "1\n"})
    assert ex.handle("r", "changes", {"session": own})["repos"][0]["files"] == []


# ---------------------------------------------------------------- the Server's own sessions

@pytest.mark.parametrize("kind", ["a plain one", "one that borrows", "a linked worktree"])
def test_a_session_from_start_to_merge(tmp_path, kind):
    """A run, the Changes view, a rewind, a fork and a merge, with another repository's objects named all the while."""
    root = tmp_path / "repos"
    root.mkdir()
    source, case = SOURCES[kind](root), prepared(tmp_path / "case")

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        assert s["status"] == "done", s["stop_reason"]
        sid, ws = s["id"], Path(s["workspace"])
        assert alternates(ws).exists() is (kind == "one that borrows")
        with alternates(ws).open("a", encoding="utf-8") as out:
            out.write(f"{case.theirs}\n")
        assert TEXT in sh(ws, "show", f"{case.commit}:s")
        view = await m.changes(sid)
        assert "+VALUE = 2" in view["repos"][0]["diff"] and view["secret_scan"]["status"] == "ok"
        assert projects.git(ws, "show", f"{case.commit}:s", read_only=True, check=False).code != 0
        await m.rewind(sid, 1)
        await m.rewind(sid, 2)
        fork = await finished(m, (await m.fork(sid, 2, "go on"))["id"])
        other = Path(fork["workspace"])
        assert not alternates(other).exists() and sh(other, "fsck", "--connectivity-only") == ""
        assert sh(other, "rev-parse", "--abbrev-ref", "HEAD") == fork["branch"]
        assert sh(other, "for-each-ref", "--format=%(refname)", "refs/heads") == f"refs/heads/{fork['branch']}"
        assert len((await m.changes(fork["id"]))["repos"][0]["commits"]) == 1
        assert (await m.review(sid, "merge"))["review"] == "merged"
        assert (source / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
        assert not list(ws.parent.glob("harness-*"))
        await m.stop()
    asyncio.run(body())


APP = {"id": "ha-test", "name": "test app", "kind": "app", "scopes": "sessions", "scope_set": {"sessions"}}


def test_a_session_of_an_app_sees_the_base_branch_alone(tmp_path):
    source = plain_source(tmp_path)
    sh(source, "checkout", "-q", "-b", "side")
    side = sh(committed(source, {"s": f"{TEXT}\n"}), "rev-parse", "HEAD")
    sh(source, "checkout", "-q", "main")

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj", app=APP)["id"])
        ws, project = Path(s["workspace"]), m.cfg.projects["proj"]
        assert sh(source, "show", f"{s['branch']}:app.py") == "VALUE = 2"
        assert "+VALUE = 2" in (await m.changes(s["id"]))["repos"][0]["diff"]
        alternates(ws).write_text(f"{source}/.git/objects\n", encoding="utf-8")
        published = sh(source, "rev-parse", s["branch"])
        (ws / ".git" / "refs" / "heads" / s["branch"]).write_text(f"{side}\n", encoding="utf-8")
        assert sh(ws, "show", "HEAD:s") == TEXT
        assert TEXT not in json.dumps(await m.changes(s["id"]))
        for call in (projects.snapshot, lambda ws, _: projects.publish_local(project, ws, s["branch"])):
            with pytest.raises(projects.GitError) as error:
                call(ws, "work")
            assert TEXT not in str(error.value)
        await m.runner.save_branch(s["id"])
        assert sh(source, "rev-parse", s["branch"]) == published
        assert TEXT not in json.dumps(m.db.sessions.events(s["id"]))
        await m.stop()
        assert projects._session_of(ws) is None
    asyncio.run(body())


def test_a_member_session_from_start_to_save(tmp_path):
    case = prepared(tmp_path / "case")

    async def body():
        cfg = make_cfg(tmp_path)
        cfg.allowed_logins = ["owner@example.com"]
        m = Manager(cfg, chat=two_edits())
        uid = AccountService(m).create(OWNER_USER_ID, "bob@example.com", "Bob")["user_id"]
        root = ensure_user_dirs(m.cfg, uid)
        repo, ws = repository(root / "repos" / "notes", {"f": "1\n"}), root / "workspaces" / SID
        ws.mkdir()
        m.db.accounts.insert_member_project(
            {"user_id": uid, "slug": "notes", "description": "", "repo": str(repo), "source_url": ""})
        m.db.sessions.insert_session({
            "id": SID, "project": "notes", "target": "tower", "model": "fake", "backend": "local", "title": SID,
            "status": "queued", "workspace": str(ws), "created_at": 1.0, "updated_at": 1.0, "run": {}, "totals": {},
            "inbox": [], "owner_id": uid, "base_commit": "", "context": [{"role": "system", "content": ""}]})
        await m.runner._prepare_repo(m.db.sessions.get_session(SID))
        s = m.db.sessions.get_session(SID)
        found = m.runner.session_workspace(ws / "folder")
        assert s["base_commit"] and found is not None and found.path == ws and list(found.borrows()) == []
        committed(repo, {"later": "1\n"})
        await m.runner._prepare_repo(s)
        assert sh(ws, "show", "origin/main:later") == "1"
        (ws / "f").write_text("2\n", encoding="utf-8")
        alternates(ws).write_text(f"{case.theirs}\n", encoding="utf-8")
        assert sh(ws, "show", f"{case.commit}:s") == TEXT
        assert "+2" in (await m.changes(SID))["repos"][0]["diff"]
        await m.runner.save_branch(SID)
        assert sh(repo, "show", f"{s['branch']}:f") == "2"
        assert projects.git(ws, "show", f"{case.commit}:s", read_only=True, check=False).code != 0
        assert {path.name for path in ws.parent.iterdir()} == {SID}
        await m.stop()
    asyncio.run(body())


def test_a_server_is_asked_about_its_own_folders_only(tmp_path):
    """Several can live in one process, one of them closed already."""
    m = Manager(make_cfg(tmp_path / "server"), chat=two_edits())
    m.db.close()
    case = prepared(tmp_path / "case")
    assert m.runner.session_workspace(case.ws) is None
    assert projects.git(case.ws, "show", "HEAD:f", read_only=True).out == "1\n"


def test_a_worktree_inside_a_borrowing_workspace(tmp_path):
    source, ws = borrowing_source(tmp_path), tmp_path / "ws"
    projects.prepare(Project(name="p", repo=str(source)), ws, SID)
    sh(ws, "worktree", "add", "-q", "inner")
    assert alternates(ws).exists()
    with projects.session_workspace(ws, lambda: projects.borrowed(str(source))):
        assert projects.git(ws / "inner", "show", "HEAD:f", read_only=True, within=ws).out == "1\n"
        repository(ws / "clone", {"h": "1\n"})
        (ws / "clone" / ".git" / "objects" / "info" / "alternates").write_text(
            f"{source}/.git/objects\n", encoding="utf-8")
        inside = projects.git(ws / "clone", "show", f"{sh(source, 'rev-parse', 'HEAD')}:g", read_only=True, within=ws,
                              check=False)
        assert inside.code != 0     # a repository of its own: nobody made it borrow


def test_a_folder_that_is_no_repository_lends_nothing(tmp_path):
    repository(tmp_path / "above", {"f": "1\n"})
    (tmp_path / "above" / "project").mkdir()
    assert projects.borrowed(str(tmp_path / "above" / "project"), shared=True) == ()
    assert projects.borrowed(str(tmp_path / "missing"), shared=True) == ()
    assert projects.borrowed("https://example.com/r.git", shared=True) == ()


def test_the_clone_tool_copies_what_its_source_borrows(tmp_path):
    repos = tmp_path / "repos"
    repos.mkdir()
    borrowing_source(repos)
    ws = tmp_path / "ws"
    ws.mkdir()
    kit = Workspace(ws, cast(Any, None), repos, 65536, local_sources=lambda: True)   # a local clone runs on the host
    assert asyncio.run(kit.git_clone("local:source")) == "cloned local:source into source"
    assert not alternates(ws / "source").exists()
    assert projects.git(ws / "source", "show", "HEAD:f", read_only=True).out == "1\n"


# ---------------------------------------------------------------- the workspace's own objects

def handles(folder: Path) -> list[str]:
    """What this process has open below `folder`. The files of earlier tests may be closed at any moment, so they don't
    count."""
    found = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(FileNotFoundError):        # closed by now, as the one that listed them is
            found.append(os.readlink(f"/proc/self/fd/{fd}"))
    return sorted(name for name in found if name.startswith(f"{folder}/"))


@pytest.mark.parametrize("error", [errno.EPERM, errno.EXDEV, errno.EMLINK])
@pytest.mark.parametrize("large", [False, True])
def test_objects_that_cannot_be_linked(tmp_path, monkeypatch, error, large):
    def refuse(*_args, **_kwargs):
        raise OSError(error, os.strerror(error))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))     # the private folders of a call count as well
    case = prepared(tmp_path / "case")
    committed(case.ws, {"big": "x" * 100})
    sh(case.ws, "repack", "-a", "-d", "-q")
    committed(case.ws, {"loose": "y\n"})
    monkeypatch.setattr(os, "link", refuse)
    if large:
        monkeypatch.setattr(projects, "_HELD_FROM", 0)
    with (case.ws / "f").open():
        assert handles(tmp_path) == [str(case.ws / "f")]
    assert projects.git(case.ws, "show", "HEAD:big", read_only=True).out == "x" * 100
    (case.ws / "f").write_text("2\n", encoding="utf-8")
    assert projects.snapshot(case.ws, "work") is True
    assert projects.publish_local(case.project, case.ws, case.branch) == sh(case.ws, "rev-parse", "HEAD")
    assert sh(case.source, "show", f"{case.branch}:loose") == "y" and sh(case.ws, "fsck") == ""
    assert handles(tmp_path) == []
    take(case, "linked objects")
    nothing_from_there(case, outcome(case, "show"))
    assert handles(tmp_path) == []


@pytest.mark.parametrize("loose", [0, projects._HELD_LOOSE + 1])
@pytest.mark.parametrize("room", [True, False])
def test_a_large_pack_of_another_owner_is_not_copied(tmp_path, monkeypatch, loose, room):
    """On Linux, unless the process holds many files already; large loose objects don't take its place."""
    case = prepared(tmp_path / "case")
    (case.ws / "big").write_bytes(os.urandom(projects._HELD_FROM + 1))
    committed(case.ws, {})
    sh(case.ws, "repack", "-a", "-d", "-q")
    for number in range(loose):
        (case.ws / f"loose{number}").write_bytes(os.urandom(projects._HELD_FROM + 1))
    if loose:
        committed(case.ws, {})
    if not room:
        monkeypatch.setattr(projects, "_HELD_IN_ALL", 0)

    def refuse(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")
    copied = []
    real = projects._copy_file
    monkeypatch.setattr(os, "link", refuse)
    monkeypatch.setattr(projects, "_copy_file", lambda source, name, *rest: copied.append(name) or real(source, name, *rest))
    assert projects.git(case.ws, "cat-file", "-s", "HEAD:big", read_only=True).out == f"{projects._HELD_FROM + 1}\n"
    held = projects._BY_HANDLE and room
    assert ([name for name in copied if name.endswith(".pack")] == []) is held
    large = [name for name in copied if not name.endswith((".pack", ".idx"))
             and any(path.stat().st_size >= projects._HELD_FROM for path in case.objects.glob(f"??/{name}"))]
    assert len(large) == (1 if held and loose else loose)
    assert projects._FILES.in_all() == 0


def test_a_file_that_becomes_a_link_before_it_is_linked(tmp_path, monkeypatch):
    case, real = prepared(tmp_path / "case"), os.link
    [sha] = [sha for sha in case.ids if sha == case.commit]
    folder = case.objects / sha[:2]
    folder.mkdir(exist_ok=True)
    (folder / sha[2:]).write_bytes(b"a file when it is listed")
    seen = []

    def link(src, dst, **kwargs):
        if src == sha[2:]:
            os.rename(folder / src, folder / "held")
            os.symlink(case.theirs / sha[:2] / src, folder / src)
            seen.append(src)
            # What a system does whose call goes through the link.
            return real(case.theirs / sha[:2] / src, dst, dst_dir_fd=kwargs["dst_dir_fd"])
        return real(src, dst, **kwargs)
    monkeypatch.setattr(os, "link", link)
    assert "tree" not in outcome(case, "show") and seen
    said = projects.git(case.ws, "cat-file", "-p", sha, read_only=True, check=False)
    assert said.code != 0


@pytest.mark.parametrize("call", ["show", "publish", "changes"])
def test_the_agents_git_may_pack_its_objects_at_any_step(tmp_path, call):
    def pack(ws: Path) -> None:
        sh(ws, "gc", "-q")

    def work(case):
        if call == "show":
            return projects.git(case.ws, "show", "HEAD:f", "HEAD~1:f", read_only=True).out
        if call == "publish":
            assert projects.publish_local(case.project, case.ws, case.branch) == sh(case.ws, "rev-parse", "HEAD")
            return sh(case.source, "show", f"{case.branch}:f", f"{case.branch}~1:f")
        return outcome(case, "changes")

    def ready(root: Path):
        case = prepared(root)
        sh(case.ws, "repack", "-a", "-d", "-q")
        committed(case.ws, {"f": "2\n"})
        (case.ws / "late").write_text("late\n", encoding="utf-8")
        return case
    whole = ready(tmp_path / "whole")
    with pytest.MonkeyPatch.context() as patch:
        steps = Steps(patch, 0, None)
        expected = work(whole)
    total = steps.count
    assert total > 5
    for at in range(1, total + 1):
        case = ready(tmp_path / str(at))
        with pytest.MonkeyPatch.context() as patch:
            Steps(patch, at, lambda case=case: pack(case.ws))
            assert work(case) == expected, at


@pytest.mark.parametrize("packs", ["yes", "too few", "fails", "takes too long"])
def test_many_new_objects_go_into_the_workspace_as_a_pack(tmp_path, monkeypatch, packs):
    case = prepared(tmp_path / "case")
    names = [f"many{number}" for number in range(20)]
    for name in names:
        (case.ws / name).write_text(f"{name}\n", encoding="utf-8")
    loose = {path.name for path in case.objects.glob("??/*")}
    monkeypatch.setattr(projects, "_MANY_OBJECTS", 30 if packs == "too few" else 20)
    real = projects._run

    def run(args, *rest, **kwargs):
        if "pack-objects" in args:
            if packs == "takes too long":
                raise subprocess.TimeoutExpired("git", 1)
            args = [*args, "--none"] if packs == "fails" else args
        return real(args, *rest, **kwargs)
    monkeypatch.setattr(projects, "_run", run)
    assert projects.snapshot(case.ws, "work")
    commit = sh(case.ws, "rev-parse", "HEAD")
    new = {path.name for path in case.objects.glob("??/*")} - loose
    assert (new == set()) is (packs == "yes")
    assert len(list(case.objects.glob("pack/*.pack"))) == len(list(case.objects.glob("pack/*.idx")))
    # The workspace's own git and the host's both have all of it.
    sh(case.ws, "fsck", "--strict", "--no-dangling")
    for name in names:
        assert sh(case.ws, "show", f"{commit}:{name}") == name
    assert projects.git(case.ws, "show", f"{commit}:many7", read_only=True).out == "many7\n"


def test_a_repository_that_nobody_knows_is_read_from_a_folder_apart(tmp_path, monkeypatch):
    """The folder above it may be an agent's."""
    ws = tmp_path / "ws"
    repository(ws / "clone", {"f": "1\n"})
    made, real = [], projects.tempfile.mkdtemp
    monkeypatch.setattr(projects.tempfile, "mkdtemp",
                        lambda *args, **kwargs: made.append(real(*args, **kwargs)) or made[-1])
    assert projects.git(ws / "clone", "show", "HEAD:f", read_only=True).out == "1\n"
    assert made and not [path for path in made if Path(path).is_relative_to(ws)]
    made.clear()
    with projects.session_workspace(ws):
        assert projects.git(ws / "clone", "show", "HEAD:f", read_only=True).out == "1\n"
    assert not [path for path in made if Path(path).is_relative_to(ws)]
    assert [path for path in made if Path(path).parent == tmp_path]     # beside the session's workspace


def test_a_file_with_several_names_has_its_size_once(tmp_path):
    (tmp_path / "a").write_bytes(b"x" * 1000)
    (tmp_path / "in").mkdir()
    os.link(tmp_path / "a", tmp_path / "in" / "b")
    (tmp_path / "c").write_bytes(b"x" * 10)
    assert dir_size(tmp_path) == 1010
    assert dir_size(tmp_path / "in") == 1000


def test_plain_git_agrees_about_the_workspace(tmp_path):
    """Every object of a workspace with loose and packed ones is there for the host's git."""
    case = prepared(tmp_path / "case")
    for number in range(30):
        committed(case.ws, {"f": f"{number}\n"})
        if number == 15:
            sh(case.ws, "repack", "-d", "-q")
    ids = sh(case.ws, "rev-list", "--objects", "--all").splitlines()
    mine = projects.git(case.ws, "rev-list", "--objects", "--all", read_only=True).out.splitlines()
    assert mine == ids and len(ids) > 90
    checked = projects.git(case.ws, "cat-file", "--batch-check=%(objecttype)", "--batch-all-objects", read_only=True).out
    plain = subprocess.run(["git", "cat-file", "--batch-check=%(objecttype)", "--batch-all-objects"], cwd=case.ws,
                           capture_output=True, text=True, check=True, timeout=60).stdout
    assert checked == plain
