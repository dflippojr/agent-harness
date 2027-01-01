"""What a rewind does with files that git ignores: one that is undone leaves each of them as it was, also when the rules
are newer than the checkpoint, and one that goes through keeps them (#1388). Every repository here is synthetic and under
`tmp_path`."""

from __future__ import annotations

import asyncio
import errno
import os
import random
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

import pytest

from harness import checkpointer, checkpoints, projects
from harness.manager import HarnessError, Manager

from host_git import needs_host_git
from test_unfinished_merge import (commit, everything, merged, notes, on_main, open_merge, says_it_has_main,
                                   restart, session, sh, write)
from test_unfinished_merge import plain_git  # noqa: F401 - a fixture that every test here uses

pytestmark = needs_host_git


def files(ws: Path) -> dict[str, tuple[str, bytes]]:
    """Every file and link of the workspace, ignored ones and the git folders of clones too, but for its own `.git`."""
    found = {}
    for path in sorted(ws.rglob("*")):
        rel = path.relative_to(ws)
        if rel.parts[0] == ".git" or path.is_dir() and not path.is_symlink():
            continue
        if path.is_symlink():
            found[rel.as_posix()] = ("link", os.readlink(path).encode())
        else:
            found[rel.as_posix()] = ("run" if path.stat().st_mode & stat.S_IXUSR else "file", path.read_bytes())
    return found


@contextmanager
def failing(monkeypatch, at: str):
    """The rewind's files can't be written ("files"), or it can't be recorded ("record"). Its undo finds no fault."""
    real, calls = checkpoints.Store.restore, []

    def restore(self, *args):
        calls.append(args)
        return [*real(self, *args), *(["disk full"] if len(calls) == 1 else [])]

    def commit_rewind(*_args):
        raise sqlite3.OperationalError("disk I/O error")
    with monkeypatch.context() as broken:
        if at == "files":
            broken.setattr(checkpoints.Store, "restore", restore)
        else:
            broken.setattr(checkpointer.Checkpointer, "commit_rewind", commit_rewind)
        yield


def checkpoint(m: Manager, sid: str) -> int:
    """Take one now, whether or not files have changed; returns its number."""
    taken = m.runner.checkpointer.take(sid)
    assert taken is not None
    return taken["turn"]


def clone(at: Path, inside: dict[str, str | bytes | None]) -> None:
    at.mkdir(parents=True)
    sh(at, "init", "-q")
    commit(at, {"c.txt": "c\n"}, "in the clone")
    write(at, inside)


def own_files(ws, take):
    """The session's own rules and files, both newer than the checkpoint."""
    turn = take()
    commit(ws, {".gitignore": ".env\nbuild/\n"}, "rules")
    write(ws, {".env": "KEY=made-up\n", "build/out.bin": b"\0\1", "late.txt": "late\n"})
    return turn, {".env", "build/out.bin"}


def rules_in_a_subfolder(ws, take):
    turn = take()
    write(ws, {"sub/.gitignore": "x*\n!x2\n", "sub/x1": "1\n", "sub/x2": "2\n", "sub/deep/x3": "3\n"})
    return turn, {"sub/x1", "sub/deep/x3"}


def rules_changed_since(ws, take):
    write(ws, {".gitignore": "a*.log\n", "a1.log": "a\n"})
    turn = take()
    write(ws, {".gitignore": "*.log\n", "b.log": "b\n"})
    return turn, {"a1.log", "b.log"}


def rules_removed_since(ws, take):
    """Nothing ignores them any more, but the checkpoint's own rules do, so it can't tell that they weren't there."""
    write(ws, {".gitignore": "*.log\n", "b.log": "b\n"})
    turn = take()
    write(ws, {".gitignore": None, "c.log": "c\n"})
    return turn, {"b.log", "c.log"}


def a_folder_of_it_was_in_the_checkpoint(ws, take):
    """A rewind writes one file into the folder that holds ignored ones."""
    write(ws, {"data/seed.txt": "1\n"})
    turn = take()
    write(ws, {"data/seed.txt": None, "data/big.bin": "big\n", "data/.gitignore": "big.bin\n"})
    return turn, {"data/big.bin"}


