"""A merge of main that stays open in a workspace: a rewind ends it, the harness's own save finishes it only when it is
done, and no Merge takes away what others put on main (#1361). Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from harness import changes, checkpointer, checkpoints, projects
from harness.config import Project
from harness.llm import Completion
from harness.manager import HarnessError, Manager

from host_git import needs_host_git
from test_checkpoints import two_edits
from test_daemon import Script
from test_phase3 import finished, project_cfg

pytestmark = needs_host_git

LINES = "".join(f"line {n}\n" for n in range(1, 10))
THEIRS = {"app.py": "VALUE = 9\n", "notes.txt": LINES.replace("line 9", "line nine"), "others.txt": "from others\n"}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    """No settings of this computer's user or system."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "a")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "a@example.com")


def sh(repo: Path, *args: str, check: bool = True) -> str:
    """Plain git, as the agent's shell or a person runs it."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check, timeout=60)
    return done.stdout.strip()


def write(folder: Path, files: dict[str, str | bytes | None]) -> None:
    for name, content in files.items():
        if content is None:
            (folder / name).unlink()
        else:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(content.encode() if isinstance(content, str) else content)


def commit(repo: Path, files: dict[str, str | bytes | None], message: str) -> str:
    write(repo, files)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", message)
    return sh(repo, "rev-parse", "HEAD")


def source(tmp_path: Path, **more: str | bytes) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    sh(src, "init", "-q", "-b", "main")
    commit(src, {"app.py": "VALUE = 1\n", "notes.txt": LINES, **more}, "init")
    return src


def open_merge(ws: Path) -> None:
    """The agent merges main into its branch and stops at the conflict."""
    sh(ws, "fetch", "-q", "origin")
    sh(ws, "merge", "origin/main", check=False)
    assert (ws / ".git" / "MERGE_HEAD").exists()


def says_it_has_main(ws: Path) -> bool:
    """Whether the branch contains main's newest commit. The number of parents doesn't tell: git leaves out one that the
    other contains."""
    done = subprocess.run(["git", "-C", str(ws), "merge-base", "--is-ancestor", "origin/main", "HEAD"], check=False, timeout=60)
    assert done.returncode in (0, 1)
    return done.returncode == 0


def on_main(src: Path, name: str) -> str:
    return sh(src, "show", f"main:{name}", check=False)


def assert_others_kept(src: Path, files: dict[str, str] = THEIRS) -> None:
    """Main has what the others put there, but for `app.py`, over which the two sides are in conflict."""
    assert {name: on_main(src, name) for name in files if name != "app.py"} == \
        {name: text.strip() for name, text in files.items() if name != "app.py"}


# ------------------------------------------------------------------------------------------------ rewind

async def session(tmp_path: Path):
    """A finished session with checkpoints 1 and 2, and a main that others have changed since."""
    src = source(tmp_path)
    m = Manager(project_cfg(tmp_path, str(src)), chat=two_edits())
    await m.start(maintenance=False)
    s = await finished(m, m.create("go", project="proj")["id"])
    commit(src, THEIRS, "theirs")
    return m, s["id"], Path(s["workspace"]), src


async def merged(m: Manager, sid: str) -> str:
    """What Merge says, or '' when it is refused."""
    try:
        return (await m.review(sid, "merge"))["review_detail"]
    except HarnessError as e:
        assert e.status == 409
        return ""


def test_a_merge_after_a_rewind_out_of_an_open_merge_keeps_the_others_work(tmp_path):
    async def body():
        m, sid, ws, src = await session(tmp_path)
        open_merge(ws)
        await m.rewind(sid, 1)
        commit(ws, {"unrelated.txt": "small\n"}, "something small")
        says = says_it_has_main(ws)
        await merged(m, sid)
        assert_others_kept(src)
        assert not says
        await m.stop()

    asyncio.run(body())


def finish_merge(ws: Path) -> str:
    """The agent merges main, resolves the conflict and commits."""
    open_merge(ws)
    return commit(ws, {"app.py": "VALUE = 11\n"}, "main merged")


def test_a_merge_after_a_rewind_that_could_not_be_undone_keeps_the_others_work(tmp_path, monkeypatch):
    """The branch is back at a commit that has main's work, and the files aren't."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        tip = finish_merge(ws)
        real, calls = checkpoints.Store.restore, []

        def restore(self, *args):
            calls.append(args)
            return [*real(self, *args), "disk full"] if len(calls) == 1 else ["disk full"]
        monkeypatch.setattr(checkpoints.Store, "restore", restore)
        with pytest.raises(HarnessError):
            await m.rewind(sid, 1)
        assert len(calls) == 2 and sid in m.unsettled
        assert sh(ws, "rev-parse", "HEAD") == tip and not (ws / "others.txt").exists()
        await merged(m, sid)
        assert_others_kept(src)
        await m.stop()

    asyncio.run(body())


