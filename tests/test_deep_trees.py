"""Trees with more nested folders than Python recurses into, than a process may hold open, or than a path can name: they
are measured and removed like any other, and a folder that can't be removed stops nothing else."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from harness import clone, fileops, maintenance, projects, storage, tools
from harness.storage import account_usage_bytes, workspaces_dir
from host_git import needs_host_git
from test_daemon import events
from test_failed_clone_keeps_files import until
from test_household import ALICE, H, create_member, household

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs folder handles, folder modes or very long paths")
deep = pytest.mark.usefixtures("nothing_deep_is_left")
DEEP = 1500         # past Python's recursion limit and the usual limit of open files
DEEPER = 5000       # past the longest path that the system takes


@pytest.fixture
def nothing_deep_is_left(tmp_path):
    """pytest itself can't remove such a tree. Only for tests that make one: a Server's data may still be open."""
    yield
    for child in tmp_path.iterdir():
        if child.is_dir() and not child.is_symlink():
            projects._remove_folder(child)


def in_order(monkeypatch, before=lambda at: None):
    """The walk that measures looks into folders in the order of their names, last first; by handles from 700 bytes on."""
    monkeypatch.setattr(fileops, "_LONG_PATH", 700, raising=False)
    real = os.scandir

    def scandir(at):
        before(at)
        with real(at) as entries:
            return contextlib.nullcontext(sorted(entries, key=lambda entry: entry.name))
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "supports_fd", {*os.supports_fd, scandir})


def nested(top: Path, depth: int, last: bytes = b"x" * 1000) -> Path:
    top.mkdir(parents=True)
    at = os.open(top, os.O_RDONLY)
    try:
        for _ in range(depth):
            os.mkdir("d", dir_fd=at)
            below = os.open("d", os.O_RDONLY, dir_fd=at)
            os.close(at)
            at = below
        file = os.open("file", os.O_WRONLY | os.O_CREAT, 0o444, dir_fd=at)
        os.write(file, last)
        os.close(file)
    finally:
        os.close(at)
    return top


@posix_only
@deep
@pytest.mark.parametrize("depth", [DEEP, DEEPER])
def test_a_deep_tree_is_measured_and_removed(tmp_path, depth):
    tree = nested(tmp_path / "tree", depth)
    (tree / "beside").write_bytes(b"y" * 10)
    assert fileops.dir_size(tree) == 1010
    fileops.remove_tree(tree)
    assert os.listdir(tmp_path) == []


@posix_only
@deep
def test_a_deep_tree_is_removed_with_few_files_open(tmp_path):
    import resource
    tree = nested(tmp_path / "tree", 300)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/dev/fd")) + 40, hard))
    try:
        fileops.remove_tree(tree)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert not tree.exists()


@posix_only
@deep
def test_a_deep_tree_with_many_branches_is_measured_whole(tmp_path, monkeypatch):
    """Also beside a folder that can be listed and not entered, from which there is no way back up."""
    tree = nested(tmp_path / "tree", 0)
    at, name = os.open(tree, os.O_RDONLY), "n" * 100
    for _ in range(60):
        for beside in ("a", "z"):
            os.mkdir(beside, dir_fd=at)
            folder = os.open(beside, os.O_RDONLY, dir_fd=at)
            os.close(os.open("empty", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=folder))
            if beside == "a":
                file = os.open("file", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=folder)
                os.write(file, b"12345")
                os.close(file)
            os.close(folder)
        os.chmod("z", 0o400, dir_fd=at)
        os.mkdir(name, dir_fd=at)
        below = os.open(name, os.O_RDONLY, dir_fd=at)
        os.close(at)
        at = below
    os.close(at)
    with monkeypatch.context() as patch:
        in_order(patch)
        size = fileops.dir_size(tree)
    fileops.remove_tree(tree)
    assert size == 1000 + 60 * 5 and not tree.exists()


@pytest.mark.parametrize("passes", [True, False])
def test_a_removal_that_lost_its_way_does_not_say_that_the_tree_is_gone(tmp_path, monkeypatch, tree_by_path, passes):
    """The way back up is missing for a moment, or for good, and the tree is still there."""
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    lost = []

    def open_up(directory):
        if len(lost) < (1 if passes else 10**6):
            lost.append(directory)
            raise FileNotFoundError(2, "No such file or directory")
        return os.path.dirname(directory)
    monkeypatch.setattr(tree_by_path, "open_up", open_up)
    if passes:
        fileops.remove_tree(tree)
    else:
        with pytest.raises(OSError):
            fileops.remove_tree(tree)
    assert lost and tree.exists() != passes


@pytest.fixture
def tree_by_path(monkeypatch):
    ops = fileops._PathTreeOps()
    monkeypatch.setattr(fileops, "_tree_ops", lambda: ops)
    return ops


@pytest.fixture(params=["as this system does", "by path, as Windows does"])
def both_ways(request):
    if request.param != "as this system does":
        request.getfixturevalue("tree_by_path")


@pytest.mark.usefixtures("both_ways")
def test_a_link_that_leads_nowhere_is_refused_and_a_missing_tree_is_fine(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "missing")
    with pytest.raises(OSError):
        fileops.remove_tree(link)
    assert link.is_symlink()
    fileops.remove_tree(tmp_path / "missing")
    fileops.remove_tree(tmp_path / "missing" / "too")


@posix_only
@deep
@pytest.mark.parametrize("walk", [fileops.remove_tree, fileops.dir_size])
def test_a_folder_that_can_not_be_compared_on_the_way_up_leaves_no_file_open(tmp_path, monkeypatch, walk):
    monkeypatch.setattr(fileops, "_LONG_PATH", 700)
    tree = nested(tmp_path / "tree", 400)
    real, up = fileops._FdTreeOps.identity, []

    def identity(ops, directory):
        if up:
            raise OSError(5, "Input/output error")
        return real(ops, directory)
    opens = fileops._FdTreeOps.open_up
    monkeypatch.setattr(fileops._FdTreeOps, "identity", identity)
    monkeypatch.setattr(fileops._FdTreeOps, "open_up", lambda ops, directory: (up.append(1), opens(ops, directory))[1])
    before = len(os.listdir("/dev/fd"))
    with pytest.raises((OSError, fileops.SizeUnknown)):
        walk(tree)
    assert up and len(os.listdir("/dev/fd")) == before


@posix_only
@deep
def test_many_removals_of_one_deep_tree_at_once_all_succeed(tmp_path):
    for i in range(10):
        tree = tmp_path / f"tree{i}"
        for branch in range(3):
            nested(tree / str(branch) if branch else tree, 60)
        with ThreadPoolExecutor(3) as pool:
            for done in [pool.submit(fileops.remove_tree, tree) for _ in range(3)]:
                done.result()
        assert not tree.exists()


def removal_with(monkeypatch, tree: Path, meanwhile) -> None:
    """Remove `tree` in the order of the names, last first; `meanwhile` runs once, just before `trigger` in it goes."""
    monkeypatch.setattr(type(fileops._tree_ops()), "listdir", staticmethod(lambda at: sorted(os.listdir(at))))
    real, done = os.unlink, []

    def unlink(path, *args, **kwargs):
        if os.path.basename(path) == "trigger" and not done:
            done.append(path)
            meanwhile()
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "unlink", unlink)
    try:
        fileops.remove_tree(tree)
    finally:
        monkeypatch.undo()
        assert done


@pytest.mark.usefixtures("both_ways")
@pytest.mark.parametrize("between", [0, 40])
def test_a_folder_moved_away_during_the_removal_does_not_lead_it_out(tmp_path, monkeypatch, between):
    """Nothing beside its new place is removed, whether the folder it came from is still open or far above."""
    outside, tree = tmp_path / "outside", tmp_path / "tree"
    low = tree / "sub" / "low"
    (low / "/".join(["d"] * between)).mkdir(parents=True)
    (low / "/".join(["d"] * between) / "trigger").write_text("x", encoding="utf-8")
    outside.mkdir()
    for folder in (outside, tree / "sub"):      # one name in both places, which the walk still has to remove
        (folder / "keep").write_text("theirs", encoding="utf-8")
    removal_with(monkeypatch, tree, lambda: os.rename(low, outside / "low"))
    assert sorted(os.listdir(outside)) == ["keep", "low"] and not tree.exists()


@pytest.mark.usefixtures("both_ways")
@pytest.mark.parametrize("between", [0, 40])
def test_a_new_folder_with_the_number_of_a_removed_one_is_not_taken_for_it(tmp_path, monkeypatch, between):
    outside, tree = tmp_path / "outside", tmp_path / "tree"
    low = tree / "sub" / "low"
    (low / "/".join(["d"] * between)).mkdir(parents=True)
    (low / "/".join(["d"] * between) / "trigger").write_text("x", encoding="utf-8")
    (tree / "sub" / "keep").write_text("the tree's", encoding="utf-8")
    outside.mkdir()

    def swap() -> None:
        os.rename(low, outside / "low")
        os.remove(tree / "sub" / "keep")
        os.rmdir(tree / "sub")
        time.sleep(0.02)        # the clock of the disk has moved on
        for i in range(50):     # one of them gets the number that is free now
            (outside / f"new{i}").mkdir()
            (outside / f"new{i}" / "keep").write_text("theirs", encoding="utf-8")
        numbers = {(outside / f"new{i}").stat().st_ino: i for i in range(50)}
        os.rename(outside / "low", outside / f"new{numbers.get(number, 0)}" / "low")
    number = (tree / "sub").stat().st_ino
    with contextlib.suppress(OSError):
        removal_with(monkeypatch, tree, swap)
    assert len(list(outside.glob("new*/keep"))) == 50


@pytest.mark.usefixtures("both_ways")
def test_what_refuses_to_go_does_not_keep_the_rest(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    for folder in "abc":
        (tree / folder).mkdir(parents=True)
        for i in range(5):
            (tree / folder / f"f{i}").write_text("x", encoding="utf-8")
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(path) == "f2" and not refused:
            refused.append(path)
            raise PermissionError(13, "Permission denied", path)
        return real(path, *args, **kwargs)
    refused: list[str] = []
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(PermissionError):        # the first error, not that its folder isn't empty
        fileops.remove_tree(tree)
    assert len([p for p in tree.rglob("*") if p.is_file()]) == 1


@posix_only
def test_a_tree_goes_from_a_folder_that_can_be_written_and_not_listed(tmp_path):
    above = tmp_path / "above"
    (above / "tree" / "sub").mkdir(parents=True)
    above.chmod(0o300)
    try:
        fileops.remove_tree(above / "tree")
    finally:
        above.chmod(0o700)
    assert os.listdir(above) == []


@posix_only
def test_an_empty_folder_that_can_not_be_entered_goes(tmp_path, monkeypatch):
    """Somebody else's: its mode can't be changed."""
    (tmp_path / "tree" / "sub").mkdir(parents=True)
    (tmp_path / "tree" / "sub").chmod(0o400)

    def refuse(self, pinned, mode):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(fileops._FdTreeOps, "chmod", refuse)
    fileops.remove_tree(tmp_path / "tree")
    assert not (tmp_path / "tree").exists()


@pytest.mark.usefixtures("both_ways")
@pytest.mark.parametrize("step", ["listdir", "rmdir"])
def test_two_removals_of_one_tree_at_once_both_succeed(tmp_path, monkeypatch, step):
    tree = tmp_path / "tree"
    (tree / "sub" / "low").mkdir(parents=True)
    (tree / "sub" / "file").write_text("x", encoding="utf-8")
    ops = fileops._tree_ops()
    real, second = getattr(ops, step), []

    def meanwhile(*args):
        found = real(*args) if step == "listdir" else None
        if not second:
            second.append(step)
            fileops.remove_tree(tree)
        return found if step == "listdir" else real(*args)
    monkeypatch.setattr(type(ops), step, staticmethod(meanwhile))
    fileops.remove_tree(tree)
    assert second and not tree.exists()


@posix_only
@deep
def test_a_folder_moved_away_while_a_tree_is_measured_adds_nothing_from_its_new_place(tmp_path, monkeypatch):
    outside, tree = tmp_path / "outside", nested(tmp_path / "tree", 400)
    low = tree / "/".join(["d"] * 390)
    for folder in (outside, low.parent):    # one name in both places, which the walk still has to look into
        (folder / "c").mkdir(parents=True)
    (outside / "c" / "large").write_bytes(b"x" * 5000)
    moved = []

    def move(at):
        if isinstance(at, int) and not moved and os.path.samestat(os.fstat(at), low.stat()):
            moved.append(at)
            os.rename(low, outside / "low")
    with monkeypatch.context() as patch:
        in_order(patch, move)
        size = fileops.dir_size(tree)
    assert moved and size == 1000


MOVER = """
import os, sys
a, b = sys.argv[1:]
print("ready", flush=True)
while True:
    os.rename(a, b)
    os.rename(b, a)
