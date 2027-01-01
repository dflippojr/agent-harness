"""What a rewind does with files that git ignores (#1388): it is refused before it changes anything when one of them would lose
its rule, since the next save would commit it. One that goes through keeps them all, and one that is undone leaves every file as
it was. Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import errno
import os
import random
import sqlite3
import stat
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from harness import checkpointer, checkpoints, projects
from harness.fileops import remove_tree
from harness.manager import HarnessError, Manager

from host_git import needs_host_git
from test_phase3 import finished
from test_unfinished_merge import (commit, everything, finish_merge, merged, notes, on_main, open_merge, says_it_has_main,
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


def listed(ws: Path, *args: str) -> set[str]:
    """What plain git lists with `-z`, each name with exactly its bytes."""
    done = subprocess.run(["git", "-C", str(ws), *args], capture_output=True, check=True, timeout=60)
    return set(os.fsdecode(done.stdout).split("\0")) - {""}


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


# Each case changes the workspace around a checkpoint that `take` makes, and returns its number and some ignored files.

def own_files(ws, take):
    """The session's own rules and files, both newer than the checkpoint."""
    turn = take()
    commit(ws, {".gitignore": ".env\nbuild/\n"}, "rules")
    write(ws, {".env": "password = made-up-horse\n", "build/out.bin": b"\0\1", "late.txt": "late\n"})
    return turn, {".env", "build/out.bin"}


def rules_in_a_subfolder(ws, take):
    turn = take()
    write(ws, {"sub/.gitignore": "x*\n!x2\n", "sub/x1": "1\n", "sub/x2": "2\n", "sub/deep/x3": "3\n"})
    return turn, {"sub/x1", "sub/deep/x3"}


def rules_changed_since(ws, take):
    write(ws, {".gitignore": "a*.log\n", "a1.log": "a\n"})
    turn = take()
    write(ws, {".gitignore": "*.log\n", "b.log": "b\n"})
    return turn, {"b.log"}


def a_rule_back_that_takes_one_out(ws, take):
    """What is gone since is an exception, so a rule that stays loses a file through the rewind."""
    write(ws, {".gitignore": "*.log\n", "sub/.gitignore": "!b.log\n"})
    turn = take()
    write(ws, {"sub/.gitignore": None, "sub/b.log": "b\n"})
    return turn, {"sub/b.log"}


def rules_that_name_themselves_and_lose_one(ws, take):
    """No checkpoint has the rules of the root, but this one has an exception to them."""
    write(ws, {"sub/.gitignore": "!.env\n"})
    turn = take()
    write(ws, {"sub/.gitignore": None, ".gitignore": ".gitignore\n.env\n", "sub/.env": "x\n"})
    return turn, {"sub/.env"}


def in_a_clone_that_stays(ws, take):
    clone(ws / "lib", {"own.txt": "1\n"})
    write(ws, {".gitignore": "k*\n"})        # no rule for the clone's file of that name: the clone has its own
    turn = take()
    write(ws / "lib", {".gitignore": "k*\n", "k1": "1\n"})
    return turn, {"lib/k1"}


def a_clone_that_is_ignored(ws, take):
    turn = take()
    clone(ws / "vendor" / "lib", {"own.txt": "1\n"})
    write(ws, {".gitignore": "lib/\n"})
    return turn, {"vendor/lib/"}


def in_the_checkpoint_too(ws, take):
    """The rewind would write the checkpoint's version over it."""
    write(ws, {"env.txt": "A\n"})
    turn = take()
    write(ws, {"env.txt": "B\n", ".gitignore": "env.txt\n"})
    return turn, {"env.txt"}


def named_by_the_workspaces_own_excludes_too(ws, take):
    """Plain git would still ignore it, but the harness's save doesn't read that file."""
    turn = take()
    (ws / ".git" / "info").mkdir(exist_ok=True)
    (ws / ".git" / "info" / "exclude").write_text(".env\n")
    write(ws, {".gitignore": ".env\n", ".env": "password = made-up-horse\n"})
    return turn, {".env"}


LOSES = [own_files, rules_in_a_subfolder, rules_changed_since, a_rule_back_that_takes_one_out,
         rules_that_name_themselves_and_lose_one, in_a_clone_that_stays, a_clone_that_is_ignored, in_the_checkpoint_too,
         named_by_the_workspaces_own_excludes_too]


def rules_without_a_file(ws, take):
    turn = take()
    write(ws, {".gitignore": ".env\nbuild/\n", "late.txt": "late\n"})
    (ws / "build").mkdir()
    return turn, set()


def rules_in_another_place(ws, take):
    """Each of the two is enough, and for a moment in the rewind neither is there."""
    write(ws, {"sub/.gitignore": "*.log\n", "sub/b.log": "b\n"})
    turn = take()
    write(ws, {"sub/.gitignore": None, ".gitignore": "sub/*\n"})
    return turn, {"sub/b.log"}