def in_a_clone_that_stays(ws, take):
    clone(ws / "lib", {"own.txt": "1\n"})
    write(ws, {".gitignore": "late.txt\n"})     # no rule for the clone's file of that name: the clone has its own
    turn = take()
    write(ws / "lib", {".gitignore": "k*\n", "k1": "1\n", "own.txt": "2\n", "late.txt": "2\n"})
    write(ws, {".gitignore": "own.txt\n", "late.txt": "1\n"})
    return turn, {"lib/k1", "late.txt"}


def a_clone_that_is_ignored(ws, take):
    turn = take()
    clone(ws / "vendor" / "lib", {".gitignore": "k\n", "k": "1\n"})
    write(ws, {".gitignore": "lib/\n"})
    return turn, {"vendor/lib/k", "vendor/lib/c.txt", "vendor/lib/.gitignore", "vendor/lib/.git/HEAD"}


def rules_that_name_themselves(ws, take):
    """No checkpoint has them, so they stay in force, also over a file that the rewind writes."""
    write(ws, {"env.txt": "A\n"})
    turn = take()
    write(ws, {"env.txt": None, ".gitignore": ".gitignore\n*.txt\n", "k.txt": "1\n"})
    return turn, {".gitignore", "k.txt"}


KEPT = [own_files, rules_in_a_subfolder, rules_changed_since, rules_removed_since, a_folder_of_it_was_in_the_checkpoint,
        in_a_clone_that_stays, a_clone_that_is_ignored, rules_that_name_themselves]


def in_the_checkpoint_too(ws, take):
    """The checkpoint holds a file that is ignored now, so the rewind writes over it."""
    write(ws, {"env.txt": "A\n", "gone.txt": "A\n"})
    turn = take()
    write(ws, {"env.txt": "B\n", "gone.txt": None, ".gitignore": "*.txt\n"})
    return turn, set()


def rules_of_this_workspace_only(ws, take):
    """Checkpoints don't go by `.git/info/exclude`: they hold what it names."""
    turn = take()
    (ws / ".git" / "info").mkdir(exist_ok=True)
    (ws / ".git" / "info" / "exclude").write_text("env.txt\n")
    write(ws, {"env.txt": "B\n"})
    return turn, set()


def in_a_clone_that_is_newer(ws, take):
    """The rewind takes the whole clone away, with its history and with what it ignores."""
    turn = take()
    clone(ws / "lib", {".gitignore": "k\n", "k": "1\n"})
    clone(ws / "lib" / "inner", {"own.txt": "1\n"})
    return turn, set()


def a_clone_where_a_file_was(ws, take):
    write(ws, {"lib": "a file\n"})
    turn = take()
    write(ws, {"lib": None})
    clone(ws / "lib", {".gitignore": "k\n", "k": "1\n"})
    return turn, set()


def a_link_where_a_folder_was(ws, take):
    """The checkpoint's `a/b` and `a/c/d` aren't in the workspace; behind the link are other files, which are not in the way."""
    write(ws, {"a/b": "1\n", "a/c/d": "1\n"})
    turn = take()
    write(ws, {"a/b": None, "a/c/d": None, "other/b": "2\n", "other/c": "2\n", ".gitignore": "other/\n"})
    (ws / "a" / "c").rmdir()
    (ws / "a").rmdir()
    (ws / "a").symlink_to("other")
    return turn, {"other/b", "other/c"}


@pytest.mark.parametrize("at", ["files", "record"])
@pytest.mark.parametrize("case", [*KEPT, in_the_checkpoint_too, rules_of_this_workspace_only, in_a_clone_that_is_newer,
                                  a_clone_where_a_file_was, a_link_where_a_folder_was], ids=lambda case: case.__name__)