"""


@posix_only
@pytest.mark.parametrize("by_handles", [False, True])
@pytest.mark.parametrize("far", [False, True])
def test_folders_that_are_moved_all_the_time_do_not_make_a_tree_look_small(tmp_path, monkeypatch, far, by_handles):
    """A second process moves a small folder in a long path. Whatever is measured then, it isn't a small number."""
    if by_handles:
        monkeypatch.setattr(fileops, "_LONG_PATH", 700, raising=False)
    low = tmp_path / "tree" / "/".join(["n" * 200] * 4)
    inner = "/".join(["d"] * (60 if far else 2))
    (low / "x" / "m1" / "v" / inner).mkdir(parents=True)
    (low / "x" / "m2").mkdir()
    for i in range(100):
        (low / "x" / "m1" / "v" / inner / f"k{i}").mkdir()
    for i in range(20):
        (low / f"big{i}").mkdir()
        with open(low / f"big{i}" / "file", "wb") as file:
            file.truncate(2**20)
    mover = subprocess.Popen([sys.executable, "-c", MOVER, str(low / "x" / "m1" / "v"), str(low / "x" / "m2" / "v")],
                             stdout=subprocess.PIPE)
    sizes = []
    try:
        assert mover.stdout is not None and mover.stdout.readline() == b"ready\n"
        for _ in range(100):
            with contextlib.suppress(fileops.SizeUnknown):
                sizes.append(fileops.dir_size(tmp_path / "tree"))
    finally:
        mover.kill()
        mover.communicate()
    assert sizes and set(sizes) == {20 * 2**20}


