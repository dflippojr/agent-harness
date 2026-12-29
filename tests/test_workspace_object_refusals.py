"""When host git doesn't read a workspace's objects: what the callers make of it, and how the sessions share what there
is to copy with and to hold open."""

from __future__ import annotations

import asyncio
import contextvars
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git
from test_checkpoints import two_edits
from test_phase3 import finished, project_cfg
from test_phase4 import executor
from test_workspace_object_limits import KB, many_names, without_links
from test_workspace_objects import SID, committed, prepared, repository, sh

import harness_runner
from harness import checkpointer, checkpoints, projects, state
from harness.manager import HarnessError, Manager
from harness.principal import OWNER_USER_ID

pytestmark = needs_host_git
LIMITS = ("names", "bytes of a call", "bytes of all calls", "free disk")
GB = 1 << 30


def disk(monkeypatch, free: int, size: int = 100 * GB) -> None:
    monkeypatch.setattr(os, "fstatvfs", lambda _fd: SimpleNamespace(
        f_bavail=free // 4096, f_blocks=size // 4096, f_frsize=4096))


def reach(monkeypatch, limit: str) -> None:
    """From here on, every workspace is over `limit`."""
    without_links(monkeypatch)
    if limit == "names":
        monkeypatch.setattr(projects, "_NAMES", 3)
    elif limit == "bytes of a call":
        monkeypatch.setattr(projects, "_COPIED", 0)
    elif limit == "bytes of all calls":
        monkeypatch.setattr(projects, "_COPIED_IN_ALL", 0)
    else:
        disk(monkeypatch, 10 * KB)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(projects, "ROOM_WAITS", (0, 0, 0), raising=False)


# ---------------------------------------------------------------- what callers make of it

@pytest.mark.parametrize("limit", LIMITS)
def test_a_call_that_reads_no_objects_always_says_so(tmp_path, monkeypatch, limit):
    case = prepared(tmp_path / "case")
    reach(monkeypatch, limit)
    for check in (True, False):
        with pytest.raises(projects.GitError, match="git gc" if limit in LIMITS[:2] else "try again") as error:
            projects.git(case.ws, "rev-parse", "HEAD", check=check, read_only=True)
        assert error.value.status == (409 if limit in LIMITS[:2] else 503)
    said = projects.refresh_origin(case.project, case.ws)       # no error, so that the next run starts
    assert ("git gc" if limit in LIMITS[:2] else "try again") in said
    assert state.snapshot_git_baseline(case.ws) is None
    assert state.files_modified_since(case.ws, {"head": case.base, "dirty": {}}) is None


@pytest.mark.parametrize("review", ["", "pushed"])
@pytest.mark.parametrize("limit", LIMITS)
def test_a_cleanup_keeps_commits_that_were_not_pushed(tmp_path, monkeypatch, limit, review):
    """Of a project with an address: nothing else has its commits."""
    source = repository(tmp_path / "source", {"app.py": "VALUE = 1\n"})

    async def body():
        m = Manager(project_cfg(tmp_path, source.as_uri()), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        assert sh(ws, "rev-list", "--count", f"{s['base_commit']}..HEAD") == "1"
        m.db.sessions.update_session(sid, review=review)
        with pytest.MonkeyPatch.context() as patch:
            reach(patch, limit)
            assert m.maintenance.unsaved_work(m.db.sessions.get_session(sid))
            report = await m.maintenance.cleanup(time.time() + 10**9)
            assert report["kept"] == 1 and (ws / ".git").exists(), report
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("review", ["", "pushed"])
@pytest.mark.parametrize("limit", LIMITS)
def test_a_runners_cleanup_keeps_commits_that_were_not_pushed(tmp_path, monkeypatch, limit, review):
    source = repository(tmp_path / "source", {"f": "1\n"})
    ex = executor(tmp_path, [tmp_path])
    given = {"session": SID, "repo": source.as_uri(), "base_only": False, "review": review}
    given |= ex.handle("r", "prepare", given)
    ws = committed(ex.workspaces / SID, {"mine": "1\n"})
    reach(monkeypatch, limit)
    try:
        assert ex.handle("r", "cleanup_workspace", given)["removed"] is False
    except harness_runner.OpError as e:
        assert "git gc" in str(e) or "try again" in str(e)
    assert (ws / "mine").exists() and (ws / ".git").exists()


def test_a_merge_says_why_the_scan_did_not_run(tmp_path, monkeypatch):
    source = repository(tmp_path / "source", {"app.py": "VALUE = 1\n"})

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        real = projects.snapshot

        def full_from_here_on(*args):
            done = real(*args)
            reach(monkeypatch, "bytes of all calls")
            return done
        monkeypatch.setattr(projects, "snapshot", full_from_here_on)
        with pytest.raises(HarnessError, match="try again") as error:
            await m.review(s["id"], "merge")
        assert error.value.status == 503 and "repair" not in str(error.value)
        await m.stop()
    asyncio.run(body())


def test_the_server_answers_when_it_cannot_compare_a_finding_with_the_remote(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    reach(monkeypatch, "bytes of all calls")
    asked = SimpleNamespace(db=SimpleNamespace(sessions=SimpleNamespace(pushed_heads=lambda _sid: [case.base])))
    s = {"id": SID, "branch": case.branch, "target": "tower", "workspace": str(case.ws)}
    with pytest.raises(HarnessError, match="try again") as error:
        asyncio.run(Manager._on_remote(asked, s, [], {"repo": ".", "commit": case.base}))
    assert error.value.status == 503


def test_a_checkpoint_without_room_is_not_one_without_a_commit(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    refs = case.ws / ".git" / "refs" / "heads"
    sh(case.ws, "branch", "real")
    head = sh(case.ws, "rev-parse", "HEAD")
    (refs / case.branch).write_text("ref: refs/heads/real\n", encoding="utf-8")     # only git can read this one
    assert checkpoints.head_and_branch(case.ws)[0] == head
    reach(monkeypatch, "bytes of all calls")
    with pytest.raises(projects.GitError, match="try again"):
        checkpoints.head_and_branch(case.ws)


def not_read(monkeypatch, case, why: str) -> None:
    if why == "no room":
        reach(monkeypatch, "bytes of all calls")
        return
    (case.objects / "ab").mkdir(exist_ok=True)
    os.mkfifo(case.objects / "ab" / ("1" * 38))


@pytest.mark.parametrize("why", ["no room", "a special file"])
def test_a_commit_is_missing_only_when_git_has_looked(tmp_path, monkeypatch, why):
    case = prepared(tmp_path / "case")
    with pytest.raises(projects.GitError, match="no longer in the workspace") as error:
        checkpoints.reset_branch(case.ws, "1" * 40, case.branch)
    assert error.value.status == 410
    not_read(monkeypatch, case, why)
    with pytest.raises(projects.GitError, match="try again|special git state") as error:
        checkpoints.reset_branch(case.ws, case.base, case.branch)
    assert error.value.status != 410


# ---------------------------------------------------------------- rewinds

@pytest.mark.parametrize("when", ["always", "until the undo", "at the undo"])
def test_a_rewind_that_fails_keeps_the_branch(tmp_path, monkeypatch, when):
    source = repository(tmp_path / "source", {"app.py": "VALUE = 1\n"})
    put, restore = checkpoints.put_git_state, checkpoints.Store.restore

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        tip = sh(ws, "rev-parse", "HEAD")
        with pytest.MonkeyPatch.context() as patch:
            without_links(patch)
            full, room = (lambda: patch.setattr(projects, "_COPIED_IN_ALL", 0)), projects._COPIED_IN_ALL
            if when == "at the undo":       # the files can't be put in place, and there is room again after a moment
                left = [1]

                def failing(store, workspace, sha, *plan):
                    if left:
                        left.pop()
                        full()
                        return ["app.py: busy"]
                    return restore(store, workspace, sha, *plan)

                def wait(_seconds):
                    patch.setattr(projects, "_COPIED_IN_ALL", room)
                patch.setattr(checkpoints.Store, "restore", failing)
                patch.setattr(projects.time, "sleep", wait)
            else:
                full()
            if when == "until the undo":
                def undo(*args):
                    patch.setattr(projects, "_COPIED_IN_ALL", room)
                    return put(*args)
                patch.setattr(checkpointer, "put_git_state", undo)
            with pytest.raises(HarnessError, match="nothing was rewound|try again") as error:
                await m.rewind(sid, 1)
        assert error.value.status == (409 if when == "at the undo" else 503)
        assert sid not in m.unsettled
        assert sh(ws, "symbolic-ref", "HEAD") == f"refs/heads/{s['branch']}"
        assert sh(ws, "rev-parse", f"refs/heads/{s['branch']}") == tip and sh(ws, "status", "--porcelain") == ""
        assert (ws / "extra.txt").exists()
        await m.rewind(sid, 1)
        assert not (ws / "extra.txt").exists()
        await m.stop()
    asyncio.run(body())


# ---------------------------------------------------------------- the save at the end of a run

@pytest.mark.parametrize("step", ["save_work", "publish_local"])
def test_the_save_of_a_run_waits_for_room(tmp_path, monkeypatch, step):
    source = repository(tmp_path / "source", {"app.py": "VALUE = 1\n"})
    calls = short_of_room(monkeypatch, step)

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        events = m.db.sessions.events(s["id"])
        assert [e for e in events if e["type"] == "error"] == []
        [saved] = [e["data"] for e in events if e["type"] == "branch_saved"]
        assert calls == [step] * 3 and saved["auto_commit"] is True and saved["published"] is True
        assert len(saved["commits"]) == 1 and sh(source, "show", f"{s['branch']}:extra.txt") == "late"
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("step", ["save_work", "publish_local"])
def test_the_save_of_a_runner_waits_for_room(tmp_path, monkeypatch, step):
    source = repository(tmp_path / "source", {"f": "1\n"})
    ex = executor(tmp_path, [tmp_path])
    given = {"session": SID, "repo": str(source), "base_only": False}
    given |= ex.handle("r", "prepare", given)
    committed(ex.workspaces / SID, {"mine": "1\n"})      # the clone itself has no objects
    (ex.workspaces / SID / "new").write_text("new\n", encoding="utf-8")
    calls = short_of_room(monkeypatch, step)
    saved = ex.handle("r", "save_branch", given)
    assert calls == [step] * 3 and saved["auto_commit"] is True and len(saved["commits"]) == 2
    assert sh(source, "show", f"{given['branch']}:new") == "new"


def short_of_room(monkeypatch, step: str) -> list[str]:
    """`step` finds no room twice, and then there is some."""
    without_links(monkeypatch)
    real, room, calls = getattr(projects, step), projects._COPIED_IN_ALL, []

    def tried(*args, **kwargs):
        calls.append(step)
        projects._COPIED_IN_ALL = 0 if len(calls) < 3 else room
        try:
            return real(*args, **kwargs)
        finally:
            projects._COPIED_IN_ALL = room
    monkeypatch.setattr(projects, step, tried)
    return calls


def test_a_save_that_never_finds_room_says_so(tmp_path, monkeypatch):
    source = repository(tmp_path / "source", {"app.py": "VALUE = 1\n"})
    real, calls = projects.save_work, []

    def full(*args):
        calls.append(args)
        with pytest.MonkeyPatch.context() as patch:
            reach(patch, "bytes of all calls")
            return real(*args)
    monkeypatch.setattr(projects, "save_work", full)

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        said = [e["data"]["message"] for e in m.db.sessions.events(s["id"]) if e["type"] == "error"]
        assert len(calls) == 4 and "could not save the session branch" in said[-1] and "try again" in said[-1]
        await m.stop()
    asyncio.run(body())


def test_only_what_can_change_is_tried_again(tmp_path, monkeypatch):
    case, calls = prepared(tmp_path / "case"), []
    reach(monkeypatch, "bytes of a call")
    with pytest.raises(projects.GitError, match="git gc"):
        projects.when_there_is_room(iter((0, 0)), lambda: calls.append(1) or projects.head(case.ws))
    assert len(calls) == 1


# ---------------------------------------------------------------- shares

class Reading:
    """A call of a session's that goes on, with what it has copied and holds open. Calls on one repository wait for
    each other, so each has a repository of its own, `repo` in the workspace `ws`."""

    def __init__(self, ws: Path, repo: Path, user: str = OWNER_USER_ID):
        self.context, self.reads, self.repo = contextvars.Context(), projects.shared_reads(), repo
        self.context.run(self.reads.__enter__)
        self.context.run(projects._SESSION.set, projects.SessionWorkspace(ws, user=user))

    def git(self) -> bool:
        """Whether it could read the objects."""
        try:
            self.context.run(projects.git, self.repo, "rev-parse", "HEAD", read_only=True)
        except projects.GitError as e:
            assert e.status == 503 and "try again" in str(e), e
            return False
        return True

    def close(self) -> None:
        self.context.run(self.reads.__exit__, None, None, None)


def added(ws: Path, number: int) -> Path:
    """The file that `with_objects` puts into a folder. One of git's own may be there too: a name begins with any number."""
    return ws / ".git" / "objects" / f"{number:02x}" / f"{0:038x}"


def with_objects(root: Path, count: int, size: int) -> Path:
    """A workspace with `count` files of `size` bytes among its objects, that are holes only when `size` is large."""
    ws = repository(root, {"f": "1\n"})
    for number in range(count):
        many_names(ws / ".git" / "objects", 1, 0 if size >= GB else size, folder=f"{number:02x}")
        os.truncate(added(ws, number), size)
    return ws


def test_holes_cost_nothing(tmp_path, monkeypatch):
    ws = with_objects(tmp_path / "ws", 20, 1024 * GB)
    without_links(monkeypatch)
    monkeypatch.setattr(projects, "_BY_HANDLE", False)
    monkeypatch.setattr(projects, "_COPIED", 200 * KB)
    assert projects.git(ws, "rev-parse", "HEAD", read_only=True).code == 0


def test_a_hole_that_is_filled_meanwhile_counts(tmp_path):
    whole, counted = tmp_path / "whole", []
    whole.touch()
    os.truncate(whole, 400 * KB)

    def charge(size: int) -> None:
        if not counted:
            whole.write_bytes(os.urandom(400 * KB))
        counted.append(size)
    fd, out = os.open(whole, os.O_RDONLY), os.open(tmp_path, os.O_RDONLY)
    try:
        assert projects._copy_file(fd, "copy", out, charge) == 400 * KB
    finally:
        os.close(fd)
        os.close(out)
    assert sum(counted) >= os.stat(tmp_path / "copy").st_blocks * 512 - 64 * KB
    assert (tmp_path / "copy").read_bytes() in (whole.read_bytes(), bytes(400 * KB))


def test_what_is_counted_is_what_a_copy_takes(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    without_links(monkeypatch)
    before = projects._BYTES.in_all()
    with projects.shared_reads():
        projects.git(case.ws, "rev-parse", "HEAD", read_only=True)
        files = [f for f in case.objects.rglob("*") if f.is_file() and f.parent.name != "info"]
        assert projects._BYTES.in_all() - before == sum(-(-f.stat().st_size // 4096) * 4096 for f in files) > 0
    assert projects._BYTES.in_all() == before == 0


@pytest.mark.parametrize("greedy", [1, 2, 4])
def test_a_session_always_has_room_beside_others(tmp_path, monkeypatch, greedy):
    """Also beside sessions of the same user that take all they can get, in several calls each."""
    size = 60 * KB
    monkeypatch.setattr(projects, "_COPIED_IN_ALL", 256 * size, raising=False)
    ws = [tmp_path / f"ws{number}" for number in range(greedy)]
    repos = {folder: [with_objects(folder / f"r{number}", 8, size) for number in range(12)] for folder in ws}
    small = repository(tmp_path / "small", {"f": "1\n"})
    without_links(monkeypatch)
    calls = []
    for folder in ws:
        for repo in repos[folder]:
            calls.append(Reading(folder, repo))
            if not calls[-1].git():
                break
        else:
            pytest.fail("one session gets everything")
    for user in (OWNER_USER_ID, "a-member"):
        calls.append(Reading(small, small, user))
        assert calls[-1].git()
        calls.pop().close()
    for call in calls:
        call.close()
    assert projects._BYTES.in_all() == 0


def test_a_session_always_has_a_file_to_hold_open(tmp_path, monkeypatch):
    if not projects._BY_HANDLE:
        pytest.skip("Linux only")
    without_links(monkeypatch)
    normal = with_objects(tmp_path / "normal", 1, 2 << 20)
    greedy = []
    for number in range(20):        # each repository may hold some
        repo = with_objects(tmp_path / "large" / f"r{number}", 6, 1024 * GB)
        greedy.append(Reading(tmp_path / "large", repo))
        assert greedy[-1].git()
    copied, real = [], projects._copy_file
    monkeypatch.setattr(projects, "_copy_file", lambda fd, *args: copied.append(os.fstat(fd).st_size) or real(fd, *args))
    call = Reading(normal, normal)
    assert call.git() and max(copied, default=0) < projects._HELD_FROM
    for each in (*greedy, call):
        each.close()
    assert projects._FILES.in_all() == 0


def test_a_file_that_others_leave_no_handle_for_can_be_tried_again(tmp_path, monkeypatch):
    """It would be held open otherwise, so `git gc` is no advice for it."""
    if not projects._BY_HANDLE:
        pytest.skip("Linux only")
    ws = with_objects(tmp_path / "ws", 1, 2 << 20)
    added(ws, 0).write_bytes(os.urandom(2 << 20))
    without_links(monkeypatch)
    monkeypatch.setattr(projects, "_COPIED", 1 << 20)
    assert projects.git(ws, "rev-parse", "HEAD", read_only=True).code == 0
    monkeypatch.setattr(projects, "_HELD_IN_ALL", 1)
    with pytest.raises(projects.GitError, match="git gc"):      # nobody else holds any
        projects.git(ws, "rev-parse", "HEAD", read_only=True)
    monkeypatch.setattr(projects, "_HELD_IN_ALL", 4)
    assert projects._FILES.take(("somebody", "else"), 1, 4)
    try:
        with pytest.raises(projects.GitError, match="try again") as error:
            projects.git(ws, "rev-parse", "HEAD", read_only=True)
    finally:
        projects._FILES.give(("somebody", "else"), 1)
    assert error.value.status == 503


def test_the_shares_of_users_and_their_sessions():
    """Whoever comes later finds as much as anyone has, at each level."""
    shares, total = projects._Shares(), 1 << 20

    def fill(user: str, session: str) -> int:
        got, step = 0, total
        while step:
            if shares.take((user, session), step, total):
                got += step
            else:
                step //= 2
        return got
    first, second, third = fill("a", "1"), fill("a", "2"), fill("a", "3")
    other = fill("b", "4")
    assert first == total // 4 and first > second > third > total // 32
    assert other > third and first + second + third + other < total
    for whose, count in ((("a", "1"), first), (("a", "2"), second), (("a", "3"), third), (("b", "4"), other)):
        shares.give((whose), count)
    assert shares.in_all() == 0 and shares.held == {}


def test_a_session_counts_for_its_user(tmp_path):
    source = repository(tmp_path / "source", {"app.py": "VALUE = 1\n"})

    async def body():
        m = Manager(project_cfg(tmp_path, str(source)), chat=two_edits())
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        assert projects._session_of(Path(s["workspace"])).user == OWNER_USER_ID
        await m.stop()
    asyncio.run(body())


# ---------------------------------------------------------------- the free disk

@pytest.mark.parametrize("size, free, fits", [
    (100 * GB, 3 * GB, True), (100 * GB, GB, False), (100 * GB, GB // 2, False),
    (GB, GB // 2, True), (GB, GB // 40, False),     # a small disk keeps less free
    (0, 0, True)])                                  # one that doesn't tell
def test_a_copy_leaves_some_of_the_disk_free(tmp_path, monkeypatch, size, free, fits):
    case = prepared(tmp_path / "case")
    without_links(monkeypatch)
    disk(monkeypatch, free, size)
    if fits:
        assert projects.git(case.ws, "rev-parse", "HEAD", read_only=True).code == 0
        return
    with pytest.raises(projects.GitError, match="free.*try again") as error:
        projects.git(case.ws, "rev-parse", "HEAD", read_only=True)
    assert error.value.status == 503 and projects._BYTES.in_all() == 0


def test_a_disk_that_is_full_all_the_same(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case")
    without_links(monkeypatch)

    def full(*_args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(projects, "_copy_file", full)
    with pytest.raises(projects.GitError, match="No space left.*try again") as error:
        projects.git(case.ws, "rev-parse", "HEAD", check=False, read_only=True)
    assert error.value.status == 503
