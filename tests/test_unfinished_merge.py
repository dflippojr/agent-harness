"""A merge of main that stays open in a workspace: a rewind ends it, the harness's own save finishes it only when it is
done, and no Merge takes away what others put on main (#1361). Every repository here is synthetic and under `tmp_path`."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from harness import checkpoints, projects
from harness.config import Project
from harness.manager import HarnessError, Manager

from host_git import needs_host_git
from test_checkpoints import two_edits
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
        await merged(m, sid)
        assert_others_kept(src)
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