@posix_only
@deep
def test_the_count_goes_on_where_a_moved_folder_was(tmp_path, monkeypatch):
    """The walk is far below a folder that is moved away, and finds the one it came from by its name."""
    tree = nested(tmp_path / "tree", 500)
    top = tree / "/".join(["d"] * 400)
    (top / "c").mkdir()
    (top / "c" / "file").write_bytes(b"x" * 5000)
    bottom, moved = (top / "/".join(["d"] * 100)).stat(), []

    def move(at):
        if isinstance(at, int) and not moved and os.path.samestat(os.fstat(at), bottom):
            moved.append(at)
            os.rename(top / "d", tmp_path / "away")
    with monkeypatch.context() as patch:
        in_order(patch, move)
        assert fileops.dir_size(tree) == 6000 and moved


@posix_only
@deep
def test_a_size_that_can_not_be_counted_is_unknown(tmp_path, monkeypatch):
    """The folder that the walk has to come back to is gone from its place, and far above."""
    tree, away = nested(tmp_path / "tree", 500), tmp_path / "away"
    top = tree / "/".join(["d"] * 400)
    (top / "c").mkdir()
    (top / "c" / "file").write_bytes(b"x" * 5000)
    moved = []

    def move(at):
        if isinstance(at, int) and not moved and os.path.samestat(os.fstat(at), bottom):
            moved.append(at)
            os.rename(top / "d", away)
            os.rename(top, tmp_path / "top")
    bottom = (top / "/".join(["d"] * 100)).stat()
    with monkeypatch.context() as patch:
        in_order(patch, move)
        with pytest.raises(fileops.SizeUnknown) as error:
            fileops.dir_size(tree)
    assert moved and str(tmp_path) not in str(error.value)


