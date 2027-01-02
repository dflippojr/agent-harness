"""What checkpoints, rewinds and forks do with files that the repository tracks although `.gitignore` names them (#1383): they
are kept like any other tracked file. Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
from pathlib import Path

import pytest

from harness import checkpoints
from harness.manager import HarnessError, Manager

from host_git import needs_host_git
from test_checkpoints import two_edits
from test_phase3 import finished, project_cfg
from test_rewind_ignored_files import checkpoint, failing, files, listed, saved_since
from test_unfinished_merge import commit, everything, merged, notes, on_main, restart, sh, source, write
from test_unfinished_merge import plain_git  # noqa: F401 - a fixture that every test here uses

pytestmark = needs_host_git

FORK = "Fork from that checkpoint instead"       # the only way out that a refusal names
RULES = "made.txt\nbuild/\n*.gen\n.env\n"


def add(ws: Path, files_: dict, message: str = "") -> None:
    """Write files and track them, whatever the rules say; with a `message`, commit too."""
    write(ws, files_)
    sh(ws, "add", "-f", "--", *files_)
    if message:
        sh(ws, "commit", "-qm", message)


async def session(tmp_path: Path):
    """A finished session of a repository that tracks two files which its rules name."""
    src = source(tmp_path)
    add(src, {".gitignore": RULES, "made.txt": "zero\n", "build/kept.js": "zero\n"}, "made files")
    m = Manager(project_cfg(tmp_path, str(src)), chat=two_edits())
    await m.start(maintenance=False)
    s = await finished(m, m.create("go", project="proj")["id"])
    return m, s["id"], Path(s["workspace"]), src


def in_checkpoint(m: Manager, sid: str, turn: int) -> set[str]:
    cp = m.runner.checkpointer
    store = cp.store(m.db.sessions.get_session(sid))
    return set(store._git(None, None, "ls-tree", "-r", "-z", "--name-only", cp.checkpoint(sid, turn)["sha"]).out.split("\0")) - {""}


def as_before_the_change(m: Manager, sid: str, turn: int, lacks: list[str]) -> None:
    """Make a checkpoint what it was before #1383: without the files `lacks`, which are ignored, and with the message of then."""
    cp = m.runner.checkpointer
    session_row, row = m.db.sessions.get_session(sid), cp.checkpoint(sid, turn)
    store, ws = cp.store(session_row), Path(session_row["workspace"])
    index = store.base / "test-index"
    store._git(None, index, "read-tree", row["sha"])
    there = sorted(in_checkpoint(m, sid, turn).intersection(lacks))
    if there:
        store._git(ws, index, "update-index", "--force-remove", "-z", "--stdin", input_="\0".join(there) + "\0")
    message = f"checkpoint {turn}\n\nHarness-Session: {sid}\nHarness-Turn: {turn}\nHead: {row['head']}\nBranch: {row['branch']}\n"
    sha = store._git(None, None, "commit-tree", store._git(None, index, "write-tree").out.strip(), input_=message).out.strip()
    index.unlink()
    store._git(None, None, "update-ref", checkpoints.ref_name(sid, turn), sha)
    m.db.sessions.add_checkpoint(sid, turn, sha, row["head"], row["branch"], row["event_seq"])


# ------------------------------------------------------------------------------------------------ the two cases of the issue

def test_merge_keeps_what_others_changed_in_such_a_file_after_a_rewind_back_and_forward(tmp_path):
    async def body():
        m, sid, ws, src = await session(tmp_path)
        add(src, {"made.txt": "from others\n"}, "theirs")
        sh(ws, "fetch", "-q", "origin")
        sh(ws, "merge", "-q", "--no-edit", "origin/main")
        assert (ws / "made.txt").read_text() == "from others\n" and notes(ws) == {}
        turn = checkpoint(m, sid)
        await m.rewind(sid, 1)
        assert notes(ws) == {}
        back = (ws / "made.txt").read_text()
        sh(ws, "checkout", "--", "made.txt")
        await m.rewind(sid, turn)
        assert notes(ws) == {}
        forward = (ws / "made.txt").read_text()
        write(ws, {"own.txt": "x\n"})
        assert "squash-merged" in await merged(m, sid)
        assert (on_main(src, "made.txt"), on_main(src, "own.txt")) == ("from others", "x")
        assert (back, forward) == ("zero\n", "from others\n")
        await m.stop()

    asyncio.run(body())