def rules_in_other_words(ws, take):
    """A whole folder is ignored now; the checkpoint's rule names what is in it."""
    write(ws, {".gitignore": "build/*\nnode/**/x\n"})
    turn = take()
    write(ws, {".gitignore": "build/\nnode/\n", "build/a": "1\n", "build/in/b": "2\n", "node/in/x": "3\n"})
    return turn, {"build/a", "build/in/b", "node/in/x"}


def folders_with_rules_of_their_own(ws, take):
    """As Python and its tools make them: the rules ignore themselves, so no checkpoint has them, and they stay."""
    write(ws, {"venv/.gitignore": "*\n", "venv/bin/python": "1\n"})
    turn = take()
    write(ws, {".gitignore": "venv/\n*.tmp\n", "sub/cache/.gitignore": "# made by a tool\n*\n", "sub/cache/v/x": "1\n"})
    return turn, {"venv/.gitignore", "venv/bin/python", "sub/cache/.gitignore", "sub/cache/v/x"}


def rules_that_name_themselves(ws, take):
    """They stay in force, also over a file that the rewind writes, and over one that the checkpoint has as it is."""
    write(ws, {"env.txt": "A\n", "same.txt": "A\n"})
    turn = take()
    write(ws, {"env.txt": None, ".gitignore": ".gitignore\n*.txt\n", "k.txt": "1\n"})
    return turn, {".gitignore", "k.txt", "same.txt"}


KEEPS = [rules_without_a_file, rules_in_another_place, rules_in_other_words, folders_with_rules_of_their_own,
         rules_that_name_themselves]


def rules_removed_since(ws, take):
    """Nothing ignores the files now, so they are ordinary ones."""
    write(ws, {".gitignore": "*.log\n", "b.log": "b\n"})
    turn = take()
    write(ws, {".gitignore": None, "c.log": "c\n"})
    return turn, set()


def rules_of_this_workspace_only(ws, take):
    """Neither a checkpoint nor a save goes by `.git/info/exclude`: both hold what it names."""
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
    write(ws, {".gitignore": "other/\n", "a/b": "1\n", "a/c/d": "1\n"})
    turn = take()
    write(ws, {"a/b": None, "a/c/d": None, "other/b": "2\n", "other/c": "2\n"})
    (ws / "a" / "c").rmdir()
    (ws / "a").rmdir()
    (ws / "a").symlink_to("other")
    return turn, {"other/b", "other/c"}


def tracked_files_that_newer_rules_name(ws, take):
    """Git doesn't ignore a file that is in its index, whatever the rules say: these are in commits already."""
    commit(ws, {"old.log": "1\n", "same.log": "1\n"}, "logs")
    turn = take()
    write(ws, {".gitignore": "*.log\n", "old.log": "2\n", "deep/new.log": "1\n"})
    sh(ws, "add", "-f", "deep/new.log", ".gitignore")
    sh(ws, "commit", "-qam", "more logs")
    write(ws, {"old.log": "not committed\n"})
    return turn, set()


def a_tracked_file_under_rules_that_name_themselves(ws, take):
    commit(ws, {"env.txt": "A\n"}, "a file")
    turn = take()
    write(ws, {"env.txt": "B\n", ".gitignore": ".gitignore\n*.txt\n"})
    return turn, {".gitignore"}


TRACKED = [tracked_files_that_newer_rules_name, a_tracked_file_under_rules_that_name_themselves]
GOES = [*KEEPS, *TRACKED, rules_removed_since, rules_of_this_workspace_only, in_a_clone_that_is_newer, a_clone_where_a_file_was,
        a_link_where_a_folder_was]


@pytest.mark.parametrize("case", LOSES, ids=lambda case: case.__name__)
def test_a_rewind_that_would_take_a_rule_away_is_refused(tmp_path, monkeypatch, case):
    """Before it changes anything. The answer names a file, and says what to do; when that is done, the rewind goes through."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, loses = case(ws, lambda: checkpoint(m, sid))
        before, git, held, hold = files(ws), everything(ws), [], checkpoints.Store.hold
        monkeypatch.setattr(checkpoints.Store, "hold", lambda *args: (held.append(1), hold(*args)))
        with pytest.raises(HarnessError, match="nothing was rewound: git ignores .* now and would not after this rewind") as error:
            await m.rewind(sid, turn)
        assert error.value.status == 409 and any(f"'{name}'" in str(error.value) for name in loses)
        assert "Delete them or move them out of the workspace" in str(error.value)
        assert files(ws) == before and everything(ws) == git
        assert held == [] and sid not in m.unsettled
        for name in loses:
            (ws / name).rename(tmp_path / name.strip("/").replace("/", "-"))
        await m.rewind(sid, turn)
        await m.stop()

    asyncio.run(body())


def saved_since(ws: Path, commit_before: str) -> set[str]:
    """The files that the harness's save commits now."""
    projects.save_work(ws, "a save")
    return listed(ws, "diff", "--name-only", "--no-renames", "--diff-filter=AM", "-z", commit_before, "HEAD")


