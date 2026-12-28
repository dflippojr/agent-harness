"""What the private copies for the Changes view, the secret scan and the gate of a merge may take: time and disk for the
whole call, one copy for a file with several names. The view names what it could not read; the gate refuses."""

from __future__ import annotations

import asyncio
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git
from test_api import make_client, wait_for
from test_changes_from_copies import CALLS, plain_git, repository, sh, write  # noqa: F401  # a fixture among them
from test_phase4 import executor
from waits import scaled

from harness import changes, projects, secret_scan
from harness.config import Project
from harness.llm import Completion

pytestmark = needs_host_git
KINDS = ["tracked", "new", "in a submodule"]
LIMITS = ["disk", "time", "share"]
GATES = ["scan", "merge"]


@pytest.fixture(autouse=True)
def nothing_stays_counted():
    yield
    assert projects._BYTES.in_all() == 0


def a_change(root: Path, kind: str) -> tuple[Path, str]:
    """A workspace with one changed file, and its commit."""
    ws = repository(root / "ws", {"f": "1\n"})
    if kind == "in a submodule":
        sh(ws, "submodule", "--quiet", "add", str(repository(root / "library", {"f": "1\n"})), "sub")
        sh(ws, "commit", "-q", "-m", "sub")
    write(ws, {{"tracked": "f", "new": "new", "in a submodule": "sub/f"}[kind]: "changed\n"})
    return ws, sh(ws, "rev-parse", "HEAD")


def limit(monkeypatch, which: str) -> None:
    """No room for any copy, or no time."""
    if which == "time":
        monkeypatch.setattr(projects, "READ_TIME", 0)
    elif which == "share":
        monkeypatch.setattr(projects, "_COPIED_IN_ALL", 0)
    else:
        monkeypatch.setattr(projects.os, "fstatvfs", lambda _fd: SimpleNamespace(
            f_bavail=0, f_blocks=25_000_000, f_frsize=4096), raising=False)


def copies(monkeypatch, wait: float = 0) -> list[str]:
    real, made = projects._copy_file, []

    def copy(source, name, *args):
        size = real(source, name, *args)
        made.append(name)
        time.sleep(wait)
        return size
    monkeypatch.setattr(projects, "_copy_file", copy)
    return made


# ---------------------------------------------------------------- the limits

@pytest.mark.parametrize("which", LIMITS)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("call", GATES)
def test_a_limit_stops_the_gate(tmp_path, monkeypatch, call, kind, which):
    ws, base = a_change(tmp_path, kind)
    made = copies(monkeypatch)
    limit(monkeypatch, which)
    with pytest.raises(projects.FilesLimit, match="workspace's files.*try again") as refused:
        CALLS[call](ws, base)
    assert refused.value.status == 503
    assert made == []


@pytest.mark.parametrize("which", LIMITS)
@pytest.mark.parametrize("kind", KINDS)
def test_the_view_names_what_a_limit_left_out(tmp_path, monkeypatch, kind, which):
    ws, base = a_change(tmp_path, kind)
    limit(monkeypatch, which)
    [entry] = changes.workspace_changes(ws, base)["repos"]
    assert "+changed" not in entry["diff"] and entry["unread"]
    # Without time, nobody knows which tracked files there are to read.
    named = {"tracked": ["f"], "new": ["new"], "in a submodule": ["sub"]}[kind]
    assert entry["unread"] == ([".", *(named if kind != "tracked" else [])] if which == "time" else named)
    if kind != "in a submodule":
        assert [file["path"] for file in entry["files"]] == ["f" if kind == "tracked" else "new"]


def test_a_view_that_is_read_whole_names_nothing(tmp_path):
    ws, base = a_change(tmp_path, "tracked")
    assert changes.workspace_changes(ws, base)["repos"][0]["unread"] == []