def test_a_rewind_puts_such_a_file_back(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        add(ws, {"made.txt": "one\n"}, "one")
        turn = checkpoint(m, sid)
        add(ws, {"made.txt": "two\n"}, "two")
        await m.rewind(sid, turn)
        assert (ws / "made.txt").read_text() == "one\n" and sh(ws, "status", "--porcelain") == ""
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ back and forward

def nothing(ws):
    """The file is as committed."""


def changed(ws):
    write(ws, {"made.txt": "local\n"})


def committed(ws):
    add(ws, {"made.txt": "later\n"}, "later")


def deleted(ws):
    write(ws, {"made.txt": None})


def deleted_beside_an_ignored_one(ws):
    write(ws, {"build/kept.js": None, "build/out": "1\n"})


def deleted_in_a_commit(ws):
    write(ws, {"made.txt": None})
    sh(ws, "commit", "-qam", "gone")


def another_one(ws):
    """Tracked, and there, only since then."""
    add(ws, {"sub/new.gen": "1\n"}, "another")


def another_one_staged(ws):
    add(ws, {"new.gen": "1\n"})


def a_link(ws):
    write(ws, {"made.txt": None})
    (ws / "made.txt").symlink_to("app.py")


def one_that_can_run(ws):
    (ws / "made.txt").chmod(0o755)


def a_folder(ws):
    write(ws, {"made.txt": None})
    add(ws, {"made.txt/in": "1\n"})
    sh(ws, "commit", "-qam", "a folder")


def no_rule(ws):
    write(ws, {".gitignore": "*.gen\n", "made.txt": "without a rule\n"})


def a_rule_for_another(ws):
    write(ws, {".gitignore": RULES + "app.py\n", "app.py": "VALUE = 7\n"})


def rules_that_name_themselves(ws):
    add(ws, {".gitignore": RULES + ".gitignore\n", "made.txt": "named\n"}, "rules")


def changed_beside_it(ws):
    write(ws, {"build/kept.js": "back\n"})


LATER = [committed, changed, deleted, deleted_in_a_commit, another_one, another_one_staged, a_link, one_that_can_run, a_folder, no_rule,
         a_rule_for_another, rules_that_name_themselves]
EARLIER = [*((then, committed) for then in (changed, deleted, a_link, one_that_can_run, no_rule)),
           (deleted_beside_an_ignored_one, changed_beside_it)]


@pytest.mark.parametrize(("then", "now"), [*((nothing, now) for now in LATER), *EARLIER], ids=lambda case: case.__name__)
def test_a_rewind_back_and_forward_gives_the_files_of_each_checkpoint(tmp_path, then, now):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        then(ws)
        one, at_one = checkpoint(m, sid), files(ws)
        now(ws)
        two, at_two = checkpoint(m, sid), files(ws)
        assert at_one != at_two
        await m.rewind(sid, one)
        assert files(ws) == at_one
        await m.rewind(sid, two)
        assert files(ws) == at_two
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("at", ["files", "record"])
@pytest.mark.parametrize("now", LATER, ids=lambda case: case.__name__)
def test_an_undone_rewind_leaves_such_a_file_as_it_was(tmp_path, monkeypatch, now, at):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        now(ws)
        before, git = files(ws), everything(ws)
        with failing(monkeypatch, at), pytest.raises(HarnessError, match="nothing was rewound"):
            await m.rewind(sid, turn)
        assert files(ws) == before and everything(ws) == git and sid not in m.unsettled
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ files that aren't tracked

def test_ignored_files_that_arent_tracked_are_neither_stored_nor_counted_nor_removed(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        store = cp.store(m.db.sessions.get_session(sid))
        one = checkpoint(m, sid)
        counted = store.files, store.bytes
        ignored = {"build/out.bin": b"\0" * 300_000, ".env": "password = made-up-horse\n", "a.gen": "1\n"}
        write(ws, ignored)
        two = checkpoint(m, sid)
        assert (store.files, store.bytes) == counted and in_checkpoint(m, sid, two) == in_checkpoint(m, sid, one)
        assert {"made.txt", "build/kept.js"} <= in_checkpoint(m, sid, two)
        objects = store._git(None, None, "cat-file", "--batch-all-objects", "--batch-check=%(objectsize)").out.split()
        assert max(map(int, objects)) < 300_000
        write(ws, {"a.gen": "2\n", "made.txt": "later\n"})
        await m.rewind(sid, one)
        assert (ws / "a.gen").read_text() == "2\n" and (ws / "made.txt").read_text() == "zero\n"
        assert (ws / ".env").read_text() == "password = made-up-horse\n" and (ws / "build/out.bin").stat().st_size == 300_000
        assert saved_since(ws, sh(ws, "rev-parse", "HEAD")) == set()
        await m.stop()

    asyncio.run(body())


def test_a_file_that_was_there_and_ignored_stays_when_it_was_tracked_only_later(tmp_path):
    """The checkpoint didn't store it, and the rewind doesn't remove it."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {".env": "password = made-up-horse\n", "sub/a.gen": "1\n"})
        turn = checkpoint(m, sid)
        add(ws, {".env": "password = made-up-horse\n", "sub/a.gen": "1\n", "sub/b.gen": "1\n"}, "by mistake")
        await m.rewind(sid, turn)
        assert (ws / ".env").read_text() == "password = made-up-horse\n" and (ws / "sub/a.gen").exists()
        assert not (ws / "sub/b.gen").exists()          # that one wasn't there
        assert saved_since(ws, sh(ws, "rev-parse", "HEAD")) == set()
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("way", ["delete it", "git rm --cached"])
def test_a_file_in_a_folder_that_was_ignored_as_a_whole_refuses_the_rewind(tmp_path, way):
    """The checkpoint knows of the folder only. Without the file, or when git doesn't track it, the rewind goes through."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"sub/build/out": "1\n"})
        turn = checkpoint(m, sid)
        add(ws, {"sub/build/new.js": "1\n"}, "another")
        before, git = files(ws), everything(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: .*'sub/build/new.js'") as error:
            await m.rewind(sid, turn)
        assert error.value.status == 409 and FORK in str(error.value)
        assert files(ws) == before and everything(ws) == git
        if way == "delete it":
            write(ws, {"sub/build/new.js": None})
        else:
            sh(ws, "rm", "-q", "--cached", "sub/build/new.js")
        await m.rewind(sid, turn)
        assert (ws / "sub/build/new.js").exists() == (way != "delete it") and (ws / "sub/build/out").exists()
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ checkpoints from before

def test_a_checkpoint_from_before_refuses_when_the_file_isnt_as_in_its_commit(tmp_path):
    """It can't tell how the file was. The answer names the file, and when that is as in the commit the rewind goes through."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        as_before_the_change(m, sid, turn, ["made.txt", "build/kept.js"])
        for later in (committed, changed, deleted):
            later(ws)
            before, git = files(ws), everything(ws)
            with pytest.raises(HarnessError, match="nothing was rewound: .*'made.txt'") as error:
                await m.rewind(sid, turn)
            head = m.runner.checkpointer.checkpoint(sid, turn)["head"]
            assert error.value.status == 409 and FORK in str(error.value)
            assert "kept.js" not in str(error.value) and files(ws) == before and everything(ws) == git
        sh(ws, "checkout", head[:12], "--", "made.txt")
        write(ws, {"app.py": "VALUE = 9\n"})
        await m.rewind(sid, turn)
        assert (ws / "made.txt").read_text() == "zero\n" and sh(ws, "status", "--porcelain") == ""
        assert (ws / "app.py").read_text() == "VALUE = 2\n" and (ws / "build/kept.js").read_text() == "zero\n"
        await m.stop()

    asyncio.run(body())


def test_a_checkpoint_from_before_doesnt_take_such_a_file_away_when_the_rule_is_gone(tmp_path):
    """Its own rules name the file, so that it lacks the file doesn't say that it wasn't there."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        as_before_the_change(m, sid, turn, ["made.txt", "build/kept.js"])
        add(ws, {".gitignore": "*.gen\n"}, "fewer rules")
        await m.rewind(sid, turn)
        assert (ws / "made.txt").read_text() == (ws / "build/kept.js").read_text() == "zero\n"
        assert sh(ws, "status", "--porcelain") == ""
        await m.stop()

    asyncio.run(body())


def test_a_checkpoint_from_before_refuses_for_a_file_that_was_tracked_only_later(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        as_before_the_change(m, sid, turn, ["made.txt", "build/kept.js"])
        add(ws, {"new.gen": "1\n"}, "another")
        before = files(ws)
        with pytest.raises(HarnessError, match="nothing was rewound: .*'new.gen'"):
            await m.rewind(sid, turn)
        assert files(ws) == before
        write(ws, {"new.gen": None})
        await m.rewind(sid, turn)
        await m.stop()

    asyncio.run(body())


def test_a_checkpoint_from_before_knows_what_its_own_rules_dont_name(tmp_path):
    """A rule is newer: the checkpoint has each file that was there, and lacks the others because they weren't."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"notes.txt": None})
        turn, at_turn = checkpoint(m, sid), files(ws)
        as_before_the_change(m, sid, turn, ["made.txt", "build/kept.js"])
        add(ws, {".gitignore": RULES + "*.txt\n", "notes.txt": "back\n", "new.txt": "1\n", "extra.txt": "2\n"}, "more rules")
        await m.rewind(sid, turn)
        assert files(ws) == at_turn
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ forks and the rest

@pytest.mark.parametrize("old", [False, True], ids=["", "from before"])
def test_a_fork_has_such_files_as_they_were_at_the_checkpoint(tmp_path, old):
    """From a checkpoint from before, as in its commit."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"made.txt": "local\n", "build/kept.js": None, "build/out": "ignored\n", "a.gen": "ignored\n"})
        turn = checkpoint(m, sid)
        if old:
            as_before_the_change(m, sid, turn, ["made.txt"])
        write(ws, {"made.txt": "later\n"})
        fork = Path((await finished(m, (await m.fork(sid, turn, "go on"))["id"]))["workspace"])
        got = files(fork)
        assert {"a.gen", "build/out"}.isdisjoint(got)
        if old:
            assert (got["made.txt"], got["build/kept.js"]) == (("file", b"zero\n"), ("file", b"zero\n"))
        else:
            assert got["made.txt"] == ("file", b"local\n") and "build/kept.js" not in got
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("old", [False, True], ids=["new", "from before"])
def test_a_fork_works_when_the_checkpoint_has_other_rules_than_its_commit(tmp_path, old):
    """A file that the rules of the commit name and those of the checkpoint don't was deleted then, and the checkpoint says so."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {".gitignore": "*.gen\n", "made.txt": None, "app.py": "VALUE = 5\n"})
        turn = checkpoint(m, sid)
        if old:
            as_before_the_change(m, sid, turn, [])
        before, git = files(ws), everything(ws)
        fork = Path((await finished(m, (await m.fork(sid, turn, "go on"))["id"]))["workspace"])
        assert not (fork / "made.txt").exists()
        assert (fork / "app.py").read_text() == "VALUE = 5\n" and (fork / ".gitignore").read_text() == "*.gen\n"
        assert files(ws) == before and everything(ws) == git
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("old", [False, True], ids=["new", "from before"])
def test_a_fork_keeps_a_file_that_only_the_rules_of_the_checkpoint_name(tmp_path, old):
    """Not those of its commit, which are in force while the fork is made. A checkpoint from before can't tell how it was."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {".gitignore": f"{RULES}app.py\n", "app.py": "VALUE = 5\n"})
        turn = checkpoint(m, sid)
        if old:
            as_before_the_change(m, sid, turn, ["app.py", "made.txt", "build/kept.js"])
        committed_text = sh(ws, "show", "HEAD:app.py") + "\n"
        fork = Path((await finished(m, (await m.fork(sid, turn, "go on"))["id"]))["workspace"])
        assert (fork / "app.py").read_text() == (committed_text if old else "VALUE = 5\n")
        await m.stop()

    asyncio.run(body())


def uncommitted_rules_that_name_themselves(ws: Path) -> list[str]:
    write(ws, {".gitignore": f"{RULES}.gitignore\n"})
    return [".gitignore", "made.txt", "build/kept.js"]


def untracked_rules_in_a_folder(ws: Path) -> list[str]:
    add(ws, {"data/kept.txt": "zero\n"}, "data")
    write(ws, {"data/.gitignore": "*\n", "data/cache": "1\n"})
    return ["data/kept.txt", "made.txt", "build/kept.js"]


@pytest.mark.parametrize("how", ["from before", "no readable index", "new"])
@pytest.mark.parametrize("rules", [uncommitted_rules_that_name_themselves, untracked_rules_in_a_folder])
def test_merge_of_a_fork_keeps_the_files_that_rules_named_which_the_checkpoint_lacks(tmp_path, rules, how):
    """The rule file names itself, so a checkpoint that doesn't say what was ignored lacks it as well as the files."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        lacks, index = rules(ws), (ws / ".git" / "index").read_bytes()
        write(ws, {"app.py": "VALUE = 5\n", "notes.txt": None})
        if how == "no readable index":
            (ws / ".git" / "index").write_bytes(b"no index")
        turn = checkpoint(m, sid)
        (ws / ".git" / "index").write_bytes(index)
        if how == "from before":
            as_before_the_change(m, sid, turn, lacks)
        write(ws, {lacks[1 if lacks[0] == ".gitignore" else 0]: "later\n"})
        before, git = files(ws), everything(ws)
        if how != "new":
            with pytest.raises(HarnessError, match=FORK):
                await m.rewind(sid, turn)
        s = await finished(m, (await m.fork(sid, turn, "go on"))["id"])
        fork = Path(s["workspace"])
        assert all((fork / name).is_file() for name in lacks)
        assert (fork / "app.py").read_text() == "VALUE = 5\n"
        # Deleted then. Without a word on what the rules of the commit said then, nobody knows, and the fork has it.
        assert (fork / "notes.txt").exists() == (how != "new" and lacks[0] == ".gitignore")
        assert not (fork / "data" / "cache").exists() and files(ws) == before and everything(ws) == git
        write(fork, {"own.txt": "x\n"})
        assert "squash-merged" in await merged(m, s["id"])
        assert [on_main(src, name) for name in lacks if name != ".gitignore"] == ["zero"] * (len(lacks) - (".gitignore" in lacks))
        assert on_main(src, ".gitignore") and on_main(src, "own.txt") == "x"
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("now", ["*.gen\n.gitignore\n", ".gitignore\n", None])
def test_what_a_tracked_rule_file_says_now_isnt_taken_for_what_it_said_then(tmp_path, now):
    """It names itself, then and now, but not the same files. None: it is gone."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        turn = old(m, sid, uncommitted_rules_that_name_themselves(ws))
        write(ws, {".gitignore": now})
        before = files(ws)
        with pytest.raises(HarnessError, match=f"nothing was rewound: .*'.gitignore'.* {FORK}"):
            await m.rewind(sid, turn)
        assert files(ws) == before
        s = await finished(m, (await m.fork(sid, turn, "go on"))["id"])
        fork = Path(s["workspace"])
        assert (fork / "made.txt").read_text() == (fork / "build" / "kept.js").read_text() == "zero\n"
        write(fork, {"own.txt": "x\n"})
        assert "squash-merged" in await merged(m, s["id"])
        assert (on_main(src, "made.txt"), on_main(src, "build/kept.js"), on_main(src, "own.txt")) == ("zero", "zero", "x")
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("changed_since", [False, True])
def test_a_rewind_doesnt_take_files_away_when_the_rules_that_named_themselves_dont_any_more(tmp_path, changed_since):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = old(m, sid, uncommitted_rules_that_name_themselves(ws))
        write(ws, {".gitignore": RULES, "app.py": "VALUE = 70\n"})
        if changed_since:       # no other ignored file is there, which would refuse the rewind by itself
            write(ws, {"made.txt": "only copy\n"})
            with pytest.raises(HarnessError, match=f"nothing was rewound: .*'made.txt'.* {FORK}"):
                await m.rewind(sid, turn)
        else:
            write(ws, {"build/out": "ignored\n"})
            await m.rewind(sid, turn)
            assert (ws / "build" / "out").read_text() == "ignored\n"
        assert {".gitignore", "made.txt", "build/kept.js"} <= files(ws).keys()
        assert (ws / "made.txt").read_text() == ("only copy\n" if changed_since else "zero\n")
        assert (ws / "app.py").read_text() == ("VALUE = 70\n" if changed_since else "VALUE = 2\n")
        await m.stop()

    asyncio.run(body())


def test_a_rule_file_that_is_newer_than_the_checkpoint_says_nothing_about_it(tmp_path):
    """Git tracks it since, so a file that it names now and the checkpoint lacks wasn't there. A fork goes by the same."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = old(m, sid)
        at_turn = files(ws)
        add(ws, {"sub/.gitignore": "*.new\n", "sub/a.new": "1\n"}, "more rules")
        fork = Path((await finished(m, (await m.fork(sid, turn, "go on"))["id"]))["workspace"])
        assert not (fork / "sub").exists()
        await m.rewind(sid, turn)
        assert files(ws) == at_turn
        await m.stop()

    asyncio.run(body())


def test_such_a_file_counts_toward_the_quota(tmp_path, monkeypatch):
    """A new version that would bring the account over its quota is not kept, as with any other file."""
    from harness.fileops import dir_size

    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        row = m.db.sessions.get_session(sid)
        store = cp.store(row)
        size = dir_size(store.base)
        monkeypatch.setattr(cp, "_quota", lambda _s: ("member1", size + 100_000))
        monkeypatch.setattr("harness.storage.account_usage_bytes", lambda _cfg, _uid: dir_size(store.base))
        write(ws, {"a.gen": os.urandom(200_000)})       # not tracked
        assert checkpoint(m, sid)
        write(ws, {"made.txt": os.urandom(200_000)})
        taken = cp.take(sid)
        assert taken == {"status": "skipped", "reason": "the account is over its disk quota"}
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("old", [False, True], ids=["", "from before"])
def test_the_next_start_knows_a_rewind_that_was_complete_when_the_server_ended(tmp_path, monkeypatch, old):
    """It compares the files with the checkpoint, such files too. One that is complete doesn't hold the session up."""
    class Cut(BaseException):
        """The Server ends here: nothing after it runs."""

    async def body(m, sid, ws, turn):
        cp, real = m.runner.checkpointer, checkpoints.Store.restore

        def cut(*args):
            real(*args)
            raise Cut
        with monkeypatch.context() as broken:
            broken.setattr(checkpoints.Store, "restore", cut)
            with pytest.raises(Cut):
                cp.restore(sid, turn)
        m.db.sessions.update_session(sid, turn_seq=turn)
        await m.stop()
        m = restart(m)
        await m.start(maintenance=False)
        unsettled = sid in m.unsettled
        await m.stop()
        return unsettled

    async def run():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"made.txt": "local\n"} if not old else {"app.py": "VALUE = 8\n"})
        turn = checkpoint(m, sid)
        if old:
            as_before_the_change(m, sid, turn, ["made.txt", "build/kept.js"])
        write(ws, {"app.py": "VALUE = 9\n", **({} if old else {"made.txt": "later\n"})})
        assert not await body(m, sid, ws, turn)

    asyncio.run(run())


# ------------------------------------------------------------------------------------------------ the workspace's index

@pytest.mark.parametrize("form", ["4", "3"])
def test_an_index_in_another_form_is_read_too(tmp_path, form):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        if form == "4":
            sh(ws, "update-index", "--index-version", "4")
        else:
            write(ws, {"later.txt": "1\n"})
            sh(ws, "add", "-N", "later.txt")
        add(ws, {"new.gen": "1\n"})
        turn = checkpoint(m, sid)
        assert {"made.txt", "build/kept.js", "new.gen"} <= in_checkpoint(m, sid, turn)
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("how", ["damaged", "split", "SHA-256"])
def test_a_checkpoint_without_a_readable_index_doesnt_claim_to_have_such_files(tmp_path, how):
    """It is taken all the same, and a rewind to it is refused as one to a checkpoint from before."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        index = (ws / ".git" / "index").read_bytes()
        if how == "split":      # the harness's git doesn't read the other half
            sh(ws, "update-index", "--split-index")
        elif how == "damaged":
            (ws / ".git" / "index").write_bytes(b"no index")
        else:
            files = sh(ws, "ls-files").split()
            (ws / ".git").rename(tmp_path / "git")
            sh(ws, "init", "-q", "--object-format=sha256")
            sh(ws, "add", "-f", *files)
            sh(ws, "commit", "-qm", "one")
        turn = checkpoint(m, sid)
        cp = m.runner.checkpointer
        said = cp.store(m.db.sessions.get_session(sid))._git(None, None, "cat-file", "-p", cp.checkpoint(sid, turn)["sha"]).out
        assert "Harness-Turn: " in said and "Ignored: " not in said
        if how == "SHA-256":
            shutil.rmtree(ws / ".git")
            (tmp_path / "git").rename(ws / ".git")
        (ws / ".git" / "index").write_bytes(index)
        write(ws, {"made.txt": "later\n"})
        with pytest.raises(HarnessError, match="nothing was rewound: .*'made.txt'"):
            await m.rewind(sid, turn)
        assert (ws / "made.txt").read_text() == "later\n"
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("checksum", [True, False], ids=["", "skipHash"])
@pytest.mark.parametrize("ids", ["sha1", "sha256"])
@pytest.mark.parametrize("form", ["no entry", "one entry", "version 2", "version 3", "extensions", "version 4"])
def test_the_names_of_tracked_files_are_read_from_an_index_with_sha1_ids_only(tmp_path, monkeypatch, form, ids, checksum):
    """Without a process where the checksum shows the ids, and with one where the settings have to say it."""
    ws = tmp_path / "ws"
    ws.mkdir()
    sh(ws, "init", "-q", f"--object-format={ids}")
    sh(ws, "config", "index.skipHash", "false" if checksum else "true")
    sh(ws, "config", "index.recordEndOfIndexEntries", "true" if form == "extensions" else "false")
    names = {"no entry": [], "one entry": ["a"]}.get(form, ["a", "b c", "d/e.txt", "d/f/g", "\u00fc" * 9, "long" * 40])
    # With SHA-256, git takes the id of this content for names where it isn't told of the ids. With another it may fail.
    write(ws, dict.fromkeys([*names, "other"], "0 0\n"))
    sh(ws, "add", "other", *names)
    if form == "extensions":
        sh(ws, "commit", "-qm", "one")
        sh(ws, "update-index", "--force-untracked-cache")
        sh(ws, "status")
    elif form == "version 3":
        write(ws, {"later": "1\n"})
        sh(ws, "add", "-N", "later")
        names = [*names, "later"]
    elif form == "version 4":
        sh(ws, "update-index", "--index-version=4")
    sh(ws, "rm", "-q", "--cached", "-f", "other")
    raw = (ws / ".git" / "index").read_bytes()
    assert raw[7] == {"version 3": 3, "version 4": 4}.get(form, 2)
    assert form != "extensions" or b"UNTR" in raw and b"EOIE" in raw
    calls, real = [], checkpoints.projects.subprocess.run
    monkeypatch.setattr(checkpoints.projects.subprocess, "run", lambda command, **options: calls.append(command) or real(command, **options))
    if ids == "sha256":
        with pytest.raises(checkpoints.GitError):
            checkpoints.tracked_files(ws)
        return
    assert checkpoints.tracked_files(ws) == {*names}
    if form != "version 4":
        assert ["config" in command for command in calls] == ([True] if raw[-20:] == bytes(20) else [])
    (ws / ".git" / "index").write_bytes(raw[:-20] + bytes(20))
    (ws / ".git" / "config").write_text("[no")       # nobody can say what the ids are
    with pytest.raises(checkpoints.GitError):
        checkpoints.tracked_files(ws)


def test_a_checkpoint_starts_no_git_in_the_workspace_for_this(tmp_path, monkeypatch):
    """It is taken after each turn, and such a call costs several processes. Where a folder is ignored as a
    whole, one is made."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        calls, real = [], checkpoints.projects.git
        monkeypatch.setattr(checkpoints.projects, "git", lambda *args, **options: calls.append(args) or real(*args, **options))
        write(ws, {"made.txt": "local\n"})
        turn = checkpoint(m, sid)
        assert calls == [] and "made.txt" in in_checkpoint(m, sid, turn)
        write(ws, {"node_modules/a.js": "1\n", ".gitignore": RULES + "node_modules/\n"})
        checkpoint(m, sid)
        write(ws, {"made.txt": "again\n"})
        checkpoint(m, sid)
        assert len(calls) == 2
        await m.stop()

    asyncio.run(body())


def test_a_kept_index_drops_such_a_file_when_it_isnt_tracked_any_more(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        assert "made.txt" in in_checkpoint(m, sid, checkpoint(m, sid))
        sh(ws, "rm", "-q", "--cached", "made.txt")
        assert "made.txt" not in in_checkpoint(m, sid, checkpoint(m, sid))
        sh(ws, "add", "-f", "made.txt")
        assert "made.txt" in in_checkpoint(m, sid, checkpoint(m, sid))
        await m.stop()

    asyncio.run(body())


def test_a_tracked_file_in_a_folder_that_became_a_repository(tmp_path):
    """The workspace's repository still tracks `build/kept.js`; a rule in the new repository names another one that it tracks."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        add(ws, {"lib/k": "zero\n"}, "a file in a folder")
        for folder, name in (("build", "kept.js"), ("lib", "k")):
            sh(ws / folder, "init", "-q")
            commit(ws / folder, {".gitignore": f"{name}\n", "own.txt": "1\n"}, "in the clone")
        turn = checkpoint(m, sid)
        write(ws, {"build/kept.js": "later\n", "lib/k": "later\n"})
        await m.rewind(sid, turn)
        assert (ws / "build/kept.js").read_text() == (ws / "lib/k").read_text() == "zero\n"
        assert listed(ws / "lib", "ls-files", "-z") == {".gitignore", "own.txt"}
        await m.stop()

    asyncio.run(body())


def test_a_checkpoint_leaves_nothing_beside_its_store(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        deleted_beside_an_ignored_one(ws)
        checkpoint(m, sid)
        store = m.runner.checkpointer.store(m.db.sessions.get_session(sid))
        assert sorted(path.name for path in store.base.iterdir()) == ["context", "index", "repo.git"]
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("rules", ["*.gen\n", "*.gen\nsub\n", "sub/\n"])
@pytest.mark.parametrize("target", ["outside", "inside", "nowhere"])
def test_nothing_is_read_through_a_link_in_the_place_of_the_folder(tmp_path, monkeypatch, target, rules):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        add(ws, {".gitignore": rules, "sub/a.gen": "one\n"}, "one in a folder")
        write(ws, {"sub/a.gen": "changed\n"})
        first, before = checkpoint(m, sid), files(ws)
        at = {"outside": tmp_path / "host", "inside": ws / "other", "nowhere": tmp_path / "missing"}[target]
        if target != "nowhere":
            write(at, {"a.gen": "not the workspace's\n"})
        (ws / "sub/a.gen").unlink()
        (ws / "sub").rmdir()
        (ws / "sub").symlink_to(at)
        second, linked = checkpoint(m, sid), files(ws)
        assert not [path for path in in_checkpoint(m, sid, second) if path.startswith("sub/")]
        store = m.runner.checkpointer.store(m.db.sessions.get_session(sid))
        kept = store._git(None, None, "cat-file", "--batch-all-objects", "--batch").out
        assert "not the workspace's" not in kept or target == "inside"
        with failing(monkeypatch, "record"), pytest.raises(HarnessError):
            await m.rewind(sid, first)
        assert files(ws) == linked and os.readlink(ws / "sub") == str(at)
        if rules.endswith("\nsub\n"):       # the rule names the link too: an ignored file of somebody's, and in the way
            with pytest.raises(HarnessError, match="'sub', which git ignores, is in the way"):
                await m.rewind(sid, first)
            (ws / "sub").unlink()
        await m.rewind(sid, first)
        assert {path: text for path, text in files(ws).items() if not path.startswith("other/")} == before
        assert target != "outside" or (at / "a.gen").read_text() == "not the workspace's\n"
        await m.rewind(sid, second)
        assert not (ws / "sub").is_dir() or (ws / "sub").is_symlink()
        got = Path((await m.fork(sid, second, "go on"))["workspace"])
        assert not (got / "sub").exists() or (got / "sub").is_symlink()
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("instead", ["a link", "a file"])
def test_a_checkpoint_from_before_knows_that_such_a_file_wasnt_in_a_folder_that_wasnt_there(tmp_path, instead):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        (ws / "build/kept.js").unlink()
        (ws / "build").rmdir()
        if instead == "a link":
            (ws / "build").symlink_to("notes.txt")
        else:
            write(ws, {"build": "a file\n"})
        turn, before = checkpoint(m, sid), files(ws)
        as_before_the_change(m, sid, turn, ["build/kept.js"])
        (ws / "build").unlink()
        sh(ws, "checkout", "--", "build/kept.js")
        await m.rewind(sid, turn)
        assert files(ws) == before
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("command", [("rm", "-q", "build/kept.js"), ("mv", "build/kept.js", "src.js"), ("mv", "build/kept.js", "b.gen")])
@pytest.mark.parametrize("later", ["another file changed", "put back", "committed and made again", "committed"])
def test_a_file_that_was_taken_out_with_git_rm_beside_an_ignored_one_stays_away(tmp_path, command, later):
    """`git rm` and `git mv`, not committed when the checkpoint is taken: the index doesn't have the file, and the commit does."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        write(ws, {"build/out": "ignored\n"})
        sh(ws, *command)
        turn, before = checkpoint(m, sid), files(ws)
        if later == "another file changed":
            write(ws, {"app.py": "VALUE = 70\n"})
        elif later == "put back":
            sh(ws, "checkout", "HEAD", "--", "build/kept.js")
        else:
            sh(ws, "commit", "-qm", "without it")
            if later != "committed":
                add(ws, {"build/kept.js": "new\n"}, "and with it")
        await m.rewind(sid, turn)
        assert files(ws) == before
        got = Path((await m.fork(sid, turn, "go on"))["workspace"])
        assert not (got / "build/kept.js").exists()
        await merged(m, sid)
        assert on_main(src, "build/kept.js") == ""
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("instead", ["a folder", "a link above"])
@pytest.mark.parametrize("later", ["put back", "changed"])
def test_a_file_whose_place_something_else_took_in_an_ignored_folder_wasnt_there(tmp_path, instead, later):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        add(ws, {"build/in/k.js": "zero\n"}, "one deeper")
        name = "build/kept.js" if instead == "a folder" else "build/in/k.js"
        write(ws, {"build/out": "ignored\n", "build/other/k.js": "ignored\n"})
        sh(ws, "rm", "-q", "--cached", "build/kept.js", "build/in/k.js")
        write(ws, {"build/kept.js": None, "build/in/k.js": None})
        if instead == "a folder":
            write(ws, {"build/kept.js/x": "ignored\n"})
        else:
            (ws / "build/in").rmdir()
            (ws / "build/in").symlink_to("other")
        turn = checkpoint(m, sid)
        if instead == "a folder":
            (ws / "build/kept.js/x").unlink()
            (ws / "build/kept.js").rmdir()
        else:
            (ws / "build/in").unlink()
        sh(ws, "checkout", "HEAD", "--", name)
        if later == "changed":
            write(ws, {name: "new\n"})
        await m.rewind(sid, turn)
        assert not (ws / name).exists() and (ws / "build/out").exists()
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("much", ["names", "bytes"])
@pytest.mark.parametrize("later", ["another file changed", "put back"])
def test_too_many_ignored_names_dont_put_a_checkpoint_out_of_reach(tmp_path, monkeypatch, later, much):
    """It doesn't keep the names then, and is judged by its own rules, which don't name `notes.txt`."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        for limit, most in {"names": (("_LOOK_MOST", 5), ("_NAMES_MOST", 5)), "bytes": (("_LINE_MOST", 200),)}[much]:
            monkeypatch.setattr(checkpoints, limit, most, raising=False)
        write(ws, {f"{at}{'x' * 40}.gen": "ignored\n" for at in range(9)})
        write(ws, {"notes.txt": None, "made.txt": "local\n"})
        turn, before = checkpoint(m, sid), files(ws)
        store = m.runner.checkpointer.store(m.db.sessions.get_session(sid))
        said = store._git(None, None, "cat-file", "commit", m.runner.checkpointer.checkpoint(sid, turn)["sha"]).out
        assert "Ignored: " not in said and "made.txt" in in_checkpoint(m, sid, turn)
        monkeypatch.undo()
        write(ws, {"app.py": "VALUE = 70\n", "made.txt": "later\n"})
        if later == "put back":
            sh(ws, "checkout", "--", "notes.txt")
        await m.rewind(sid, turn)
        assert files(ws) == before
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("line", ['[".env"', "{}", '{"new.gen": 1}', "5", "null", "[1]", "[[1]]", '"new.gen"', "", "[" * 100_000],
                         ids=lambda line: line[:12] or "nothing")
def test_a_line_that_isnt_a_list_of_names_says_nothing(tmp_path, line):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn, cp = checkpoint(m, sid), m.runner.checkpointer
        store, row = cp.store(m.db.sessions.get_session(sid)), cp.checkpoint(sid, turn)
        sha = store._git(None, None, "commit-tree", f"{row['sha']}^{{tree}}", input_=f"checkpoint\n\nIgnored: {line}\n").out.strip()
        m.db.sessions.add_checkpoint(sid, turn, sha, row["head"], row["branch"], row["event_seq"])
        add(ws, {"new.gen": "1\n"})
        with pytest.raises(HarnessError, match="nothing was rewound: .*'new.gen'"):
            await m.rewind(sid, turn)
        assert (ws / "new.gen").exists()
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ permissions

def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


@pytest.mark.parametrize("before", [0o600, 0o640, 0o644, 0o664, 0o400])
@pytest.mark.parametrize("fails", ["", "files", "record"])
def test_a_file_that_a_rewind_writes_again_keeps_who_can_read_and_write_it(tmp_path, monkeypatch, before, fails):
    """Ordinary files too. Never wider, not for a moment either: looked at as soon as git is done."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        names = [".env", "plain.key", "tool.sh"]
        add(ws, dict.fromkeys(names, "one\n"), "three more")
        (ws / "tool.sh").chmod(0o755)
        turn = checkpoint(m, sid)
        write(ws, {**dict.fromkeys(names, "two\n"), "new/key.gen": "new\n", "new/plain.key": "new\n"})
        sh(ws, "add", "-f", "new/key.gen")
        names += ["new/key.gen", "new/plain.key"]
        for name in names:
            (ws / name).chmod(before)
        folder, real, seen = mode(ws / "new"), checkpoints.Store._git, []

        def look(self, workspace, index, *args, **options):
            done = real(self, workspace, index, *args, **options)
            if "checkout-index" in args and workspace == ws:
                seen.extend((name, mode(ws / name)) for name in names if (ws / name).exists())
            return done
        monkeypatch.setattr(checkpoints.Store, "_git", look)
        if fails:
            with failing(monkeypatch, fails), pytest.raises(HarnessError):
                await m.rewind(sid, turn)
            assert {(ws / name).read_text() for name in names} == {"two\n", "new\n"}
            assert {mode(ws / name) for name in names} == {before} and mode(ws / "new") == folder
        else:
            await m.rewind(sid, turn)
            assert [(ws / name).read_text() for name in names[:3]] == ["one\n"] * 3 and not (ws / "new").exists()
            assert [mode(ws / name) for name in names[:3]] == [before, before, before | (before & 0o444) >> 2]
        assert seen and all(now & 0o666 & ~before == 0 for _, now in seen)
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("fails", ["files", "record"])
def test_a_folder_that_an_undone_rewind_makes_again_isnt_wider_than_it_was(tmp_path, monkeypatch, fails):
    """The files in it can be read by everybody, and only the folder keeps others out."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        add(ws, {"own/deep/key.gen": "new\n", "own/plain.key": "new\n"})
        (ws / "links").mkdir()
        (ws / "links/one.gen").symlink_to("../app.py")
        sh(ws, "add", "-f", "links/one.gen")
        for name in ("own", "own/deep", "links"):
            (ws / name).chmod(0o700)
        before = files(ws)
        with failing(monkeypatch, fails), pytest.raises(HarnessError):
            await m.rewind(sid, turn)
        assert files(ws) == before and [mode(ws / name) for name in ("own", "own/deep", "links")] == [0o700] * 3
        await m.stop()

    asyncio.run(body())


# What is at a path, at the checkpoint and now, and the permissions that it has now. A clone is a folder with a `.git`. "link above":
# the folder around it is a link by now.
KINDS = {"nothing": [0], "file": [0o600, 0o640, 0o644, 0o664, 0o755], "folder": [0o700, 0o711, 0o744, 0o750, 0o755, 0o775], "link": [0],
         "clone": [0o700, 0o755, 0o775], "empty clone": [0o700, 0o755], "link above": [0, 0o600, 0o666, 0o1700]}


def make(at: Path, kind: str, text: str, bits: int) -> None:
    if kind != "nothing":
        at.parent.mkdir(exist_ok=True)
    if kind == "file":
        at.write_text(text)
    elif kind == "link":
        at.symlink_to(text.strip())
    elif kind != "nothing":
        at.mkdir()
        if kind != "folder":
            sh(at.parent, "init", "-q", at.name)
        if kind != "empty clone":
            (at / f"{text.strip()}.in").write_text(text)
            (at / f"{text.strip()}.in").chmod(0o644)
    if bits:
        at.chmod(bits)
    if kind != "nothing":
        at.parent.chmod(0o700)


def make_link_above(at: Path, other: Path, bits: int) -> None:
    other.mkdir(parents=True)
    at.parent.symlink_to(other)
    if bits >> 9:
        (other / at.name).mkdir()
    elif bits:
        (other / at.name).write_text("other\n")
    if bits:
        (other / at.name).chmod(bits & 0o777)


def table(ws: Path, entries: list[str]) -> dict:
    """What is there by now: of each entry its kind and permissions, those of the folder around it, and of the files in it."""
    found = {}
    for entry in entries:
        if (ws / entry).parent.is_symlink():
            found |= {entry: "nothing", (ws / entry).parent.relative_to(ws).as_posix(): "link"}
            continue
        for path in (ws / entry, *sorted((ws / entry).glob("*.in")), (ws / entry).parent):
            there = os.lstat(path).st_mode if os.path.lexists(path) else 0
            found[path.relative_to(ws).as_posix()] = "nothing" if not there else "link" if stat.S_ISLNK(there) else \
                f"{'folder' if stat.S_ISDIR(there) else 'file'} {stat.S_IMODE(there):o}"
    return found


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077], ids="{:03o}".format)
@pytest.mark.parametrize("fails", ["", "files", "record"])
def test_the_permissions_of_whatever_takes_the_place_of_whatever(tmp_path, monkeypatch, fails, umask):
    """Each entry is alone in a folder that only its owner can enter, which goes and comes with it. What takes
    the place of another kind gets git's usual permissions, and a file no more of them than the folder had that was there."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cases = {f"{then}-{now}-{bits:o}/it".replace(" ", "_"): (then, now, bits)
                 for then in KINDS for now in KINDS for bits in KINDS[now] if then not in ("empty clone", "link above") and (then, now) != ("nothing",) * 2}
        for name, (then, _, _) in cases.items():
            make(ws / name, then, "then\n", 0)
        turn = checkpoint(m, sid)
        for name, (_, now, bits) in cases.items():
            if (ws / name).parent.exists():
                shutil.rmtree((ws / name).parent)
            if now == "link above":
                make_link_above(ws / name, tmp_path / "other" / name, bits)
            else:
                make(ws / name, now, "now\n", bits)
        before, wide, real, mkdir = table(ws, [*cases]), [], checkpoints.Store._git, os.mkdir

        def narrow(at: str) -> None:        # as soon as it is made
            for path, was in before.items():
                there = ws / path
                if (not at or at == str(there)) and " " in was and there.exists() and not there.is_symlink() \
                        and was[:4] == ("fold" if there.is_dir() else "file") and mode(there) & 0o666 & ~int(was.split()[1], 8):
                    wide.append((path, was, oct(mode(there))))

        def look(self, workspace, index, *args, **options):
            done = real(self, workspace, index, *args, **options)
            if "checkout-index" in args and workspace == ws:
                narrow("")
            return done

        def looked_at(path, *args, **options):
            mkdir(path, *args, **options)
            if str(path).startswith(f"{ws}/"):
                narrow(str(path))
        monkeypatch.setattr(checkpoints.Store, "_git", look)
        monkeypatch.setattr(os, "mkdir", looked_at)
        if fails:
            with failing(monkeypatch, fails), pytest.raises(HarnessError):
                await m.rewind(sid, turn)
            # A folder is made again with no more than the umask gives, and with what its owner needs to write in it.
            again = {name: f"folder {bits & ~umask | 0o700:o}" for name, (_, now, bits) in cases.items() if now == "folder"}
            assert table(ws, [*cases]) == before | again
        else:
            await m.rewind(sid, turn)
            want, file, folder = {}, f"file {0o666 & ~umask:o}", f"folder {0o777 & ~umask:o}"
            for name, (then, now, bits) in cases.items():
                around = name.rpartition("/")[0]
                held = "nothing" if then == "nothing" else folder if now in ("nothing", "link above") else "folder 700"
                if then == "file":
                    who = {0o700: 0o600, 0o711: 0o600, 0o744: 0o600, 0o750: 0o640, 0o755: 0o644, 0o775: 0o664}
                    want[name] = f"file {bits & 0o666:o}" if now == "file" else file if now in ("nothing", "link", "link above") \
                        else f"file {who[bits] & ~umask | 0o600:o}"
                elif then in ("folder", "clone"):
                    kept = f"folder {bits:o}" if "clone" in now else f"folder {bits & ~umask | 0o700:o}" if now == "folder" else folder
                    want |= {name: kept, f"{name}/then.in": file}
                else:
                    want[name] = then
                want[around] = held
            assert table(ws, [*cases]) == want
        assert wide == []
        await m.stop()

    usual = os.umask(umask)
    try:
        asyncio.run(body())
    finally:
        os.umask(usual)


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077], ids="{:03o}".format)
@pytest.mark.parametrize("fails", ["", "files", "record"])
def test_a_file_in_a_folder_that_is_made_again_gets_the_usual_permissions(tmp_path, monkeypatch, fails, umask):
    """One and two levels above the file."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cases = {f"{where}-{bits:o}/{below}it": (where, bits) for where in ("beside", "inside") for bits in KINDS["link above"]
                 for below in ("", "deep/")}
        top = {name: name.partition("/")[0] + ("-deep" if "deep" in name else "") for name in cases}
        names = [f"{top[name]}/{name.partition('/')[2]}" for name in cases]
        write(ws, dict.fromkeys(names, "then\n"))
        others = []
        for name, (where, bits) in zip(names, cases.values(), strict=True):
            other = (ws if where == "inside" else tmp_path) / "other" / name
            other.parent.mkdir(parents=True)
            (other.parent / "beside").write_text("other\n")
            if bits >> 9:
                write(other, {"in": "other\n"})
            elif bits:
                other.write_text("other\n")
            if bits:
                other.chmod(bits & 0o777)
            others.append(other)
        turn = checkpoint(m, sid)
        for name, other in zip(names, others, strict=True):
            first = name.partition("/")[0]
            shutil.rmtree(ws / first)
            (ws / first).symlink_to(other.parent.parent if "/deep/" in name else other.parent)
        links = {name.partition("/")[0]: os.readlink(ws / name.partition("/")[0]) for name in names}

        def there() -> list:
            roots = [tmp_path / "other", ws / "other"]
            return [(str(path), path.lstat().st_mode, path.read_text() if path.is_file() else "") for root in roots
                    for path in sorted(root.rglob("*"))]
        before = there()
        if fails:
            with failing(monkeypatch, fails), pytest.raises(HarnessError):
                await m.rewind(sid, turn)
            assert {name: os.readlink(ws / name) for name in links} == links
        else:
            await m.rewind(sid, turn)
            assert {name: oct(mode(ws / name)) for name in names} == dict.fromkeys(names, oct(0o666 & ~umask))
            folders = {at for name in names for at in (name.partition("/")[0], name.rpartition("/")[0])}
            assert {at: oct(mode(ws / at)) for at in folders} == dict.fromkeys(folders, oct(0o777 & ~umask))
            assert not any((ws / name).is_symlink() for name in links)
        assert there() == before
        await m.stop()

    usual = os.umask(umask)
    try:
        asyncio.run(body())
    finally:
        os.umask(usual)


@pytest.mark.parametrize("bits", [0o600, 0o666], ids="{:o}".format)
def test_a_file_gets_the_usual_permissions_when_its_folder_changes_during_the_rewind(tmp_path, monkeypatch, bits):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"d/key": "then\n", "d/same": "then\n"})
        turn = checkpoint(m, sid)
        write(ws, {"d/key": "now\n"})
        other = tmp_path / "other"
        write(other, {"same": "other\n"})
        (other / "same").chmod(bits)
        real = checkpoints.Store.restore

        def restore(self, *args):
            failures = real(self, *args)
            if (ws / "d").is_symlink() or args[2].undoes:
                return failures
            shutil.rmtree(ws / "d")
            (ws / "d").symlink_to(other)
            return [*failures, "disk full"]
        monkeypatch.setattr(checkpoints.Store, "restore", restore)
        with pytest.raises(HarnessError):
            await m.rewind(sid, turn)
        assert (mode(ws / "d"), mode(ws / "d/same"), mode(other / "same")) == (0o755, 0o644, bits)
        assert [(ws / name).read_text() for name in ("d/key", "d/same")] == ["now\n", "then\n"]
        await m.stop()

    usual = os.umask(0o022)
    try:
        asyncio.run(body())
    finally:
        os.umask(usual)


@pytest.mark.parametrize("fails", ["files", "record"])
@pytest.mark.parametrize("inside", [["lib/in.txt", "key"], ["lib/in.txt"], []], ids=["clone and file", "clone", "clone without files"])
def test_the_folder_around_a_clone_isnt_wider_after_an_undone_rewind(tmp_path, monkeypatch, inside, fails):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = checkpoint(m, sid)
        write(ws, dict.fromkeys((f"private/deep/{name}" for name in inside), "1\n"))
        (ws / "private/deep/lib").mkdir(parents=True, exist_ok=True)
        sh(ws / "private/deep/lib", "init", "-q")
        for name in ("private/deep/lib", "private/deep", "private"):
            (ws / name).chmod(0o700)
        before = files(ws)
        with failing(monkeypatch, fails), pytest.raises(HarnessError):
            await m.rewind(sid, turn)
        assert files(ws) == before and (ws / "private/deep/lib/.git").is_dir()
        assert [oct(mode(ws / name)) for name in ("private", "private/deep", "private/deep/lib")] == ["0o700"] * 3
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ refused, and the fork

def old(m, sid, lacks=("made.txt", "build/kept.js", "big.gen", "new.gen")):
    turn = checkpoint(m, sid)
    as_before_the_change(m, sid, turn, [*lacks])
    return turn


def text_then_and_now(m, sid, ws, _):
    changed(ws)
    turn = old(m, sid)
    write(ws, {"made.txt": "only copy\n"})
    return turn, "made.txt", "zero\n"


def deleted_then(m, sid, ws, _):
    deleted(ws)
    turn = old(m, sid)
    write(ws, {"made.txt": "only copy\n"})
    return turn, "made.txt", "zero\n"


def deleted_then_and_now(m, sid, ws, _):
    deleted(ws)
    return old(m, sid), "made.txt", "zero\n"


def tracked_only_since(m, sid, ws, _):
    turn = old(m, sid)
    add(ws, {"new.gen": "1\n"}, "another")
    return turn, "new.gen", None


def assumed_unchanged(m, sid, ws, _):
    turn = old(m, sid)
    sh(ws, "update-index", "--assume-unchanged", "made.txt")
    write(ws, {"made.txt": "only copy\n"})
    return turn, "made.txt", "zero\n"


def marked_as_not_there(m, sid, ws, _):
    turn = old(m, sid)
    sh(ws, "update-index", "--skip-worktree", "made.txt")
    write(ws, {"made.txt": "only copy\n"})
    return turn, "made.txt", "zero\n"


def outside_a_sparse_checkout(m, sid, ws, _):
    sh(ws, "update-index", "--skip-worktree", "made.txt")
    write(ws, {"made.txt": None})
    return old(m, sid), "made.txt", "zero\n"


def with_a_filter(m, sid, ws, _):
    """The harness runs no filter of a workspace, so the content isn't the commit's, which a fork gets."""
    sh(ws, "config", "filter.up.clean", "tr A-Z a-z")
    sh(ws, "config", "filter.up.smudge", "tr a-z A-Z")
    add(ws, {".gitattributes": "big.gen filter=up\n", "big.gen": "HELLO\n"}, "a filter")
    return old(m, sid), "big.gen", "hello\n"


def line_endings_from_before_the_attribute(m, sid, ws, _):
    add(ws, {"big.gen": b"1\r\n"}, "a file")
    add(ws, {".gitattributes": "* text=auto\n"}, "its attribute")
    return old(m, sid), "big.gen", "1\n"


def in_a_folder_ignored_as_a_whole(m, sid, ws, _):
    write(ws, {"sub/build/out": "1\n"})
    turn = checkpoint(m, sid)
    add(ws, {"sub/build/new.js": "1\n"})
    return turn, "sub/build/new.js", None


def taken_out_of_the_index_only(m, sid, ws, _):
    """It was an ignored file of somebody's then, and the commit has another."""
    write(ws, {"made.txt": "ignored\n"})
    sh(ws, "rm", "-q", "--cached", "made.txt")
    turn = checkpoint(m, sid)
    sh(ws, "reset", "-q")
    return turn, "made.txt", "zero\n"