def test_an_undone_rewind_leaves_every_file_as_it_was(tmp_path, monkeypatch, case, at):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        turn, _ = case(ws, lambda: checkpoint(m, sid))
        before, git = files(ws), everything(ws)
        with failing(monkeypatch, at), pytest.raises(HarnessError, match="nothing was rewound"):
            await m.rewind(sid, turn)
        assert files(ws) == before and everything(ws) == git
        assert sid not in m.unsettled
        assert sorted(p.name for p in cp.store(m.db.sessions.get_session(sid)).base.iterdir()) == ["context", "index", "repo.git"]
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("case", [*KEPT, a_link_where_a_folder_was], ids=lambda case: case.__name__)
def test_a_rewind_over_newer_rules_goes_through_and_keeps_what_they_name(tmp_path, case):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        turn, kept = case(ws, lambda: checkpoint(m, sid))
        before = files(ws)
        await m.rewind(sid, turn)
        after = files(ws)
        assert kept and {name: after.get(name) for name in kept} == {name: before[name] for name in kept}
        store = cp.store(m.db.sessions.get_session(sid))
        there = set(store._git(None, None, "ls-tree", "-r", "--name-only", cp.checkpoint(sid, turn)["sha"]).out.split())
        assert there <= set(after)
        assert {name for name in set(after) - there - kept if "/.git/" not in name} == set()     # nothing else stays
        assert sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("case", [in_a_clone_that_is_newer, a_clone_where_a_file_was], ids=lambda case: case.__name__)
def test_a_rewind_that_goes_through_removes_a_newer_clone_for_good(tmp_path, case):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        turn, _ = case(ws, lambda: checkpoint(m, sid))
        await m.rewind(sid, turn)
        assert not (ws / "lib").is_dir()
        assert sorted(p.name for p in cp.store(m.db.sessions.get_session(sid)).base.iterdir()) == ["context", "index", "repo.git"]
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("by_handle", [True, False])
def test_a_scratch_workspace_gets_its_ignored_files_back(tmp_path, monkeypatch, by_handle):
    """Without a repository of its own; `by_handle` is False on Windows, where git opens the files by their names."""
    monkeypatch.setattr(projects, "_FD_OPS", by_handle and projects._FD_OPS)
    ws, store = tmp_path / "ws", checkpoints.Store(tmp_path / "store")
    ws.mkdir()
    write(ws, {"env.txt": "A\n", "sub/gone.txt": "A\n"})
    sha = store.snapshot(ws, "s", 1, "", "")
    write(ws, {"env.txt": "B\n", "sub/gone.txt": None, ".gitignore": "*.txt\n", "own.txt": "1\n"})
    before = files(ws)
    (tmp_path / "tmp").mkdir()
    plan = store.plan(ws, sha, tmp_path / "tmp")
    assert store.restore(ws, sha, plan) == []
    assert files(ws) == {"env.txt": ("file", b"A\n"), "sub/gone.txt": ("file", b"A\n"), "own.txt": ("file", b"1\n")}
    assert store.restore(ws, plan.current, plan.back()) == []
    assert files(ws) == before


def test_a_file_that_something_else_makes_during_a_rewind_stays_and_undoes_it(tmp_path, monkeypatch):
    """It is not one that git ignored, so the workspace isn't the checkpoint. The undo leaves it, and is complete."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, _ = own_files(ws, lambda: checkpoint(m, sid))
        before, reset = files(ws), checkpointer.reset_branch

        def meanwhile(*args):
            reset(*args)
            write(ws, {"meanwhile.txt": "x\n"})
        with monkeypatch.context() as patched:
            patched.setattr(checkpointer, "reset_branch", meanwhile)
            with pytest.raises(HarnessError, match="nothing was rewound: the workspace still differs"):
                await m.rewind(sid, turn)
        assert files(ws) == {**before, "meanwhile.txt": ("file", b"x\n")} and sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


def test_a_newer_clone_that_cant_be_moved_aside_fails_the_rewind(tmp_path, monkeypatch):
    """The checkpoint store is on another file system. The clone is not removed for good before the rewind is recorded."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, _ = in_a_clone_that_is_newer(ws, lambda: checkpoint(m, sid))
        before, rename = files(ws), os.rename

        def other_disk(a, b, **options):
            if Path(b).parent.name == "aside":
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return rename(a, b, **options)
        with monkeypatch.context() as broken:
            broken.setattr(os, "rename", other_disk)
            with pytest.raises(HarnessError, match="nothing was rewound: 'lib': Invalid cross-device link"):
                await m.rewind(sid, turn)
        assert files(ws) == before and sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