@posix_only
@deep
@pytest.mark.parametrize("depth, free", [(500, 0), (500, 10), (3000, 1), (3000, 10)])
def test_running_out_of_open_files_is_no_small_size(tmp_path, monkeypatch, depth, free):
    import resource
    if depth == 500:
        monkeypatch.setattr(fileops, "_LONG_PATH", 700, raising=False)
    tree = nested(tmp_path / "tree", depth)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    highest = max(int(name) for name in os.listdir("/dev/fd"))
    taken = []
    resource.setrlimit(resource.RLIMIT_NOFILE, (highest + 1 + free, hard))
    try:
        with pytest.raises(OSError):    # the numbers below the highest may have gaps: take them all, then give some back
            while True:
                taken.append(os.open(os.devnull, os.O_RDONLY))
        for _ in range(free):
            os.close(taken.pop())
        with pytest.raises(fileops.SizeUnknown):
            fileops.dir_size(tree)
    finally:
        for number in taken:
            os.close(number)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def unknown(_path):
    raise fileops.SizeUnknown


def test_an_account_whose_size_is_unknown_can_not_be_measured(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        uid = create_member(client, ALICE, "Alice")["user_id"]
        for one in (uid, "owner"):
            workspaces_dir(m.cfg, one).mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "dir_size", unknown)
        for one in (uid, "owner"):
            with pytest.raises(storage.AccountUsageError):
                account_usage_bytes(m.cfg, one)
        assert m.runner._member_clone_budget(uid) == 0