def too_many_names(m, sid, ws, monkeypatch):
    write(ws, {"made.txt": None, "a.gen": "1\n", "b.gen": "1\n"})
    with monkeypatch.context() as low:
        low.setattr(checkpoints, "_NAMES_MOST", 1)
        turn = checkpoint(m, sid)
    write(ws, {"made.txt": "only copy\n"})
    return turn, "made.txt", "zero\n"


def no_readable_index(m, sid, ws, _):
    index = (ws / ".git" / "index").read_bytes()
    (ws / ".git" / "index").write_bytes(b"no index")
    turn = checkpoint(m, sid)
    (ws / ".git" / "index").write_bytes(index)
    write(ws, {"made.txt": "only copy\n"})
    return turn, "made.txt", "zero\n"


def another_mode(m, sid, ws, _):
    """The content is the commit's, but not who can run it."""
    turn = old(m, sid)
    (ws / "made.txt").chmod(0o755)
    return turn, "made.txt", "zero\n"


@pytest.mark.parametrize("case", [
    no_readable_index, another_mode, text_then_and_now, deleted_then, deleted_then_and_now, tracked_only_since, assumed_unchanged, marked_as_not_there,
    outside_a_sparse_checkout, with_a_filter, line_endings_from_before_the_attribute, in_a_folder_ignored_as_a_whole,
    taken_out_of_the_index_only, too_many_names])