@pytest.mark.parametrize("how", ["as it is", "fails"])
def test_a_password_in_an_ignored_file_is_not_on_main_after_a_rewind(tmp_path, monkeypatch, how):
    """The secret scan doesn't know this one. The save after the rewind is what would commit it."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        finish_merge(ws)
        turn, _ = own_files(ws, lambda: checkpoint(m, sid))
        with failing(monkeypatch, "files") if how == "fails" else nullcontext():
            with pytest.raises(HarnessError, match="nothing was rewound"):
                await m.rewind(sid, turn)
        write(ws, {"own.txt": "x\n"})
        assert saved_since(ws, sh(ws, "rev-parse", "HEAD")) == {"late.txt", "own.txt"}
        assert "squash-merged" in await merged(m, sid)
        assert on_main(src, "own.txt") == "x" and on_main(src, ".env") == ""
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("now", ["password = made-up-horse\n", "as committed\n"], ids=["changed", "as committed"])
def test_a_rewind_to_a_commit_that_tracks_an_ignored_file_is_refused(tmp_path, now):
    """No rule changes, but git ignores no file that is in the index, and the rewind puts that commit's index back. A save would
    commit the next change to the file, also when it is as in that commit now."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        finish_merge(ws)
        write(ws, {".gitignore": "local.txt\n", "local.txt": "as committed\n"})
        sh(ws, "add", "-f", ".gitignore", "local.txt")
        sh(ws, "commit", "-qm", "tracked and named by a rule")
        turn = checkpoint(m, sid)
        sh(ws, "rm", "-q", "--cached", "local.txt")
        sh(ws, "commit", "-qm", "not tracked any more")
        write(ws, {"local.txt": now})
        before, git = files(ws), everything(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: git ignores 'local.txt' now, but the commit of that checkpoint "
                                               "tracks it, so a later save would commit what is in it") as error:
            await m.rewind(sid, turn)
        assert error.value.status == 409 and "elete" not in str(error.value)
        assert everything(ws) == git and files(ws) == before and sid not in m.unsettled
        write(ws, {"own.txt": "x\n", "local.txt": "password = made-up-horse\n"})
        assert saved_since(ws, sh(ws, "rev-parse", "HEAD")) == {"own.txt"}
        await merged(m, sid)
        assert on_main(src, "own.txt") == "x" and "password" not in on_main(src, "local.txt")
        await m.stop()

    asyncio.run(body())