def test_a_run_whose_workspace_size_is_unknown_stops(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        sid = client.post("/sessions", json={"prompt": "go"}, headers=H("me@example.com")).json()["id"]
        until(lambda: m.db.sessions.get_session(sid)["status"] == "done", "the run is done")
        monkeypatch.setattr(tools, "dir_size", unknown)
        m.runner._quota_checked.pop(sid, None)
        assert client.portal.call(m.runner._over_quota, sid)
        assert m.db.sessions.get_session(sid)["stop_reason"] == "workspace_size_unknown"


def test_a_size_that_is_known_again_a_moment_later_stops_no_run(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        sid = client.post("/sessions", json={"prompt": "go"}, headers=H("me@example.com")).json()["id"]
        until(lambda: m.db.sessions.get_session(sid)["status"] == "done", "the run is done")
        asked = []

        def once(path):
            asked.append(path)
            return unknown(path) if len(asked) == 1 else 0
        monkeypatch.setattr(tools, "dir_size", once)
        m.runner._quota_checked.pop(sid, None)
        assert not client.portal.call(m.runner._over_quota, sid) and len(asked) == 2


def test_a_runner_says_that_a_size_is_unknown(tmp_path, monkeypatch):
    from test_phase4 import executor, harness_runner
    ex = executor(tmp_path, [tmp_path])
    ex.workspace("abcdef0123", create=True)
    monkeypatch.setattr(harness_runner, "dir_size", unknown)
    with pytest.raises(harness_runner.OpError) as error:
        ex.op_size({"session": "abcdef0123"})
    assert error.value.kind == "size_unknown"


def test_a_clone_whose_size_is_unknown_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(fileops, "dir_size", unknown)
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    with pytest.raises(projects.Refusal, match="could not be measured"):
        clone._run_clone(["git", "clone", "-q", "--", str(source), str(tmp_path / "to")], tmp_path / "to", max_bytes=10**9)
    assert not (tmp_path / "to").exists()


@pytest.mark.parametrize("raised", [PermissionError(13, "no"), RecursionError("deep"), ValueError("odd")])
def test_a_folder_that_can_not_be_removed_does_not_stop_the_others(tmp_path, monkeypatch, caplog, raised):
    client, m = household(tmp_path)
    with client:
        roots = [workspaces_dir(m.cfg, create_member(client, f"{name}@example.com", name)["user_id"]) for name in "ab"]
        old = [root / name for root in roots for name in ("0000000000", "1111111111")]
        for folder in old:
            folder.mkdir(parents=True)
            os.utime(folder, (1, 1))
        real, bad = maintenance.remove_tree, sorted(old)[0]

        def remove(path):
            if path == bad:
                raise raised
            real(path)
        monkeypatch.setattr(maintenance, "remove_tree", remove)
        report = {"orphans_removed": [], "workspaces_removed": [], "kept": [], "errors": []}
        m.maintenance._workspaces(time.time(), report)
        assert [folder for folder in old if folder.exists()] == [bad]
        (kept,) = report["kept"]
        assert kept["session"] == bad.name and type(raised).__name__ in kept["reason"]
        ours = not isinstance(raised, OSError)      # not about the folder: a fault that must not look like a kept one
        assert [type(raised).__name__ in line for line in report["errors"]] == [True] * ours
        assert any(record.exc_info for record in caplog.records) == ours


def test_an_account_whose_workspaces_can_not_be_listed_does_not_stop_the_others(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    with client:
        ids = [create_member(client, f"{name}@example.com", name)["user_id"] for name in "ab"]
        old = [workspaces_dir(m.cfg, uid) / "0000000000" for uid in ids]
        for folder in old:
            folder.mkdir(parents=True)
            os.utime(folder, (1, 1))
        bad, real = sorted(old)[0].parent, Path.iterdir

        def iterdir(self):
            if self == bad:
                raise PermissionError(13, "no")
            return real(self)
        monkeypatch.setattr(Path, "iterdir", iterdir)
        report = {"orphans_removed": [], "workspaces_removed": [], "kept": [], "errors": []}
        m.maintenance._workspaces(time.time(), report)
        monkeypatch.undo()
        assert [folder.parent for folder in old if folder.exists()] == [bad]
        assert [kept["session"] for kept in report["kept"]] == [bad.parent.name]


def deep_repository(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True)
    size = 200_000
    stream = (b"commit refs/heads/main\ncommitter a <a@example.com> 1700000000 +0000\ndata 1\nd\n"
              b"M 100644 inline " + b"a/" * DEEP + b"f\ndata %d\n" % size + os.urandom(size) + b"\n")
    subprocess.run(["git", "-C", str(path), "fast-import", "--quiet"], input=stream, check=True, timeout=120)
    return path


@needs_host_git
@deep
def test_a_deep_clone_that_is_too_large_is_removed_and_the_sweep_goes_on(tmp_path):
    client, m = household(tmp_path)
    with client:
        uid, ah = create_member(client, ALICE, "Alice")["user_id"], H(ALICE)
        m.db.accounts.insert_member_project({"user_id": uid, "slug": "code",
                                             "repo": str(deep_repository(tmp_path / "source"))})
        with m.db.accounts.lock:    # room for the copied objects, not for the files too
            m.db.accounts.conn.execute("UPDATE accounts SET disk_quota_bytes = ?",
                                       (account_usage_bytes(m.cfg, uid) + 330_000,))
            m.db.accounts.conn.commit()
        sid = client.post("/sessions", json={"prompt": "go", "project": "code"}, headers=ah).json()["id"]
        until(lambda: m.db.sessions.get_session(sid)["status"] == "failed", "the run has failed")
        assert "exceeded the account disk quota" in events(m, sid, "error")[-1]["message"]
        assert os.listdir(workspaces_dir(m.cfg, uid)) == [sid]
        others = [m.cfg.data_dir / "users" / f"u-other{i}" / "workspaces" / "0000000000" for i in range(12)]
        for other in others:
            other.mkdir(parents=True)
            os.utime(other, (1, 1))
        report = client.portal.call(m.maintenance.cleanup, time.time() + 7200)
        assert not [other for other in others if other.exists()] and report["errors"] == []