def test_the_next_start_removes_a_clone_that_a_cut_off_rewind_moved_aside(tmp_path, monkeypatch):
    class Cut(BaseException):
        """The Server ends here: nothing after it runs."""

    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        turn, _ = in_a_clone_that_is_newer(ws, lambda: checkpoint(m, sid))
        real = checkpoints.Store.restore

        def cut(*args):
            real(*args)
            raise Cut
        with monkeypatch.context() as broken:
            broken.setattr(checkpoints.Store, "restore", cut)
            with pytest.raises(Cut):
                cp.restore(sid, turn)
        aside = cp.store(m.db.sessions.get_session(sid)).base / "aside"
        assert len(list(aside.iterdir())) == 1 and not (ws / "lib").exists()
        await m.stop()
        m = restart(m)
        await m.start(maintenance=False)
        assert not aside.exists()
        assert sid not in m.unsettled       # the files are those of the newest checkpoint, as the conversation is
        await m.stop()

    asyncio.run(body())


def test_ignored_files_stay_through_a_rewind_back_and_forward(tmp_path):
    """Once the rules are gone the files are like any others; the later checkpoint's rules name them."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        one = checkpoint(m, sid)
        write(ws, {".gitignore": ".env\nvendor/\n", ".env": "KEY=made-up\n"})
        clone(ws / "vendor", {"own.txt": "1\n"})
        two = checkpoint(m, sid)
        before = files(ws)
        await m.rewind(sid, one)
        assert not (ws / ".gitignore").exists()
        await m.rewind(sid, two)
        assert files(ws) == before
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("place", ["a file", "a folder"])
def test_a_fork_has_the_files_of_the_checkpoint_and_no_others(tmp_path, place):
    """It starts from a new clone, where nothing is the agent's yet: a committed file that was deleted and ignored at the
    checkpoint goes, and nothing is in the way."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        commit(ws, {"debug.log": "1\n", "place/k": "1\n"}, "committed")
        write(ws, {"debug.log": None, ".gitignore": "*.log\nplace/\n"})
        if place == "a file":
            write(ws, {"place/k": None})
            (ws / "place").rmdir()
            write(ws, {"place": "a file\n"})
        else:
            write(ws, {"place/k": None, "place/own.txt": "ignored\n"})
        turn = checkpoint(m, sid)
        fork = Path((await m.fork(sid, turn, "go on"))["workspace"])
        store = m.runner.checkpointer.store(m.db.sessions.get_session(sid))
        there = store._git(None, None, "ls-tree", "-r", "--name-only", m.runner.checkpointer.checkpoint(sid, turn)["sha"]).out.split()
        assert sorted(files(fork)) == sorted(there) and "debug.log" not in there and "place/k" not in there
        await m.stop()

    asyncio.run(body())


def a_folder_over_a_file(ws, take):
    write(ws, {"place": "a file\n"})
    turn = take()
    write(ws, {"place": None, ".gitignore": "place/k\n"})
    write(ws, {"place/seen.txt": "seen\n", "place/k": "ignored\n"})
    return turn, "place/k"


def a_file_over_a_folder(ws, take):
    write(ws, {"place/in/k": "1\n"})
    turn = take()
    write(ws, {"place/in/k": None, ".gitignore": "place\n"})
    (ws / "place" / "in").rmdir()
    (ws / "place").rmdir()
    write(ws, {"place": "ignored\n"})
    return turn, "place"