def test_a_rewind_to_a_checkpoint_without_a_commit_keeps_the_others_work(tmp_path):
    """There is no commit to put the branch back at, so the branch would keep main's work and the files wouldn't."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        branch = sh(ws, "symbolic-ref", "--short", "HEAD")
        sh(ws, "checkout", "-q", "--orphan", "aside")
        turn = m.runner.checkpointer.take(sid)["turn"]
        assert m.db.sessions.checkpoints(sid)[-1]["head"] == ""
        sh(ws, "checkout", "-q", "-f", branch)
        finish_merge(ws)
        try:
            await m.rewind(sid, turn)
        except HarnessError as e:
            assert e.status == 409 and (ws / "others.txt").exists()
        commit(ws, {"unrelated.txt": "small\n"}, "something small")
        await merged(m, sid)
        assert_others_kept(src)
        await m.stop()

    asyncio.run(body())


OPEN = ("MERGE_HEAD", "MERGE_MODE", "MERGE_MSG", "MERGE_RR", "AUTO_MERGE", "MERGE_AUTOSTASH", "SQUASH_MSG",
        "CHERRY_PICK_HEAD", "REVERT_HEAD")


def notes(ws: Path) -> dict[str, tuple[bytes, int]]:
    """Git's files about what is open, with their permission bits."""
    return {name: ((ws / ".git" / name).read_bytes(), stat.S_IMODE((ws / ".git" / name).stat().st_mode))
            for name in OPEN if (ws / ".git" / name).exists()}


def everything(ws: Path) -> tuple:
    files = {path.relative_to(ws).as_posix(): path.read_bytes() for path in sorted(ws.rglob("*"))
             if path.is_file() and ".git" not in path.relative_to(ws).parts}
    return (files, sh(ws, "symbolic-ref", "HEAD"), sh(ws, "rev-parse", "HEAD"), sh(ws, "ls-files", "--stage"),
            sh(ws, "rev-parse", "-q", "--verify", "ORIG_HEAD", check=False), notes(ws))


def test_a_rewind_ends_the_open_merge(tmp_path):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        sh(ws, "config", "merge.autoStash", "true")
        sh(ws, "config", "rerere.enabled", "true")
        write(ws, {"extra.txt": "not committed\n"})
        open_merge(ws)
        assert set(notes(ws)) >= {"MERGE_HEAD", "MERGE_MODE", "MERGE_MSG", "MERGE_RR", "AUTO_MERGE", "MERGE_AUTOSTASH"}
        await m.rewind(sid, 1)
        assert notes(ws) == {}
        assert "merging" not in sh(ws, "status")
        await m.stop()

    asyncio.run(body())