def test_a_tracked_file_that_a_newer_rule_of_the_hosts_own_names_goes_back_like_any_other(tmp_path, monkeypatch):
    """The checkpoint has it, from before that rule."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        commit(ws, {"a.local": "A\n", "b.local": "A\n"}, "both tracked")
        turn = checkpoint(m, sid)
        hosts_own_ignore(tmp_path, monkeypatch, "*.local\n")
        write(ws, {"a.local": "B\n"})
        before = files(ws)
        with failing(monkeypatch, "files"), pytest.raises(HarnessError, match="nothing was rewound: disk full"):
            await m.rewind(sid, turn)
        assert files(ws) == before
        await m.rewind(sid, turn)
        assert files(ws) == {**before, "a.local": ("file", b"A\n")}
        await m.stop()

    asyncio.run(body())


# Git goes by bytes. macOS takes no such name as the first one, and makes the second one itself.
ODD_NAMES = [*(["caf\udce9.key"] if sys.platform != "darwin" else []), "Icon\r.key", "two\r\nlines.key"]


@pytest.mark.parametrize("name", ODD_NAMES, ids=ascii)
def test_a_name_that_isnt_utf8_or_has_a_carriage_return_is_read_as_it_is(tmp_path, name):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        finish_merge(ws)
        write(ws, {".gitignore": "*.key\n", name: "1\n"})
        sh(ws, "add", "-f", "--", ".gitignore", name)
        sh(ws, "commit", "-qm", "tracked and named by a rule")
        tracks = checkpoint(m, sid)
        sh(ws, "rm", "-q", "--cached", "--", name)
        sh(ws, "commit", "-qm", "not tracked any more")
        write(ws, {name: "password = made-up-horse\n"})
        before = files(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: git ignores .* now, but the commit") as error:
            await m.rewind(sid, tracks)
        str(error.value).encode()                   # it can be shown
        assert files(ws) == before
        assert saved_since(ws, sh(ws, "rev-parse", "HEAD")) == set()
        # The same name in a file that git sees, and in one that a rule names with the same bytes and that stays ignored.
        seen, kept = name.replace(".key", ".txt"), name.replace(".key", ".own")
        rules = b"*.key\n" + os.fsencode(kept.replace("\r\n", "??")) + b"\n"
        write(ws, {seen: "A\n", ".gitignore": rules})
        turn = checkpoint(m, sid)
        write(ws, {seen: "B\n", f"new/{seen}": "1\n", kept: "ignored\n", ".gitignore": rules + b"*.tmp\n"})
        await m.rewind(sid, turn)
        assert files(ws) == {**before, seen: ("file", b"A\n"), kept: ("file", b"ignored\n"), ".gitignore": ("file", rules)}
        write(ws, {".gitignore": rules + b"*.tmp\n", "x.tmp": "1\n", name.replace(".key", ".tmp"): "2\n"})
        before = files(ws)
        with pytest.raises(HarnessError, match="would not after this rewind"):
            await m.rewind(sid, turn)
        assert files(ws) == before
        await m.stop()

    asyncio.run(body())


def hosts_own_ignore(tmp_path, monkeypatch, rules: str) -> None:
    """`~/.config/git/ignore` of the user that the Server runs as."""
    write(tmp_path / "xdg", {"git/ignore": rules})
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def test_tracked_files_that_the_hosts_own_ignore_names_dont_refuse_a_rewind(tmp_path, monkeypatch):
    """Git ignores no tracked file, whoever's rule names it. One that isn't tracked any more is ignored."""
    async def body():
        hosts_own_ignore(tmp_path, monkeypatch, ".vscode/\n*.local\n")
        m, sid, ws, _ = await session(tmp_path)
        finish_merge(ws)
        write(ws, {".vscode/settings.json": "1\n", "a.local": "1\n"})
        sh(ws, "add", "-f", ".")
        sh(ws, "commit", "-qm", "both tracked")
        turns = []
        for n in range(6):
            write(ws, {"app.py": f"VALUE = {n}\n", "a.local": f"{n // 3}\n"})
            sh(ws, "commit", "-qam", "a step")
            turns.append(checkpoint(m, sid))
        for n in reversed(range(6)):
            await m.rewind(sid, turns[n])
            assert (ws / "app.py").read_text() == f"VALUE = {n}\n"
        sh(ws, "rm", "-q", "--cached", "a.local")
        sh(ws, "commit", "-qm", "not tracked any more")
        before = files(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: git ignores 'a.local' now, but the commit"):
            await m.rewind(sid, turns[1])
        assert files(ws) == before
        await m.stop()

    asyncio.run(body())


def test_a_rewind_to_a_checkpoint_with_the_rule_goes_through(tmp_path):
    """The other way out that the answer names."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        one = checkpoint(m, sid)
        write(ws, {".gitignore": ".env\n", ".env": "password = made-up-horse\n"})
        two = checkpoint(m, sid)
        before = files(ws)
        write(ws, {"later.txt": "1\n", "app.py": "VALUE = 5\n"})
        with pytest.raises(HarnessError, match="'.env'"):
            await m.rewind(sid, one)
        await m.rewind(sid, two)
        assert files(ws) == before
        await m.stop()

    asyncio.run(body())


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root can read every folder")
def test_an_ignored_folder_that_cant_be_read_refuses_the_rewind(tmp_path):
    """Only where somebody has to look into it: a folder that stays ignored as a whole doesn't matter."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        one = checkpoint(m, sid)
        write(ws, {".gitignore": "data/\n"})
        two = checkpoint(m, sid)
        write(ws, {".gitignore": "data/\n*.tmp\n", "data/x": "1\n"})
        before = files(ws)
        (ws / "data").chmod(0)
        try:
            with pytest.raises(HarnessError, match="nothing was rewound: could not look through the files that git ignores: .*ermission") as error:
                await m.rewind(sid, one)
            assert error.value.status == 409 and sid not in m.unsettled
            (ws / "data").chmod(0o700)
            assert files(ws) == before
            (ws / "data").chmod(0)
            await m.rewind(sid, two)
        finally:
            (ws / "data").chmod(0o700)
        assert (ws / "data" / "x").read_text() == "1\n"
        await m.stop()

    asyncio.run(body())


def test_the_look_at_ignored_files_has_a_limit(tmp_path, monkeypatch):
    """A folder that stays ignored as a whole counts as one. Where the limit ends the look, the rewind is refused."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {".gitignore": "node/\n", **{f"node/{n}/{k}": "1\n" for n in range(6) for k in range(6)}})
        write(ws, {"build/.gitignore": "*.o\n.gitignore\n", **{f"build/{n}.o": "1\n" for n in range(6)}})
        one = checkpoint(m, sid)
        write(ws, {".gitignore": "node/\n*.tmp\n"})
        two = checkpoint(m, sid)
        monkeypatch.setattr(checkpoints, "_LOOK_MOST", 30)
        await m.rewind(sid, one)
        write(ws, {".gitignore": "node/\nbuild/\n"})
        monkeypatch.setattr(checkpoints, "_LOOK_MOST", 5)
        before = files(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: .*too many files") as error:
            await m.rewind(sid, two)
        assert error.value.status == 409 and files(ws) == before
        monkeypatch.setattr(checkpoints, "_LOOK_MOST", 5000)
        monkeypatch.setattr(checkpoints, "_LOOK_SECONDS", -1)
        with pytest.raises(HarnessError, match="nothing was rewound: .*too many files"):
            await m.rewind(sid, two)
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("at", ["files", "record"])
@pytest.mark.parametrize("case", GOES, ids=lambda case: case.__name__)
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


@pytest.mark.parametrize("case", [*KEEPS, *TRACKED, a_link_where_a_folder_was], ids=lambda case: case.__name__)
def test_a_rewind_after_which_every_ignored_file_is_still_ignored_goes_through(tmp_path, case):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        turn, kept = case(ws, lambda: checkpoint(m, sid))
        before, commit_before = files(ws), sh(ws, "rev-parse", "HEAD")
        await m.rewind(sid, turn)
        after = files(ws)
        assert {name: after.get(name) for name in kept} == {name: before[name] for name in kept}
        store = cp.store(m.db.sessions.get_session(sid))
        sha = cp.checkpoint(sid, turn)["sha"]
        there = set(store._git(None, None, "ls-tree", "-r", "--name-only", sha).out.split())
        assert {name: after[name][1].decode() for name in there} == \
            {name: store._git(None, None, "show", f"{sha}:{name}").out for name in there}
        assert {name for name in set(after) - there - kept if "/.git/" not in name} == set()     # nothing else stays
        assert sid not in m.unsettled
        assert saved_since(ws, commit_before) & kept == set()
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
def test_a_scratch_workspace_is_looked_at_in_the_same_way(tmp_path, monkeypatch, by_handle):
    """Without a repository of its own; `by_handle` is False on Windows, where git opens the files by their names."""
    monkeypatch.setattr(projects, "_FD_OPS", by_handle and projects._FD_OPS)
    ws, store = tmp_path / "ws", checkpoints.Store(tmp_path / "store")
    ws.mkdir()
    turn, _ = folders_with_rules_of_their_own(ws, lambda: store.snapshot(ws, "s", 1, "", ""))
    before = files(ws)
    for at in ("one", "two"):
        (tmp_path / at).mkdir()
    plan = store.plan(ws, turn, tmp_path / "one", set())
    assert store.restore(ws, turn, plan) == []
    assert files(ws) == {name: what for name, what in before.items() if name != ".gitignore"}
    assert store.restore(ws, plan.current, plan.back()) == []
    assert files(ws) == before
    write(ws, {"a.tmp": "1\n"})
    with pytest.raises(checkpoints.Refusal, match="'a.tmp'"):
        store.plan(ws, turn, tmp_path / "two", set())


def test_a_file_that_something_else_makes_during_a_rewind_stays_and_undoes_it(tmp_path, monkeypatch):
    """The workspace isn't the checkpoint then. The undo leaves the file, and is complete."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        write(ws, {"late.txt": "1\n"})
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


@pytest.mark.parametrize("fails", [False, True])
def test_a_newer_clone_that_cant_be_moved_aside_is_removed(tmp_path, monkeypatch, fails):
    """The checkpoint store is on another file system. An undone rewind then brings back the clone's files, but not its history
    or what it ignored."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, _ = in_a_clone_that_is_newer(ws, lambda: checkpoint(m, sid))
        before, rename = files(ws), os.rename

        def other_disk(a, b, **options):
            if Path(b).parent.name == "aside":
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return rename(a, b, **options)
        monkeypatch.setattr(os, "rename", other_disk)
        if fails:
            with failing(monkeypatch, "files"), pytest.raises(HarnessError, match="nothing was rewound: disk full"):
                await m.rewind(sid, turn)
            assert files(ws) == {name: what for name, what in before.items() if "/.git/" not in name and name != "lib/k"}
        else:
            await m.rewind(sid, turn)
            assert not (ws / "lib").exists()
        assert sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


def no_room(*_args, **_options):
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize("fault", [
    pytest.param("read-only", marks=pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder without write permission")),
    "no room for the folder", "no room for the move"])
@pytest.mark.parametrize("place", ["a file", "nothing"])
def test_after_a_clone_that_cant_be_moved_aside_nothing_is_written(tmp_path, monkeypatch, fault, place):
    """What the checkpoint has in its place would be written over it, with its history. The clone has no file at its top, which
    the look for files that are open would stop at already."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"lib": "a file\n"} if place == "a file" else {"other.txt": "1\n"})
        turn = checkpoint(m, sid)
        write(ws, {"lib": None} if place == "a file" else {})
        clone(ws / "lib", {"c.txt": None, "src/.gitignore": "k\n", "src/k": "ignored\n", "src/own.txt": "1\n"})
        write(ws, {"app.py": "VALUE = 5\n", "late.txt": "late\n"})

        def times():
            return {name: os.lstat(ws / name).st_mtime_ns for name in files(ws)}
        before, git, then = files(ws), everything(ws), times()
        with monkeypatch.context() as broken:
            if fault == "read-only":
                (ws / "lib").chmod(0o555)
            elif fault == "no room for the folder":
                mkdir = Path.mkdir
                broken.setattr(Path, "mkdir", lambda at, *args, **more: (no_room if at.name == "aside" else mkdir)(at, *args, **more))
            else:
                rename = os.rename
                broken.setattr(os, "rename", lambda a, b, **more: (no_room if Path(b).parent.name == "aside" else rename)(a, b, **more))
            try:
                with pytest.raises(HarnessError, match="nothing was rewound: 'lib', .*could not be moved") as error:
                    await m.rewind(sid, turn)
            finally:
                (ws / "lib").chmod(0o755)
        assert error.value.status == 409 and sid not in m.unsettled
        assert files(ws) == before and everything(ws) == git and times() == then
        await m.rewind(sid, turn)
        assert not (ws / "lib").is_dir() and not (ws / "late.txt").exists()
        await m.stop()

    asyncio.run(body())


def test_a_workspace_with_a_clone_in_a_clone_can_be_rewound(tmp_path, monkeypatch):
    """As a submodule is, and here with two more repositories that are newer than the checkpoint."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        clone(ws / "lib", {"own.txt": "1\n"})
        clone(ws / "lib" / "dep", {"own.txt": "2\n", "in/k.txt": "3\n"})
        turn = checkpoint(m, sid)
        then = files(ws)
        write(ws, {"app.py": "VALUE = 5\n", "lib/dep/own.txt": "4\n"})
        clone(ws / "lib" / "new", {"own.txt": "5\n"})
        clone(ws / "lib" / "dep" / "new", {"own.txt": "6\n"})
        before = files(ws)
        with failing(monkeypatch, "files"), pytest.raises(HarnessError, match="nothing was rewound: disk full"):
            await m.rewind(sid, turn)
        assert files(ws) == before
        await m.rewind(sid, turn)
        assert files(ws) == then
        await m.stop()

    asyncio.run(body())


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder without write permission")
def test_an_undo_writes_no_file_that_the_rewind_left_alone(tmp_path, monkeypatch):
    """A tracked one that a newer rule names is hidden from the undo's look, but there. Its folder may take no file."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        commit(ws, {"sub/env.txt": "A\n"}, "a file")
        turn = checkpoint(m, sid)
        write(ws, {".gitignore": ".gitignore\n*.txt\n", "app.py": "VALUE = 5\n"})
        before = files(ws)
        (ws / "sub").chmod(0o555)
        try:
            with failing(monkeypatch, "record"), pytest.raises(HarnessError, match="nothing was rewound"):
                await m.rewind(sid, turn)
        finally:
            (ws / "sub").chmod(0o755)
        assert files(ws) == before and sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


def test_an_undone_rewind_names_what_still_differs(tmp_path):
    """The rules file in `sub` is tracked and named by a newer rule, so it goes, and with it the rule for `.env`."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        commit(ws, {"sub/.gitignore": ".env\n"}, "a rule")
        commit(ws, {"sub/.env": "x\n", ".gitignore": "sub/\n"}, "one for the folder")
        before = files(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: the workspace still differs from the checkpoint after restoring: 'sub/.env'"):
            await m.rewind(sid, turn)
        assert files(ws) == before and sid not in m.unsettled
        write(ws, {"sub/.env": None})
        await m.rewind(sid, turn)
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


def test_a_fork_from_before_a_rule_has_no_file_that_the_rule_names(tmp_path):
    """It can't lose a rule as a rewind can: an ignored file of the session isn't in it in the first place."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, _ = own_files(ws, lambda: checkpoint(m, sid))
        fork = await finished(m, (await m.fork(sid, turn, "go on"))["id"])
        assert {".env", "build/out.bin", ".gitignore"} & set(files(Path(fork["workspace"]))) == set()
        assert {".env", "build/out.bin"} <= set(files(ws))
        await m.stop()

    asyncio.run(body())


def a_folder_over_a_file(ws, take):
    write(ws, {"place": "a file\n", ".gitignore": "place/k\n"})
    turn = take()
    write(ws, {"place": None})
    write(ws, {"place/seen.txt": "seen\n", "place/k": "ignored\n"})
    return turn, "place/k"


def a_file_over_a_folder(ws, take):
    write(ws, {"place/in/k": "1\n"})
    turn = take()
    write(ws, {"place/in/k": None, ".gitignore": ".gitignore\nplace\n"})
    (ws / "place" / "in").rmdir()
    (ws / "place").rmdir()
    write(ws, {"place": "ignored\n"})
    return turn, "place"


def a_file_over_an_older_version(ws, take):
    write(ws, {"place": "A\n"})
    turn = take()
    write(ws, {"place": "B\n", ".gitignore": ".gitignore\nplace\n"})
    return turn, "place"


@pytest.mark.parametrize("case", [a_folder_over_a_file, a_file_over_a_folder, a_file_over_an_older_version], ids=lambda case: case.__name__)
def test_a_rewind_is_refused_where_an_ignored_file_is_in_the_way(tmp_path, monkeypatch, case):
    """Its rule stays, also where the checkpoint hasn't the rule: that one names itself. But the rewind would remove the file."""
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
        with failing(monkeypatch, "files"), pytest.raises(HarnessError, match="nothing was rewound: disk full"):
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


def test_merge_keeps_an_ignored_file_of_others_after_a_rewind_out_of_their_merge(tmp_path):
    async def body():
        m, sid, ws, src = await session(tmp_path)
        write(src, {".gitignore": "*.log\n", "made.log": "from others\n"})
        sh(src, "add", "-f", ".gitignore", "made.log")
        sh(src, "commit", "-qm", "an ignored file")
        open_merge(ws)
        await m.rewind(sid, 1)
        assert not (ws / "made.log").exists() and not (ws / ".gitignore").exists() and notes(ws) == {}
        write(ws, {"own.txt": "x\n"})
        assert saved_since(ws, sh(ws, "rev-parse", "HEAD")) == {"app.py", "own.txt"}
        await merged(m, sid)
        assert on_main(src, "made.log") == "from others"
        await m.stop()

    asyncio.run(body())


def test_a_failed_undo_still_refuses_messages_and_merge(tmp_path, monkeypatch):
    """The rewind stops, and so does its undo, in the middle. What is ignored is there all the same."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, kept = rules_in_other_words(ws, lambda: checkpoint(m, sid))
        clone(ws / "lib", {"own.txt": "1\n"})
        before, git, real = files(ws), checkpoints.Store._git, []

        def full(self, workspace, index, *args, **options):
            if args[0] == "checkout-index" and "want" in index.name:
                real.append(args)
                if len(real) == 1:      # so that there is something to take back
                    git(self, workspace, index, *args, **options)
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

RULES = ["*.log\n", ".env\n", "build/\n", "a\n", "/a/b\n", "*\n!keep*\n!.gitignore\n", "*.log\n!b.log\n", "lib/\n", ".gitignore\n.env\n", "*.key\n"]
HOSTS = ".vscode/\n*.local\n"           # the rules of the host user's own git
NAMES = ["a", "a/b", "a/b/c.log", "a/keep.txt", ".env", "b.log", "build/out", "keep.txt", "sub/.env", "sub/b.log", "sub/build/x", "lib/k", "lib",
         "lib/dep/k", "a.local", ".vscode/s", *ODD_NAMES, *(f"sub/{name}" for name in ODD_NAMES)]


def make_room(at: Path) -> None:
    if at.is_dir():
        remove_tree(at)
    at.unlink(missing_ok=True)


def git_step(ws: Path, *args: str) -> None:
    """Whether or not it works; its words can have a name that isn't UTF-8."""
    subprocess.run(["git", "-C", str(ws), *args], capture_output=True, check=False, timeout=60)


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
        if 0.8 < what < 0.9:        # what git tracks changes too
            name = dice.choice([*NAMES, "a.local", ".vscode/s", *ODD_NAMES])
            step = dice.choice([["rm", "-q", "--cached", "--", name], ["add", "-f", "--", name], ["add", "-A"], ["commit", "-qm", "a step"]])
            git_step(ws, *step)
            continue
        if what > 0.92:     # a clone, in the place of a file if there is one, or one in the clone that is there
            at = ws / "lib" / "dep" if (ws / "lib" / ".git").exists() else ws / "lib"
            if at.is_file():
                at.unlink()
            if not at.exists():
                clone(at, {"own.txt": "1\n"} if dice.random() < 0.5 else {"c.txt": None, "src/own.txt": "1\n"})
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
def one_fault(monkeypatch, dice: random.Random, already: bool, moves: bool):
    """One of the store's git calls or removals after the hold fails, or its first move of a clone (`moves`); if the rewind has
    fewer, its record does. That one only, when there is a fault `already`."""
    left, git, remove, rename = [], checkpoints.Store._git, checkpoints.Store._remove, os.rename
    hold, reset = checkpoints.Store.hold, checkpointer.reset_branch

    def count() -> None:
        if left:
            left[0] -= 1
            if left[0] < 0:
                left.clear()
                raise OSError(28, "No space left on device")

    def armed(*args):
        hold(*args)
        left.append(1000 if moves or already else dice.randrange(14))

    def moved(a, b, **options):
        if moves and left and Path(b).parent.name == "aside":
            left.clear()
            no_room()
        return rename(a, b, **options)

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
        broken.setattr(os, "rename", moved)
        broken.setattr(checkpointer.Checkpointer, "commit_rewind", record)
        yield


@contextmanager
def one_read_only(ws: Path, dice: random.Random):
    """Sometimes the agent has left a folder without write permission."""
    at = ws / dice.choice(["lib", "lib", "lib/src", "sub", "a"])
    shut = dice.random() < 0.3 and at.is_dir() and os.name != "nt" and os.geteuid() != 0
    mode = at.stat().st_mode if shut else 0
    if shut:
        at.chmod(0o555)
    try:
        yield shut
    finally:
        if shut:
            at.chmod(stat.S_IMODE(mode))


@pytest.mark.parametrize("seed", range(int(os.environ.get("REWIND_SEEDS", "4"))))
def test_undone_rewinds_at_random_change_no_file(tmp_path, monkeypatch, seed):
    """One that goes through keeps each file that was ignored, unless it is in a clone that the checkpoint hasn't. And after any
    rewind the harness's save commits none of them, also when they have changed by then."""
    async def body():
        hosts_own_ignore(tmp_path, monkeypatch, HOSTS)
        dice = random.Random(seed)
        m, sid, ws, _ = await session(tmp_path)
        cp, seen = m.runner.checkpointer, set()
        for _ in range(10):
            shuffle(ws, dice, 5)
            once = dice.choice(["a.local", *(name.replace(".key", ".local") for name in ODD_NAMES)]) if dice.random() < 0.2 else ""
            if once:        # tracked at the checkpoint, and not any more at the rewind
                write(ws, {once: "1\n"})
                git_step(ws, "add", "-f", "--", once)
                git_step(ws, "commit", "-qm", "tracked")
            place = dice.random() < 0.25        # a file at the checkpoint, and a clone in its place at the rewind
            if place:
                make_room(ws / "lib")
                write(ws, {"lib": "a file\n"})
            turn = checkpoint(m, sid)
            if dice.random() < 0.3:
                hosts_own_ignore(tmp_path, monkeypatch, dice.choice([HOSTS, "", "keep.txt\n*.local\n"]))
            shuffle(ws, dice, 5)
            if once:
                git_step(ws, "rm", "-q", "--cached", "--", once)
                git_step(ws, "commit", "-qm", "not tracked any more")
            if place:
                make_room(ws / "lib")
                clone(ws / "lib", {"own.txt": "1\n"})
            before, git, commit_before = files(ws), everything(ws), sh(ws, "rev-parse", "HEAD")
            ignored = listed(ws, "ls-files", "-o", "-i", "-z", "--exclude-standard")
            with one_read_only(ws, dice) as shut, one_fault(monkeypatch, dice, shut, dice.random() < 0.3), pytest.raises(HarnessError, match="nothing was rewound") as error:
                await m.rewind(sid, turn)
            assert files(ws) == before and everything(ws) == git and sid not in m.unsettled
            refused = "ignores" in str(error.value)
            # The answer names one that is ignored. A clone has an index and rules of its own.
            assert not refused or "'lib/" in str(error.value) or any(projects.named(name) in str(error.value) for name in ignored)
            fails = refused or dice.random() < 0.4
            if not fails:
                await m.rewind(sid, turn)
                after = files(ws)
                store = cp.store(m.db.sessions.get_session(sid))
                there = store._git(None, None, "ls-tree", "-r", "-z", "--name-only", cp.checkpoint(sid, turn)["sha"]).out.split("\0")
                assert set(there) - {""} <= set(after)
                assert [name for name in sorted(ignored) if after.get(name) != before.get(name)] == []
                commit_before = sh(ws, "rev-parse", "HEAD")
            seen.add("refused" if refused else "undone" if fails else "through")
            for name in ignored:
                if (ws / name).is_file() and not name.endswith(".gitignore"):       # one of those can name itself
                    write(ws, {name: "password = made-up-horse\n"})
            assert saved_since(ws, commit_before) & ignored == set()
        assert len(seen) > 1
        await m.stop()

    asyncio.run(body())