@pytest.mark.parametrize("case", [a_folder_over_a_file, a_file_over_a_folder], ids=lambda case: case.__name__)
def test_a_rewind_is_refused_where_an_ignored_file_is_in_the_way(tmp_path, monkeypatch, case):
    """Before it changes anything, and the answer names the file."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, name = case(ws, lambda: checkpoint(m, sid))
        before, git, held, hold = files(ws), everything(ws), [], checkpoints.Store.hold
        monkeypatch.setattr(checkpoints.Store, "hold", lambda *args: (held.append(1), hold(*args)))
        with pytest.raises(HarnessError) as error:
            await m.rewind(sid, turn)
        assert error.value.status == 409 and f"'{name}'" in str(error.value) and "ignores" in str(error.value)
        assert files(ws) == before and everything(ws) == git
        assert held == [] and sid not in m.unsettled
        write(ws, {name: None})                     # moved out of the way, as the answer asks
        await m.rewind(sid, turn)
        assert (ws / "place").exists()
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("adds", [False, True], ids=["commit -a", "add -A"])
def test_merge_keeps_an_ignored_file_of_others_after_an_undone_rewind(tmp_path, monkeypatch, adds):
    """Main brings rules and a tracked file that they name; the agent's merge of it is open during the rewind."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        write(src, {".gitignore": "*.log\n", "made.log": "from others\n"})
        sh(src, "add", "-f", ".gitignore", "made.log")
        sh(src, "commit", "-qm", "an ignored file")
        open_merge(ws)
        before, git = files(ws), everything(ws)
        with failing(monkeypatch, "files"), pytest.raises(HarnessError, match="nothing was rewound"):
            await m.rewind(sid, 1)
        assert files(ws) == before and everything(ws) == git and "MERGE_HEAD" in notes(ws)
        write(ws, {"app.py": "VALUE = 11\n"})
        if adds:
            sh(ws, "add", "-A")
        sh(ws, "commit", "-qm" if adds else "-qam", "main merged")
        assert says_it_has_main(ws) and "squash-merged" in await merged(m, sid)
        assert on_main(src, "made.log") == "from others"
        await m.stop()

    asyncio.run(body())


def test_a_failed_undo_still_refuses_messages_and_merge(tmp_path, monkeypatch):
    """The rewind stops, and so does its undo, in the middle. What is ignored is there all the same."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, kept = own_files(ws, lambda: checkpoint(m, sid))
        clone(ws / "lib", {"own.txt": "1\n"})
        before, git, real = files(ws), checkpoints.Store._git, []

        def full(self, workspace, index, *args, **options):
            if args[0] == "checkout-index" and "want" in index.name:
                real.append(args)
                raise OSError(28, "No space left on device")
            return git(self, workspace, index, *args, **options)
        write(ws, {"app.py": "VALUE = 5\n"})
        with monkeypatch.context() as broken:
            broken.setattr(checkpoints.Store, "_git", full)
            with pytest.raises(HarnessError, match="could not be put back"):
                await m.rewind(sid, turn)
        assert len(real) == 2 and sid in m.unsettled
        after = files(ws)
        assert all(after[name] == before[name] for name in kept)
        with pytest.raises(HarnessError, match="the last rewind of this session failed"):
            await m.send(sid, "go on")
        with pytest.raises(HarnessError, match="the last rewind of this session failed"):
            await m.review(sid, "merge")
        await m.rewind(sid, turn)
        assert sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ at random

RULES = ["*.log\n", ".env\n", "build/\n", "a\n", "/a/b\n", "*\n!keep*\n!.gitignore\n", "*.log\n!b.log\n", "lib/\n", ".gitignore\n.env\n"]
NAMES = ["a", "a/b", "a/b/c.log", "a/keep.txt", ".env", "b.log", "build/out", "keep.txt", "sub/.env", "sub/b.log", "sub/build/x", "lib/k"]


def shuffle(ws: Path, dice: random.Random, steps: int) -> None:
    """A few changes as an agent's commands make them: files, rules, folders in the place of files, and clones."""
    for _ in range(steps):
        what = dice.random()
        if what < 0.3:
            at = ws / dice.choice([".gitignore", ".gitignore", "sub/.gitignore", "a/.gitignore", "lib/.gitignore"])
            text = dice.choice([None, *RULES])
        else:
            at = ws / dice.choice(NAMES)
            text = None if what < 0.45 else f"{dice.randrange(100)}\n"
        if what > 0.95 and not os.path.lexists(ws / "lib"):
            clone(ws / "lib", {"own.txt": "1\n"})
            continue
        in_the_way = next((p for p in reversed(at.relative_to(ws).parents[:-1]) if (ws / p).is_file()), None)
        if in_the_way is not None:
            (ws / in_the_way).unlink()
        if at.is_dir():
            sh(ws, "clean", "-qffdx", "--", at.relative_to(ws).as_posix())
        if at.is_dir():     # git doesn't clean what the index holds
            continue
        if text is None:
            at.unlink(missing_ok=True)
        else:
            at.parent.mkdir(parents=True, exist_ok=True)
            at.write_text(text)