def test_a_rewind_to_a_checkpoint_of_an_open_merge_ends_it_too(tmp_path):
    """The files are those of the half-done merge, the next commit is an ordinary one, and Merge finds the conflict."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        open_merge(ws)
        turn = m.runner.checkpointer.take(sid)["turn"]
        write(ws, {"app.py": "VALUE = 5\n"})
        await m.rewind(sid, turn)
        assert "<<<<<<<" in (ws / "app.py").read_text() and (ws / "others.txt").exists() and notes(ws) == {}
        commit(ws, {"unrelated.txt": "small\n"}, "something small")
        assert not says_it_has_main(ws)
        assert await merged(m, sid) == ""
        assert {name: on_main(src, name) for name in THEIRS} == {name: text.strip() for name, text in THEIRS.items()}
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("failing", ["files", "record"])
def test_a_rewind_that_fails_leaves_the_open_merge_as_it_was(tmp_path, monkeypatch, failing):
    async def body():
        m, sid, ws, src = await session(tmp_path)
        sh(ws, "config", "merge.autoStash", "true")
        write(ws, {"extra.txt": "not committed\n"})
        open_merge(ws)
        before, seen, real = everything(ws), [], checkpoints.Store.restore
        assert "MERGE_AUTOSTASH" in before[-1] and before[-1]["MERGE_HEAD"][1] != 0o600

        def restore(self, *args):
            seen.append(notes(ws))      # nothing is open while files change, neither now nor when they are put back
            return [*real(self, *args), *(["disk full"] if len(seen) == 1 and failing == "files" else [])]

        def record(*_args):
            raise sqlite3.OperationalError("disk I/O error")
        with monkeypatch.context() as broken:
            broken.setattr(checkpoints.Store, "restore", restore)
            if failing == "record":
                broken.setattr(m.runner.checkpointer, "commit_rewind", record)
            with pytest.raises(HarnessError, match="nothing was rewound"):
                await m.rewind(sid, 1)
        assert seen == [{}, {}] and everything(ws) == before and not m.unsettled
        commit(ws, {"app.py": "VALUE = 11\n"}, "main merged")      # and the agent can finish it
        assert "squash-merged" in await merged(m, sid)
        assert on_main(src, "app.py") == "VALUE = 11"
        assert_others_kept(src)
        await m.stop()

    asyncio.run(body())


def reset_then_fail(*args) -> None:
    checkpoints.reset_branch(*args)
    raise OSError("disk full")


@pytest.mark.parametrize("where", ["a new file", "the resolved file"])
def test_a_secret_in_a_merge_that_the_harness_saves_is_found(tmp_path, where):
    async def body():
        m, sid, ws, src = await session(tmp_path)
        open_merge(ws)
        key = "ghp_" + "".join(chr(97 + n * 7 % 26) + str(n % 10) for n in range(18))      # made up
        write(ws, {"app.py": "VALUE = 11\n"})
        write(ws, {"app.py" if where == "the resolved file" else "new.txt": f'VALUE = "{key}"\n'})
        begun = sh(src, "rev-parse", "main")
        with pytest.raises(HarnessError, match="possible secret") as refused:
            await m.review(sid, "merge")
        assert refused.value.status == 409 and key not in str(refused.value)
        assert says_it_has_main(ws) and sh(src, "rev-parse", "main") == begun
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("other", ["text", "binary"])
def test_an_undone_rewind_doesnt_make_an_unresolved_file_look_resolved(tmp_path, monkeypatch, other):
    """Two files are in conflict, a run ends, a rewind fails and is undone, and the next run resolves only one of them."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        name, ours, theirs = {"text": ("more.txt", "ours\n", "theirs\n"), "binary": ("more", b"\0ours", b"\0theirs")}[other]
        commit(ws, {name: ours}, "ours")
        commit(src, {name: theirs}, "theirs too")
        open_merge(ws)
        projects.save_work(ws, "the run ends")
        before = everything(ws)
        with monkeypatch.context() as broken:
            broken.setattr(checkpointer, "reset_branch", reset_then_fail)
            with pytest.raises(HarnessError, match="nothing was rewound"):
                await m.rewind(sid, 1)
        assert everything(ws) == before
        write(ws, {"app.py": "VALUE = 11\n"})
        assert await merged(m, sid) == ""
        assert not says_it_has_main(ws)
        assert sh(src, "show", f"main:{name}") == (theirs if isinstance(theirs, str) else theirs.decode()).strip()
        assert_others_kept(src)
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("step", ["reset_branch", "put_git_state", "put_open_state"])
def test_a_merge_stays_ended_when_its_rewind_is_not_undone(tmp_path, monkeypatch, step):
    """Merge and Push are refused then, as a message is, until a rewind succeeds."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        open_merge(ws)

        def fail(*_args):
            raise OSError("disk full")
        with monkeypatch.context() as broken:
            if step == "reset_branch":
                broken.setattr(checkpoints.Store, "restore", lambda *_args: ["disk full"])
            else:
                broken.setattr(checkpointer, "reset_branch", fail)
                broken.setattr(checkpointer, step, fail)
            with pytest.raises(HarnessError):
                await m.rewind(sid, 1)
        assert "MERGE_HEAD" not in notes(ws) and sid in m.unsettled
        for action in ("merge", "push"):
            with pytest.raises(HarnessError, match="rewind to a checkpoint") as refused:
                await m.review(sid, action)
            assert refused.value.status == 409
        await m.rewind(sid, 1)
        assert sid not in m.unsettled
        commit(ws, {"unrelated.txt": "small\n"}, "something small")
        await merged(m, sid)
        assert_others_kept(src)
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("cut_after", ["end_open_state", "reset_branch", "restore"])
@pytest.mark.parametrize("committed", [False, True], ids=["open merge", "committed merge"])
def test_a_rewind_cut_off_by_the_end_of_the_server_keeps_the_others_work(tmp_path, monkeypatch, cut_after, committed):
    """Nothing undoes that rewind. Whatever it had done by then, no commit says that the files have main's work."""
    class Cut(BaseException):
        """The process is gone: no handler runs."""

    left = {}

    async def body():
        m, sid, ws, src = await session(tmp_path)
        if committed:
            finish_merge(ws)
        else:
            open_merge(ws)
        cp = m.runner.checkpointer
        at = (checkpoints.Store, "restore") if cut_after == "restore" else (checkpointer, cut_after)
        real = getattr(*at)

        def cut(*args):
            real(*args)
            raise Cut
        with monkeypatch.context() as broken:
            broken.setattr(*at, cut)
            with pytest.raises(Cut):
                cp.restore(sid, 1)
        assert "MERGE_HEAD" not in notes(ws)
        await m.stop()
        m.db.close()
        left.update(cfg=m.cfg, sid=sid, ws=ws, src=src)
    asyncio.run(body())

    async def after():
        m = Manager(left["cfg"], chat=Script([Completion(content="done")] * 4))
        await m.start(maintenance=False)
        commit(left["ws"], {"unrelated.txt": "small\n"}, "something small")
        await merged(m, left["sid"])
        assert_others_kept(left["src"])
        await m.stop()
    asyncio.run(after())