def test_all_repositories_of_a_workspace_share_the_time(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    for number in range(4):
        repository(ws / f"r{number}", {"f": "1\n"})
        write(ws / f"r{number}", {f"new{n}": "new\n" for n in range(10)})
    made = copies(monkeypatch, wait=0.1)
    monkeypatch.setattr(projects, "READ_TIME", 0.8)
    said = changes.workspace_changes(ws)["repos"]
    assert len(said) == 4 and len(made) <= 8
    assert all(len(repo["files"]) == 10 for repo in said) and said[-1]["unread"]


def test_the_time_ends_within_a_file(tmp_path, monkeypatch):
    ws = repository(tmp_path / "ws", {"f": "1\n"})
    (ws / "large").write_bytes(b"x" * 100_000)
    real, written = projects._write_all, []

    def slow(fd, data):
        written.append(len(data))
        time.sleep(0.05)
        real(fd, data)
    monkeypatch.setattr(projects, "_COPY_CHUNK", 1000)
    monkeypatch.setattr(projects, "_write_all", slow)
    monkeypatch.setattr(projects, "READ_TIME", 0.5)
    with pytest.raises(projects.FilesLimit, match="took too long"):
        changes.repo_diffs(ws, strict=True)
    assert 0 < len(written) <= 10


@pytest.mark.parametrize("kind", ["tracked", "new"])
def test_git_reads_the_copies_within_the_time(tmp_path, monkeypatch, kind):
    ws, base = a_change(tmp_path, kind)
    real, given = projects._run, []

    def run(args, *rest, **kwargs):
        if any(str(arg).endswith("/files") for arg in args):
            given.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(["git"], kwargs["timeout"])
        return real(args, *rest, **kwargs)
    monkeypatch.setattr(projects, "_run", run)
    with pytest.raises(projects.FilesLimit, match="took too long"):
        changes.repo_diffs(ws, base, strict=True)
    [entry] = changes.workspace_changes(ws, base)["repos"]
    assert entry["unread"] and given and all(0 < seconds <= projects.READ_TIME for seconds in given)


@pytest.mark.parametrize("kind", ["tracked", "new"])
def test_the_text_of_the_copies_is_worked_on_within_the_time(tmp_path, monkeypatch, kind):
    names = [f"n{number:02}" for number in range(20)]
    ws = repository(tmp_path / "ws", {name: "1\n" for name in names} if kind == "tracked" else {"f": "1\n"})
    base = sh(ws, "rev-parse", "HEAD")
    write(ws, {name: "changed\n" for name in names})
    real, seen = changes._maybe_encoded, []

    def slow(section):
        if "+changed" in section:
            seen.append(section)
            time.sleep(0.2)
        return real(section)
    monkeypatch.setattr(changes, "_maybe_encoded", slow)
    monkeypatch.setattr(projects, "READ_TIME", 1)
    with pytest.raises(projects.FilesLimit, match="took too long"):
        changes.repo_diffs(ws, base, strict=True)
    assert 0 < len(seen) <= 5


def test_a_view_waits_for_other_calls_no_longer_than_its_time(tmp_path, monkeypatch):
    ws, base = a_change(tmp_path, "tracked")
    monkeypatch.setattr(projects, "READ_TIME", 0.2)
    with projects._git_state_lock(projects._resolve_workspace_git(ws)[1]):
        said = []

        def view() -> None:
            try:
                changes.workspace_changes(ws, base)
            except projects.GitError as e:
                said.append((e.status, str(e)))
        thread = threading.Thread(target=view)
        thread.start()
        thread.join(10)
        assert not thread.is_alive()
    [(status, message)] = said
    assert status == 503 and "try again" in message


# ---------------------------------------------------------------- what the copies take

@pytest.mark.parametrize("kind", ["tracked", "new"])
@pytest.mark.parametrize("call", CALLS)
def test_a_file_with_many_names_is_copied_once(tmp_path, monkeypatch, call, kind):
    """In all batches together, and each batch counts every name."""
    names = [f"n{number:02}" for number in range(40)]
    ws = repository(tmp_path / "ws", {name: "1\n" for name in names} if kind == "tracked" else {"f": "1\n"})
    base = sh(ws, "rev-parse", "HEAD")
    for name in names:
        (ws / name).unlink(missing_ok=True)
    (ws / names[0]).write_text("changed\n" * 1000, encoding="utf-8")
    for name in names[1:]:
        os.link(ws / names[0], ws / name)
    made, real, batches = copies(monkeypatch), projects._Copies.__exit__, []

    def leave(self, *exc):
        batches.append(self.size)
        real(self, *exc)
    monkeypatch.setattr(projects._Copies, "__exit__", leave)
    monkeypatch.setattr(projects, "_STORE_BYTES", 40_000)
    monkeypatch.setattr(projects, "_READ_BYTES", 40_000)
    said = str(CALLS[call](ws, base))
    assert len(made) == 1
    assert len([size for size in batches if size]) == 8 and max(batches) <= 40_000
    assert all(f"b/{name}" in said for name in names)


def test_copies_for_other_names_are_kept_up_to_a_size(tmp_path, monkeypatch):
    ws = repository(tmp_path / "ws", {"f": "1\n"})
    for number in range(20):
        (ws / f"a{number:02}").write_bytes(b"%d\n" % number * 4000)
        os.link(ws / f"a{number:02}", ws / f"b{number:02}")
    most, real = [], projects._Taken.charge

    def charge(self, *args):
        real(self, *args)
        most.append(projects._BYTES.in_all())
    monkeypatch.setattr(projects._Taken, "charge", charge)
    monkeypatch.setattr(projects, "_STORE_BYTES", 40_000)
    monkeypatch.setattr(projects, "_READ_BYTES", 20_000)
    [entry] = changes.repo_diffs(ws, strict=True)
    assert entry["diff"].count("new file mode") == 40
    assert 40_000 <= max(most) < 100_000


@pytest.mark.parametrize("kind", ["tracked", "new"])
def test_copies_are_counted_while_they_are_there(tmp_path, monkeypatch, kind):
    """A file that has no room beside the others is read after them. What git stores is counted to the end."""
    names = [f"n{number}" for number in range(8)]
    ws = repository(tmp_path / "ws", {name: "1\n" for name in names} if kind == "tracked" else {"f": "1\n"})
    base = sh(ws, "rev-parse", "HEAD")
    write(ws, {name: f"changed {name}\n" for name in names})
    counted, real = [], projects._Taken.charge

    def charge(self, *args):
        real(self, *args)
        counted.append(projects._BYTES.in_all())
    monkeypatch.setattr(projects._Taken, "charge", charge)
    before = counted[:]
    [entry] = changes.repo_diffs(ws, base, strict=True)
    assert before == [] and max(counted) == 8 * 4096
    monkeypatch.setattr(projects, "_COPIED", 3 * 4096)
    if kind == "new":
        assert changes.repo_diffs(ws, base, strict=True)[0]["diff"] == entry["diff"]
        return
    with pytest.raises(projects.FilesLimit):
        changes.repo_diffs(ws, base, strict=True)
    [view] = changes.workspace_changes(ws, base)["repos"]
    assert view["unread"] == names[3:] and [name for name in names if f"+changed {name}" in view["diff"]] == names[:3]


def test_a_disk_without_room_is_a_limit(tmp_path, monkeypatch):
    ws, base = a_change(tmp_path, "new")

    real = projects._write_all

    def full(fd, data):
        if data == b"changed\n":
            raise OSError(28, "No space left on device")
        real(fd, data)
    monkeypatch.setattr(projects, "_write_all", full)
    with pytest.raises(projects.FilesLimit, match="No space left"):
        changes.repo_diffs(ws, base, strict=True)
    assert changes.workspace_changes(ws, base)["repos"][0]["unread"] == ["new"]


def test_a_save_stores_every_name_of_a_file_from_one_copy(tmp_path, monkeypatch):
    ws = repository(tmp_path / "ws", {"f": "1\n"})
    (ws / "n0").write_text("new\n", encoding="utf-8")
    for number in range(1, 30):
        os.link(ws / "n0", ws / f"n{number}")
    made = copies(monkeypatch)
    projects.snapshot(ws, "work")
    assert len(made) == 1 and len(sh(ws, "ls-tree", "--name-only", "HEAD").split()) == 31
    assert sh(ws, "status", "--porcelain") == ""


# ---------------------------------------------------------------- what the answers say

FOUND = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def not_readable(monkeypatch, name: str) -> None:
    real = os.open

    def refused(path, flags, *args, **kwargs):
        if path == name and kwargs.get("dir_fd") is not None and not flags & os.O_CREAT:
            raise PermissionError(13, "Permission denied", name)
        return real(path, flags, *args, **kwargs)
    monkeypatch.setattr(os, "open", refused)


@pytest.mark.parametrize("kind", ["tracked", "new"])
def test_the_view_names_a_file_that_cannot_be_read(tmp_path, monkeypatch, kind):
    ws, base = a_change(tmp_path, kind)
    write(ws, {"other": "other\n"})
    not_readable(monkeypatch, "f" if kind == "tracked" else "new")
    [entry] = changes.workspace_changes(ws, base)["repos"]
    assert entry["unread"] == ["f" if kind == "tracked" else "new"] and "+other" in entry["diff"]


@pytest.mark.parametrize("kind", ["in the repository", "in a submodule"])
def test_the_view_names_the_files_of_a_folder_that_cannot_be_opened(tmp_path, kind):
    ws = repository(tmp_path / "ws", {"d/f": "1\n", "d/e/g": "1\n", "other": "1\n"})
    folder = ws / "d"
    if kind == "in a submodule":
        sh(ws, "submodule", "--quiet", "add", str(repository(tmp_path / "library", {"d/f": "1\n"})), "sub")
        sh(ws, "commit", "-q", "-m", "sub")
        folder = ws / "sub" / "d"
    base = sh(ws, "rev-parse", "HEAD")
    write(folder, {"f": "changed\n"})
    write(ws, {"other": "other\n"})
    folder.chmod(0)
    try:
        if kind == "in the repository":
            with pytest.raises(projects.GitError, match="could not read 'd/"):
                changes.repo_diffs(ws, base, strict=True)
        else:
            assert changes.repo_diffs(ws, base, strict=True)[0]["submodules_unavailable"] == ["sub"]
        [entry] = changes.workspace_changes(ws, base)["repos"]
    finally:
        folder.chmod(0o700)
    assert entry["unread"] == (["d/e/g", "d/f"] if kind == "in the repository" else ["sub"])
    assert "+other" in entry["diff"] and "+changed" not in entry["diff"]


def test_a_folder_that_became_a_link_is_gone(tmp_path):
    """Whatever the link leads to."""
    ws = repository(tmp_path / "ws", {"d/f": "1\n", "e/g": "1\n"})
    base = sh(ws, "rev-parse", "HEAD")
    closed = [tmp_path / "closed", ws / "e"]
    closed[0].mkdir()
    (ws / "d" / "f").unlink()
    (ws / "d").rmdir()
    (ws / "d").symlink_to(closed[0])
    for folder in closed:
        folder.chmod(0)
    try:
        [entry] = changes.workspace_changes(ws, base)["repos"]
    finally:
        for folder in closed:
            folder.chmod(0o700)
    assert entry["unread"] == ["e/g"]


def test_a_submodule_without_its_commit_is_named(tmp_path):
    ws, _ = a_change(tmp_path, "in a submodule")
    base = sh(ws, "rev-parse", "HEAD~1")
    sh(ws, "update-index", "--cacheinfo", f"160000,{'1' * 40},sub")
    [entry] = changes.workspace_changes(ws, base)["repos"]
    assert entry["unread"] == ["sub"]


@pytest.mark.parametrize("where", ["d/", ""])
@pytest.mark.parametrize("tracked", [True, False])
def test_the_view_names_the_files_whose_attributes_are_too_large(tmp_path, monkeypatch, tracked, where):
    """Git would read them with other attributes than their own."""
    ws = repository(tmp_path / "ws", {"f": "1\n", "d/a": "1\n", "d/b": "1\n"})
    base = sh(ws, "rev-parse", "HEAD")
    names = [f"d/{name}" for name in ("a", "b")] if tracked else ["d/new1", "d/new2"]
    write(ws, {f"{where}.gitattributes": "*.x text\n" * 100, "other": "other\n", **{name: "changed\n" for name in names}})
    monkeypatch.setattr(projects, "_ABOVE", 500)
    with pytest.raises(projects.GitError, match="larger than"):
        changes.repo_diffs(ws, base, strict=True)
    [entry] = changes.workspace_changes(ws, base)["repos"]
    assert "+changed" not in entry["diff"] and ("+other" in entry["diff"]) is bool(where)
    assert set(entry["unread"]) >= ({"."} if tracked else {*names, f"{where}.gitattributes"})
    assert "other" not in entry["unread"] or not where


def test_a_scan_of_a_part_says_what_is_missing():
    entry = {"path": ".", "head": "", "commits": [], "diff": ""}
    message = secret_scan._unread([{**entry, "unread": ["a"]}, {**entry, "path": "r", "unread": ["b", "."]}])
    assert "'a', 'r/b', the changed files of 'r'" in message and "not scanned" in message
    many = secret_scan._unread([{**entry, "unread": [f"n{number}" for number in range(9)]}])
    assert "n4" in many and "n5" not in many and "4 more" in many
    assert secret_scan._unread([entry]) == ""
    assert secret_scan._unread([{**entry, "submodules_unavailable": ["sub"], "unread": ["sub"]}]) == ""
    assert secret_scan._input_key(entry) != secret_scan._input_key({**entry, "unread": ["a"]})


@pytest.mark.parametrize("which", LIMITS)
def test_the_server_says_so_and_merges_nothing(tmp_path, monkeypatch, which):
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    source = repository(tmp_path / "source", {"f": "1\n", "g": "1\n"})
    m.cfg.projects["proj"] = Project(name="proj", repo=str(source))
    with client:
        sid = client.post("/sessions", json={"prompt": "hi", "project": "proj"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        ws = Path(m.db.sessions.get_session(sid)["workspace"])
        write(ws, {"new": "changed\n"})
        monkeypatch.setattr(projects, "snapshot", lambda *args, **kwargs: False)    # so that the gate has to copy it
        limit(monkeypatch, which)
        before = sh(source, "for-each-ref")
        view, merge = client.get(f"/sessions/{sid}/changes"), client.post(f"/sessions/{sid}/review/merge")
        assert view.status_code == 200 and view.json()["repos"][0]["unread"][-1] == "new"
        assert view.json()["secret_scan"]["status"] == "unavailable"
        assert "new" in view.json()["secret_scan"]["message"]
        assert merge.status_code == 503 and "workspace's files" in merge.text
        assert sh(source, "for-each-ref") == before


@pytest.mark.parametrize("missing", ["file", "submodule"])
def test_the_server_masks_what_was_read(tmp_path, monkeypatch, missing):
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    m.cfg.projects["proj"] = Project(name="proj", repo=str(repository(tmp_path / "source", {"f": "1\n"})))
    with client:
        sid = client.post("/sessions", json={"prompt": "hi", "project": "proj"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        ws = Path(m.db.sessions.get_session(sid)["workspace"])
        write(ws, {"new": "new\n", "key": f"token = '{FOUND}'\n"})
        if missing == "submodule":
            sh(ws, "submodule", "--quiet", "add", str(repository(tmp_path / "library", {"f": "1\n"})), "sub")
            write(ws, {"sub/inside": "changed\n"})
        wait_for(lambda: client.get(f"/sessions/{sid}/changes").json()["secret_scan"]["status"] == "ok")
        said = client.get(f"/sessions/{sid}/changes")
        assert FOUND not in said.text and said.json()["secret_scan"]["findings"]
        not_readable(monkeypatch, "new" if missing == "file" else "inside")
        said = client.get(f"/sessions/{sid}/changes")
        name = "new" if missing == "file" else "sub"
        assert said.json()["repos"][0]["unread"] == [name] and said.json()["secret_scan"]["status"] == "unavailable"
        assert name in said.json()["secret_scan"]["message"]
        assert FOUND not in said.text and said.json()["secret_scan"]["findings"]
        assert client.post(f"/sessions/{sid}/review/merge").status_code in (409, 503)


def test_the_server_masks_one_repository_when_another_is_not_read(tmp_path, monkeypatch):
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        sid = client.post("/sessions", json={"prompt": "hi", "project": "scratch"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        ws = Path(m.db.sessions.get_session(sid)["workspace"])
        for name in ("one", "two"):
            repository(ws / name, {"f": "1\n"})
        write(ws, {"one/key": f"token = '{FOUND}'\n", "two/f": "changed\n"})
        wait_for(lambda: client.get(f"/sessions/{sid}/changes").json()["secret_scan"]["status"] == "ok")
        real = changes.work_tree_index

        def index(repo, *args, **kwargs):
            if repo.name == "two":
                raise projects._too_late()
            return real(repo, *args, **kwargs)
        monkeypatch.setattr(changes, "work_tree_index", index)
        said = client.get(f"/sessions/{sid}/changes")
        assert [repo["unread"] for repo in said.json()["repos"]] == [[], ["."]]
        assert said.json()["secret_scan"]["status"] == "unavailable" and said.json()["secret_scan"]["findings"]
        assert "the changed files of 'two'" in said.json()["secret_scan"]["message"] and FOUND not in said.text


@pytest.mark.parametrize("which", LIMITS)
def test_a_runner_says_so_and_gives_no_scan_input(tmp_path, monkeypatch, which):
    runner, sid = executor(tmp_path, []), "0123456789"
    ws = runner.workspace(sid)
    ws.parent.mkdir(parents=True, exist_ok=True)
    base = sh(repository(ws, {"f": "1\n"}), "rev-parse", "HEAD")
    write(ws, {"new": "changed\n"})
    limit(monkeypatch, which)
    given = {"session": sid, "repo": "", "base_commit": base}
    assert runner.handle("r", "changes", given)["repos"][0]["unread"][-1] == "new"
    with pytest.raises(Exception, match="workspace's files"):
        runner.handle("r", "scan_input", {**given, "snapshot": False})


# ---------------------------------------------------------------- several who ask at once

@pytest.fixture
def slow_views(tmp_path, monkeypatch):
    """A manager with two sessions, whose views take until `go` is set; `begun` has the workspace of each."""
    from harness import manager
    client, m, _ = make_client(tmp_path, [Completion(content="done"), Completion(content="done")])
    begun, go, one_by_one = [], threading.Event(), threading.Lock()

    def view(ws, *_args):
        with one_by_one:
            begun.append(ws)
            number = len(begun)     # now: a thread may wake up when a later view has begun
        assert go.wait(scaled(60))  # longer than the test waits for a free thread
        if number == 3:
            raise projects.Refusal("the third")
        return {"repos": [], "number": number}
    with client:
        sids = [client.post("/sessions", json={"prompt": "hi", "project": "scratch"}).json()["id"] for _ in range(2)]
        for sid in sids:
            wait_for(lambda sid=sid: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        monkeypatch.setattr(manager, "workspace_changes", view)
        yield SimpleNamespace(m=m, sids=sids, begun=begun, go=go)
        go.set()


def test_the_views_of_a_session_take_one_thread(slow_views):
    m, (one, two), begun, go = slow_views.m, slow_views.sids, slow_views.begun, slow_views.go

    async def ask():
        first = asyncio.create_task(m.changes(one))
        await until(lambda: len(begun) == 1)
        further = [asyncio.create_task(m.changes(one)) for _ in range(40)]
        other = asyncio.create_task(m.changes(two))
        await until(lambda: len(begun) == 2)        # another session's view goes on
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), scaled(30)) == "free"
        go.set()
        said = await asyncio.gather(first, other, *further, return_exceptions=True)
        # Those who asked while the first was read share one that began after they asked, whatever comes of it.
        assert len(begun) == 3 and {str(each) for each in said[2:]} == {"the third"}
        assert not isinstance(said[0], Exception) and not isinstance(said[1], Exception)
        assert [each["number"] for each in said[:2]] == [1, 2]
        assert (await m.changes(one))["number"] == 4
        assert m._next_views == {}
    asyncio.run(ask())


def test_a_view_goes_on_when_one_who_asked_leaves(slow_views):
    m, one, begun, go = slow_views.m, slow_views.sids[0], slow_views.begun, slow_views.go

    async def ask():
        first = asyncio.create_task(m.changes(one))
        await until(lambda: len(begun) == 1)
        leaves, stays = asyncio.create_task(m.changes(one)), asyncio.create_task(m.changes(one))
        await asyncio.sleep(0)
        leaves.cancel()
        go.set()
        assert (await stays)["number"] == 2 and (await first)["repos"] == []
        assert leaves.cancelled() and m._next_views == {}
    asyncio.run(ask())


async def until(true) -> None:
    async with asyncio.timeout(scaled(10)):     # less than `slow_views` holds a view
        while not true():
            await asyncio.sleep(0.01)