@contextmanager
def one_fault(monkeypatch, dice: random.Random):
    """One of the store's git calls or removals after the hold fails; if the rewind has fewer, its record does."""
    left, git, remove = [], checkpoints.Store._git, checkpoints.Store._remove
    hold, reset = checkpoints.Store.hold, checkpointer.reset_branch

    def count() -> None:
        if left:
            left[0] -= 1
            if left[0] < 0:
                left.clear()
                raise OSError(28, "No space left on device")

    def armed(*args):
        hold(*args)
        left.append(dice.randrange(14))

    def record(*_args):
        left.clear()
        raise sqlite3.OperationalError("disk I/O error")

    def counted(real):
        def call(*args, **options):
            count()
            return real(*args, **options)
        return call
    with monkeypatch.context() as broken:
        broken.setattr(checkpoints.Store, "hold", armed)
        broken.setattr(checkpoints.Store, "_git", counted(git))
        broken.setattr(checkpoints.Store, "_remove", staticmethod(counted(remove)))
        broken.setattr(checkpointer, "reset_branch", counted(reset))
        broken.setattr(checkpointer.Checkpointer, "commit_rewind", record)
        yield


@pytest.mark.parametrize("seed", range(int(os.environ.get("REWIND_SEEDS", "4"))))
def test_undone_rewinds_at_random_change_no_file(tmp_path, monkeypatch, seed):
    """And one that goes through keeps each file that was ignored, unless the checkpoint has it or it is in a clone that the
    checkpoint hasn't."""
    async def body():
        dice = random.Random(seed)
        m, sid, ws, _ = await session(tmp_path)
        cp, undone, through = m.runner.checkpointer, 0, 0
        for _ in range(8):
            shuffle(ws, dice, 5)
            turn = checkpoint(m, sid)
            shuffle(ws, dice, 5)
            before, git = files(ws), everything(ws)
            with one_fault(monkeypatch, dice), pytest.raises(HarnessError, match="nothing was rewound"):
                await m.rewind(sid, turn)
            assert files(ws) == before and everything(ws) == git and sid not in m.unsettled
            undone += 1
            ignored = [name for name in sh(ws, "ls-files", "-o", "-i", "-z", "--exclude-per-directory=.gitignore").split("\0") if name]
            store = cp.store(m.db.sessions.get_session(sid))
            there = set(store._git(None, None, "ls-tree", "-r", "-z", "--name-only", cp.checkpoint(sid, turn)["sha"]).out.split("\0"))
            try:
                await m.rewind(sid, turn)
            except HarnessError as e:
                assert "ignores" in str(e) and files(ws) == before and everything(ws) == git
                continue
            through += 1
            after = files(ws)
            assert there - {""} <= set(after)
            assert [name for name in ignored if name not in there and after.get(name) != before.get(name)] == []
        assert undone == 8 and through
        await m.stop()

    asyncio.run(body())