def test_a_refused_rewind_names_the_fork_and_the_fork_has_what_the_checkpoint_can_give(tmp_path, monkeypatch, case):
    """`case` returns the checkpoint, the file that it can't tell of, and what the commit has there. Nothing is changed in
    the session."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        write(ws, {"app.py": "VALUE = 5\n", "own.txt": "untracked\n"})
        turn, name, committed_text = case(m, sid, ws, monkeypatch)
        write(ws, {"app.py": "VALUE = 70\n", "own.txt": None})
        before, git = files(ws), everything(ws)
        with pytest.raises(HarnessError) as error:
            await m.rewind(sid, turn)
        assert (error.value.status, str(error.value)) == (409, (
            f"nothing was rewound: git tracks '{name}' although a rule names it, and that checkpoint doesn't say how it was or "
            f"whether it was there. {FORK}"))
        assert files(ws) == before and everything(ws) == git
        fork = Path((await finished(m, (await m.fork(sid, turn, "go on"))["id"]))["workspace"])
        got = (fork / name).read_bytes().decode() if (fork / name).exists() else None
        assert (got and got.replace("\r", "")) == committed_text
        assert (fork / "app.py").read_text() == "VALUE = 5\n" and (fork / "own.txt").read_text() == "untracked\n"
        assert files(ws) == before and everything(ws) == git
        await m.stop()

    asyncio.run(body())


def test_a_refusal_for_two_files_names_both(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = old(m, sid)
        write(ws, {"made.txt": "1\n", "build/kept.js": "1\n"})
        with pytest.raises(HarnessError) as error:
            await m.rewind(sid, turn)
        assert str(error.value) == (
            "nothing was rewound: git tracks 'build/kept.js', 'made.txt' although a rule names them, and that checkpoint doesn't say "
            f"how they were or whether they were there. {FORK}")
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("state", ["new", "from before", "split index", "no index", "from before, file deleted", "too many names"])
def test_a_session_is_still_known_to_be_at_its_checkpoint(tmp_path, monkeypatch, state):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        cp = m.runner.checkpointer
        if state == "split index":
            sh(ws, "update-index", "--split-index")
        elif state == "no index":
            (ws / ".git" / "index").write_bytes(b"no index")
        elif state.endswith("deleted"):
            write(ws, {"made.txt": None})
        elif state == "too many names":
            write(ws, {"a.gen": "1\n", "b.gen": "1\n"})
            monkeypatch.setattr(checkpoints, "_NAMES_MOST", 1)
        turn = old(m, sid) if state.startswith("from before") else checkpoint(m, sid)
        row = m.db.sessions.get_session(sid)
        assert cp.matches_conversation({**row, "turn_seq": turn})
        write(ws, {"app.py": "VALUE = 70\n"})
        assert not cp.matches_conversation({**row, "turn_seq": turn})
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("mark", ["--assume-unchanged", "--skip-worktree"])
def test_a_file_that_git_was_told_not_to_look_at_isnt_left_old_without_a_word(tmp_path, mark):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        turn = old(m, sid)
        sh(ws, "update-index", mark, "made.txt")
        write(ws, {"app.py": "VALUE = 70\n"})
        await m.rewind(sid, turn)       # untouched
        assert (ws / "app.py").read_text() == "VALUE = 2\n"
        sh(ws, "update-index", mark, "made.txt")
        write(ws, {"made.txt": "only copy\n"})
        with pytest.raises(HarnessError, match=f"nothing was rewound: .*'made.txt'.* {FORK}"):
            await m.rewind(sid, turn)
        assert (ws / "made.txt").read_text() == "only copy\n"
        await m.stop()

    asyncio.run(body())


def test_a_submodule_that_moved_doesnt_refuse_a_checkpoint_from_before(tmp_path):
    """Its files are its own repository's. A rewind leaves its commit as it is, as before."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        (tmp_path / "sub").mkdir()
        sh(tmp_path / "sub", "init", "-q")
        commit(tmp_path / "sub", {"a": "1\n"}, "one")
        sh(ws, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "-f", str(tmp_path / "sub"), "build/sub")
        sh(ws, "commit", "-qm", "a submodule")
        turn = checkpoint(m, sid)
        as_before_the_change(m, sid, turn, ["made.txt", "build/kept.js"])
        commit(ws / "build/sub", {"a": "2\n"}, "two")
        write(ws, {"app.py": "VALUE = 70\n"})
        await m.rewind(sid, turn)
        assert (ws / "app.py").read_text() == "VALUE = 2\n"
        await m.stop()

    asyncio.run(body())