def test_a_fork_from_a_checkpoint_of_an_open_merge_has_none(tmp_path):
    async def body():
        m, sid, ws, src = await session(tmp_path)
        open_merge(ws)
        turn = m.runner.checkpointer.take(sid)["turn"]
        m.runner.chat = Script([Completion(content="done")] * 4)
        fork = await finished(m, (await m.fork(sid, turn, "go on"))["id"])
        its = Path(fork["workspace"])
        assert notes(its) == {} and "<<<<<<<" in (its / "app.py").read_text()
        theirs = sh(src, "rev-parse", "main")
        assert theirs not in sh(its, "rev-list", "HEAD").split()
        await merged(m, fork["id"])
        assert {name: on_main(src, name) for name in THEIRS} == {name: text.strip() for name, text in THEIRS.items()}
        await m.stop()

    asyncio.run(body())


def put(git_dir: Path, name: str, kind: str, outside: Path) -> None:
    at = git_dir / name
    at.unlink(missing_ok=True)
    if kind == "link":
        outside.write_text(sh(git_dir.parent, "rev-parse", "origin/main") + "\n")
        at.symlink_to(outside)
    elif kind == "pipe":
        os.mkfifo(at)
    elif kind == "folder":
        at.mkdir()
    else:
        at.write_bytes(b"0" * ((8 << 20) + 1 if name == "MERGE_MSG" else (8 << 10) + 1))


KINDS = ["link", "pipe", "folder", "too large"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ["MERGE_HEAD", "MERGE_MSG"])
def test_a_rewind_refuses_what_git_never_writes_there_and_changes_nothing(tmp_path, name, kind):
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        open_merge(ws)
        put(ws / ".git", name, kind, tmp_path / "outside")
        listed = sh(ws, "ls-files", "--stage"), sh(ws, "rev-parse", "HEAD"), (ws / "app.py").read_text()
        with pytest.raises(HarnessError, match=name) as refused:
            await m.rewind(sid, 1)
        assert refused.value.status == 409 and not m.unsettled
        assert listed == (sh(ws, "ls-files", "--stage"), sh(ws, "rev-parse", "HEAD"), (ws / "app.py").read_text())
        assert os.path.lexists(ws / ".git" / name) and (ws / ".git" / "MERGE_MODE").exists()
        if kind == "link":
            assert (tmp_path / "outside").read_text().strip() == sh(ws, "rev-parse", "origin/main")
        await m.stop()

    asyncio.run(body())


def test_a_long_message_of_an_open_merge_doesnt_stop_a_rewind(tmp_path):
    """Git lists every file in conflict there."""
    async def body():
        m, sid, ws, _ = await session(tmp_path)
        open_merge(ws)
        (ws / ".git" / "MERGE_MSG").write_text("# Conflicts:\n" + "#\tsome/long/name/of/a/file.txt\n" * 20_000)
        await m.rewind(sid, 1)
        assert notes(ws) == {}
        await m.stop()

    asyncio.run(body())


@pytest.mark.parametrize("command", ["cherry-pick", "cherry-pick of two", "revert", "rebase"])
def test_what_else_was_open_after_a_rewind(tmp_path, command):
    """Git's notes of a cherry-pick and a revert are gone, as after `git reset`, so the next commit is the agent's own.
    The list of what is left to do stays, for several commits and for a rebase, and none of it takes anything from main."""
    async def body():
        m, sid, ws, src = await session(tmp_path)
        commit(src, {"second.txt": "from others\n"}, "theirs too")
        sh(ws, "fetch", "-q", "origin")
        ours = sh(ws, "rev-parse", "HEAD")
        if command == "revert":
            sh(ws, "config", "user.name", "agent")
            commit(ws, {"app.py": "VALUE = 3\n"}, "again")
            sh(ws, "revert", "--no-edit", ours, check=False)
        else:
            sh(ws, *{"cherry-pick": ("cherry-pick", "origin/main~1"), "rebase": ("rebase", "origin/main"),
                     "cherry-pick of two": ("cherry-pick", "origin/main~2..origin/main")}[command], check=False)
        note = {"revert": "REVERT_HEAD", "rebase": "AUTO_MERGE"}.get(command, "CHERRY_PICK_HEAD")
        assert note in notes(ws)
        await m.rewind(sid, 1)
        assert notes(ws) == {}
        folders = {name for name in ("sequencer", "rebase-merge", "rebase-apply") if (ws / ".git" / name).exists()}
        assert folders == {"cherry-pick of two": {"sequencer"}, "rebase": {"rebase-merge"}}.get(command, set())
        commit(ws, {"unrelated.txt": "small\n"}, "something small")
        assert sh(ws, "log", "-1", "--format=%s|%an").split("|") == ["something small", "a"]
        assert not says_it_has_main(ws)
        if folders:     # the agent goes on with what git says is in progress
            sh(ws, "add", "-A")
            sh(ws, "-c", "core.editor=true", command.split()[0], "--continue", check=False)
        await merged(m, sid)
        assert_others_kept(src, {**THEIRS, "second.txt": "from others\n"})
        await m.stop()

    asyncio.run(body())


# ------------------------------------------------------------------------------------------------ the harness's own save

class Work:
    """A session's workspace without a Server: one commit of the session, and one of others on main."""

    def __init__(self, tmp_path: Path, ours: dict, theirs: dict, **start: str | bytes):
        self.src = source(tmp_path, **start)
        self.project, self.ws = Project(name="p", repo=str(self.src)), tmp_path / "ws"
        made = projects.prepare(self.project, self.ws, "s1")
        self.branch, self.base, self.start = made["branch"], made["base_branch"], made["base_commit"]
        commit(self.ws, ours, "ours")
        self.theirs = commit(self.src, theirs, "theirs")
        open_merge(self.ws)

    def save(self) -> list[str]:
        """The harness's save at the end of a run; the parents of the commit that the branch is at then."""
        projects.save_work(self.ws, "Uncommitted work at the end of a run (session s1)")
        return sh(self.ws, "log", "-1", "--format=%P").split()

    def merge(self) -> dict:
        return projects.merge(self.project, self.ws, "s1", self.branch, self.base, "Work of s1", start=self.start)


def test_a_conflict_resolved_in_the_files_is_saved_as_a_merge(tmp_path):
    work = Work(tmp_path, {"app.py": "VALUE = 2\n"}, THEIRS)
    before = sh(work.ws, "rev-parse", "HEAD")
    write(work.ws, {"app.py": "VALUE = 11\n"})
    assert work.save() == [before, work.theirs]
    assert work.merge()["merged"] is True
    assert on_main(work.src, "app.py") == "VALUE = 11"
    assert_others_kept(work.src)


NUL = b"\0"
MORE = {"picture": NUL + b"0", "gone.txt": "text\n", "late.txt": LINES}


def staged(name: str, content: str | bytes) -> Callable[[Work], None]:
    def act(work: Work) -> None:
        write(work.ws, {name: content})
        sh(work.ws, "add", name)
    return act


def run(*commands: str) -> Callable[[Work], None]:
    def act(work: Work) -> None:
        for command in commands:
            sh(work.ws, *command.split())
    return act


def files(**content: str | bytes | None) -> Callable[[Work], None]:
    return lambda work: write(work.ws, {name.replace("_", "."): value for name, value in content.items()})


def then(*steps: Callable[[Work], object]) -> Callable[[Work], None]:
    def act(work: Work) -> None:
        for step in steps:
            step(work)
    return act


def again(work: Work) -> None:
    """A run ends here, and the session goes on."""
    write(work.ws, {"progress.txt": "half way\n"})
    assert len(work.save()) == 1 and "MERGE_HEAD" in notes(work.ws)


APP, OURS = {"app.py": "VALUE = 9\n"}, {"app.py": "VALUE = 2\n"}
TWO = {"notes.txt": LINES.replace("line 1\n", "line one\n")}
TWO_THEIRS = {"notes.txt": LINES.replace("line 1\n", "line uno\n")}
HEADING = {"app_py": "Heading\n=======\nVALUE = 11\n"}
# name: ours, theirs, what the agent does, what main has for a file in the end
FINISHED = {
    "staged": (OURS, THEIRS, staged("app.py", "VALUE = 11\n"), {"app.py": "VALUE = 11"}),
    "staged, and main has no other change": (OURS, APP, staged("app.py", "VALUE = 11\n"), {"app.py": "VALUE = 11"}),
    "its own side": (OURS, THEIRS, run("checkout --ours app.py"), {"app.py": "VALUE = 2"}),
    "its own side, staged": (OURS, THEIRS, run("checkout --ours app.py", "add app.py"), {"app.py": "VALUE = 2"}),
    "its own side, and main has no other change": (OURS, APP, run("checkout --ours app.py"), {"app.py": "VALUE = 2"}),
    "main's side": (OURS, THEIRS, run("checkout --theirs app.py"), {"app.py": "VALUE = 9"}),
    "a heading": (OURS, THEIRS, files(**HEADING), {"app.py": HEADING["app_py"].strip()}),
    "and a change beside main's": (OURS, THEIRS, files(app_py="VALUE = 11\n", notes_txt=THEIRS["notes.txt"] + "more\n"),
                                   {"app.py": "VALUE = 11"}),
    "and a change of main's own line": (OURS, THEIRS, files(app_py="VALUE = 11\n", notes_txt=LINES.replace(
        "line 9", "line nine, and more")), {"app.py": "VALUE = 11"}),
    "and a change of main's own line, staged": (OURS, THEIRS, then(files(app_py="VALUE = 11\n", notes_txt=LINES.replace(
        "line 9", "line nine, and more")), run("add -A")), {"app.py": "VALUE = 11"}),
    "two files": ({**OURS, **TWO}, {**APP, **TWO_THEIRS, "others.txt": "from others\n"}, then(
        run("checkout --ours notes.txt", "add notes.txt"), files(app_py="VALUE = 11\n")),
        {"app.py": "VALUE = 11", "notes.txt": TWO["notes.txt"].strip()}),
    "in two runs": ({**OURS, **TWO}, {**APP, **TWO_THEIRS, "others.txt": "from others\n"}, then(
        run("checkout --theirs notes.txt"), again, files(app_py="VALUE = 11\n")),
        {"app.py": "VALUE = 11", "notes.txt": TWO_THEIRS["notes.txt"].strip()}),
    "a binary file, its own side": ({"picture": NUL + b"2"}, {"picture": NUL + b"9", "others.txt": "from others\n"},
                                    run("add picture"), {"picture": "\x002"}),
    "a binary file, main's side": ({"picture": NUL + b"2"}, {"picture": NUL + b"9", "others.txt": "from others\n"},
                                   run("checkout --theirs picture"), {"picture": "\x009"}),
    "a deleted file is kept": ({"gone.txt": "changed\n"}, {"gone.txt": None, "others.txt": "from others\n"},
                               run("add gone.txt"), {"gone.txt": "changed"}),
    "a deleted file is deleted": ({"gone.txt": "changed\n"}, {"gone.txt": None, "others.txt": "from others\n"},
                                  files(gone_txt=None), {"gone.txt": ""}),
    "a file where a folder is": ({"place/a.txt": "a\n"}, {"place": "a file\n", "others.txt": "from others\n"},
                                 lambda work: (work.ws / "place~origin_main").rename(work.ws / "place.txt"), {"place.txt": "a file", "place/a.txt": "a"}),
    "renamed on both sides": ({"gone.txt": None, "one.txt": "text\n"}, {"gone.txt": None, "two.txt": "text\n",
                              "others.txt": "from others\n"}, run("rm -q --cached gone.txt", "add one.txt two.txt"),
                              {"one.txt": "text", "two.txt": "text"}),
}


@pytest.mark.parametrize("case", FINISHED)
def test_a_merge_that_the_agent_resolved_is_saved_as_one(tmp_path, case):
    ours, theirs, act, expected = FINISHED[case]
    work = Work(tmp_path, ours, theirs, **MORE)
    act(work)
    before = sh(work.ws, "rev-parse", "HEAD")
    assert work.save() == [before, work.theirs]
    assert notes(work.ws) == {} and sh(work.ws, "status", "--porcelain") == ""
    assert sh(work.ws, "fsck", "--no-dangling") == ""
    answer = work.merge()
    nothing = case in ("main's side", "a binary file, main's side", "a deleted file is deleted")    # main has all of it
    assert answer["merged"] is not nothing, answer
    assert {name: on_main(work.src, name) for name in expected} == expected
    if "others.txt" in theirs:
        assert on_main(work.src, "others.txt") == "from others"
    assert work.save() == sh(work.ws, "log", "-1", "--format=%P").split()       # and nothing is left to save


# name: ours, theirs, what the agent does
OPEN_STILL = {
    "nothing": (OURS, THEIRS, then()),
    "the conflict staged as it is": (OURS, THEIRS, run("add -A")),
    "one line of it is left": (OURS, THEIRS, files(app_py="VALUE = 11\n>>>>>>> origin/main\n")),
    "one of two files": ({**OURS, **TWO}, {**APP, **TWO_THEIRS, "others.txt": "from others\n"},
                         files(app_py="VALUE = 11\n")),
    "a binary file": ({"picture": NUL + b"2"}, {"picture": NUL + b"9", "others.txt": "from others\n"}, then()),
    "a binary file, in two runs": ({"picture": NUL + b"2"}, {"picture": NUL + b"9", "others.txt": "from others\n"}, again),
    "a binary file beside a resolved one, in two runs": (
        {**OURS, "picture": NUL + b"2"}, {**THEIRS, "picture": NUL + b"9"}, then(again, files(app_py="VALUE = 11\n"))),
    "a deleted file": ({"gone.txt": "changed\n"}, {"gone.txt": None, "others.txt": "from others\n"}, then()),
    "a deleted file, in two runs": ({"gone.txt": "changed\n"}, {"gone.txt": None, "others.txt": "from others\n"}, again),
    "a file where a folder is": ({"place/a.txt": "a\n"}, {"place": "a file\n", "others.txt": "from others\n"}, then()),
    "a file where a folder is, in two runs": ({"place/a.txt": "a\n"}, {"place": "a file\n", "others.txt": "from others\n"},
                                              again),
    "every file is put back": (OURS, THEIRS, run("checkout HEAD -- .")),
    "every file is put back and one is edited": (OURS, THEIRS, then(run("checkout HEAD -- ."), files(
        notes_txt=LINES.replace("line 5", "line five")))),
    "every file is put back and main's own line is edited": (OURS, THEIRS, then(run("checkout HEAD -- ."), files(
        app_py="VALUE = 11\n", notes_txt=LINES.replace("line 9", "line 9, and more")))),
    "a file is put back and main's own line is edited, in two runs": (
        {**OURS, **TWO}, {**APP, "notes.txt": LINES.replace("line 1\n", "line uno\n"), "late.txt": LINES + "x\n"}, then(
            again, lambda work: sh(work.ws, "checkout", "HEAD~2", "--", "late.txt"),
            files(app_py="VALUE = 11\n", notes_txt="both\n", late_txt=LINES + "y\n"))),
    "one of two changes in a file is put back": (OURS, {**APP, "notes.txt": LINES.replace("line 9", "line nine").replace(
        "line 1\n", "line one\n")}, then(files(app_py="VALUE = 11\n", notes_txt=LINES.replace("line 9", "line 9, and more")),
                                        run("add notes.txt"))),
    "the only file is put back": (OURS, APP, run("checkout HEAD -- .")),
    "a file of the others is removed": (OURS, THEIRS, then(files(app_py="VALUE = 11\n"), run("rm -qf others.txt"))),
}


@pytest.mark.parametrize("case", OPEN_STILL)
def test_a_merge_that_isnt_finished_is_not_saved_as_one(tmp_path, case):
    """What there is goes into an ordinary commit, as before, and git's notes stay for the agent."""
    ours, theirs, act = OPEN_STILL[case]
    work = Work(tmp_path, ours, theirs, **MORE)
    had = {name: on_main(work.src, name) for name in theirs}
    act(work)
    write(work.ws, {"unrelated.txt": "small\n"})
    before, noted = sh(work.ws, "rev-parse", "HEAD"), notes(work.ws)
    assert work.save() == [before]
    assert notes(work.ws) == noted and "MERGE_HEAD" in noted
    assert sh(work.ws, "show", "HEAD:unrelated.txt") == "small"
    try:
        work.merge()
    except projects.GitError as e:
        assert "merge conflicts" in str(e)
    assert {name: on_main(work.src, name) for name in theirs} == had


def test_a_merge_without_a_conflict_is_saved_as_one(tmp_path):
    work = Work(tmp_path, OURS, THEIRS)
    sh(work.ws, "merge", "--abort")
    write(work.src, {"app.py": "VALUE = 1\n"})
    work.theirs = commit(work.src, {}, "theirs, without the conflict")
    sh(work.ws, "fetch", "-q", "origin")
    sh(work.ws, "merge", "-q", "--no-commit", "origin/main")
    before = sh(work.ws, "rev-parse", "HEAD")
    assert work.save() == [before, work.theirs]
    assert work.merge()["merged"] is True
    assert_others_kept(work.src)


def test_what_a_rewind_left_open_before_this_was_fixed_is_not_saved_as_a_merge(tmp_path):
    """Git's notes are there, and the files, the index and the branch are those from before the merge."""
    for theirs in (THEIRS, APP):
        (tmp_path / str(len(theirs))).mkdir()
        work = Work(tmp_path / str(len(theirs)), OURS, theirs)
        left = notes(work.ws)
        sh(work.ws, "reset", "-q", "--hard")
        for name, (content, _) in left.items():
            (work.ws / ".git" / name).write_bytes(content)
        write(work.ws, {"unrelated.txt": "small\n"})
        assert len(work.save()) == 1
        with pytest.raises(projects.GitError, match="merge conflicts"):
            work.merge()


@pytest.mark.parametrize("content", KINDS + ["no commit id", "a commit that isn't there", "two commits"])
def test_a_save_goes_on_beside_a_note_that_it_cant_use(tmp_path, content):
    work = Work(tmp_path, OURS, THEIRS)
    write(work.ws, {"app.py": "VALUE = 11\n"})
    note = work.ws / ".git" / "MERGE_HEAD"
    if content in KINDS:
        put(work.ws / ".git", "MERGE_HEAD", content, tmp_path / "outside")
    else:
        note.write_text({"no commit id": "ref: refs/heads/main\n", "a commit that isn't there": "1" * 40 + "\n",
                         "two commits": f"{work.theirs}\n{sh(work.ws, 'rev-parse', 'HEAD~1')}\n"}[content])
    before = sh(work.ws, "rev-parse", "HEAD")
    assert work.save() == [before]
    assert os.path.lexists(note) and sh(work.ws, "show", "HEAD:app.py") == "VALUE = 11"


def test_what_a_saved_merge_added_is_among_the_commits_that_are_scanned(tmp_path):
    """Git's log shows no changes of a merge unless it is told to. A Push sends the commit also when a later one takes the
    line out again."""
    work = Work(tmp_path, OURS, THEIRS)
    write(work.ws, {"app.py": "VALUE = 11\n", "new.txt": "a made-up secret\n"})
    assert len(work.save()) == 2
    commit(work.ws, {"new.txt": None}, "taken out")
    shown = changes.repo_diffs(work.ws, work.start, strict=True)[0]["commits"]
    assert any("+a made-up secret" in one["diff"] for one in shown)


def test_an_old_git_saves_an_ordinary_commit(tmp_path, monkeypatch):
    work, real = Work(tmp_path, OURS, THEIRS), projects._run
    write(work.ws, {"app.py": "VALUE = 11\n"})
    monkeypatch.setattr(projects, "_run", lambda args, **options: projects.GitResult(129, "", "usage: git merge-tree")
                        if "merge-tree" in args else real(args, **options))
    assert len(work.save()) == 1 and "MERGE_HEAD" in notes(work.ws)


def test_the_notes_of_a_merge_that_is_saved_already_go_with_the_next_save(tmp_path):
    """The Server ended between the commit and their removal."""
    work = Work(tmp_path, OURS, THEIRS)
    left = notes(work.ws)
    write(work.ws, {"app.py": "VALUE = 11\n"})
    parents = work.save()
    for name, (content, _) in left.items():
        (work.ws / ".git" / name).write_bytes(content)
    assert work.save() == parents and notes(work.ws) == {}


def test_what_an_open_merge_put_aside_stays_until_the_agents_next_commit(tmp_path):
    work = Work(tmp_path, OURS, THEIRS)
    sh(work.ws, "merge", "--abort")
    write(work.ws, {"notes.txt": LINES.replace("line 2", "line two")})
    sh(work.ws, "merge", "--autostash", "origin/main", check=False)
    write(work.ws, {"app.py": "VALUE = 11\n"})
    assert len(work.save()) == 2 and set(notes(work.ws)) == {"MERGE_AUTOSTASH"}
    commit(work.ws, {"more.txt": "more\n"}, "more")
    assert (work.ws / "notes.txt").read_text() == THEIRS["notes.txt"].replace("line 2", "line two")


def test_a_program_for_merges_in_the_owners_settings_doesnt_run(tmp_path, monkeypatch):
    work = Work(tmp_path, OURS, THEIRS, **{".gitattributes": "* merge=mine\n"})
    config, marker = tmp_path / "gitconfig", tmp_path / "ran"
    config.write_text(f'[merge "mine"]\n\tdriver = touch {marker}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    write(work.ws, {"app.py": "VALUE = 11\n"})
    assert len(work.save()) == 2 and not marker.exists()


# ------------------------------------------------------------------------------------------------ Merge itself

@pytest.mark.parametrize("how", ["its own side of a file without a conflict", "its own side of every file"])
def test_a_merge_that_the_agent_committed_goes_through_as_it_is(tmp_path, how):
    work = Work(tmp_path, OURS, THEIRS)
    if how == "its own side of every file":
        sh(work.ws, "merge", "--abort")
        sh(work.ws, "merge", "-q", "-s", "ours", "-m", "ours", "origin/main")
    else:
        sh(work.ws, "checkout", "HEAD", "--", "notes.txt")
        commit(work.ws, {"app.py": "VALUE = 11\n"}, "main merged")
    assert work.merge()["merged"] is True
    assert on_main(work.src, "notes.txt") == LINES.strip()


def test_merge_cant_tell_a_rewound_merge_from_one_that_kept_its_own_side(tmp_path, monkeypatch):
    """The two commits are the same one, down to the id. So only what happens before the commit can keep them apart."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_DATE", "@1700000000 +0000")
    work = Work(tmp_path, OURS, THEIRS)
    begun = sh(work.ws, "rev-parse", "HEAD")
    sh(work.ws, "rm", "-qf", "others.txt")
    sh(work.ws, "checkout", "HEAD", "--", ".")
    on_purpose = commit(work.ws, {"unrelated.txt": "small\n"}, "something small")

    sh(work.ws, "reset", "-q", "--hard", begun)
    open_merge(work.ws)
    note = (work.ws / ".git" / "MERGE_HEAD").read_bytes()
    sh(work.ws, "reset", "-q", "--hard")                        # what the rewind did, with the note left behind
    (work.ws / ".git" / "MERGE_HEAD").write_bytes(note)
    assert commit(work.ws, {"unrelated.txt": "small\n"}, "something small") == on_purpose
