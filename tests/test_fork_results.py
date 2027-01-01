"""What a fork takes over with its parent's context (#1373): the stored results that the context names, and a system
prompt with the fork's own branch. Fake model, no Docker."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from harness import app_stores, runner, taint
from harness.llm import Completion
from harness.manager import Manager
from harness.runner import MAC_REPO_PROMPT, REPO_PROMPT
from harness.tools import bound_shell_text

from host_git import needs_host_git
from test_backend_override import started as started_with_backends
from test_daemon import Script, call, events, make_cfg
from test_phase3 import finished, make_repo, project_cfg

FIRST, LATER, OTHER = ("first " * 5000, "later " * 5000, "other " * 5000)  # 30,000 characters: each over result_chars
NOT_FOUND = ("Error: artifact not found", False)


def digest_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def manager(tmp_path, **kwargs) -> Manager:
    m = Manager(make_cfg(tmp_path, **kwargs), chat=Script([Completion(content="done")]))
    await m.start(maintenance=False)
    return m


async def idle(m: Manager, prompt: str = "task", **kwargs) -> str:
    return (await finished(m, m.create(prompt, **kwargs)["id"]))["id"]


async def add_result(m: Manager, sid: str, idx: int, text: str, name: str = "read_file", tainted: bool = False) -> None:
    """One tool call with a long result: stored whole, and in the context its two ends and the note, as in a run."""
    c = call(name, idx, path="big.txt")
    s = m.db.sessions.get_session(sid)
    m.db.sessions.update_session(sid, context=s["context"] + [{"role": "assistant", "content": None, "tool_calls": [c]}])
    await m.runner._record_result(sid, c, name, bound_shell_text(text, 20000, digest_of(text)), ok=True,
                                  artifact_content=text, extra={"tainted": True} if tainted else None,
                                  banner=taint.context_banner(name, tainted=tainted))


def checkpoint(m: Manager, sid: str) -> int:
    made = m.runner.checkpointer.take(sid)
    assert made and "turn" in made, made
    return made["turn"]


async def fork(m: Manager, sid: str, turn: int, prompt: str = "carry on", **kwargs) -> str:
    return (await finished(m, (await m.fork(sid, turn, prompt, **kwargs))["id"]))["id"]


async def read(m: Manager, sid: str, text: str, idx: int = 90, **args) -> tuple[str, bool]:
    """What read_artifact answers in session `sid` for the result `text`, and whether it worked."""
    c = call("read_artifact", idx, artifact_id=digest_of(text), **{"start": 0, "end": 40, **args})
    await m.runner._resolve_call(m.db.sessions.get_session(sid), c, [], {}, 10**9, [])
    m.runner.scheduler.release(sid)  # no run is around the call, so nothing else ends it
    m.db.sessions.update_session(sid, status="done")
    s = m.db.sessions.get_session(sid)
    answer = [x["content"] for x in s["context"] if x.get("tool_call_id") == c["id"]][-1]
    return answer, [e["ok"] for e in events(m, sid, "tool_result") if e["id"] == c["id"]][-1]


def stored(m: Manager, sid: str) -> set[str]:
    return {name for name, text in (("first", FIRST), ("later", LATER), ("other", OTHER))
            if m.db.sessions.full_artifact(sid, digest_of(text)) is not None}


# stored results
def test_a_fork_reads_the_results_its_context_names_also_after_the_parent_is_gone(tmp_path):
    """One result is named by the note of a long result, the other by the receipt of a used one (masking)."""
    async def body():
        m = await manager(tmp_path, context_tokens=100_000)
        m.cfg.mask_batch_at = 0.0
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST)
        s = m.db.sessions.get_session(sid)
        m.db.sessions.update_session(sid, context=s["context"] + [{"role": "assistant", "content": "used it"}])
        await m.runner._maybe_compact(m.db.sessions.get_session(sid))
        await add_result(m, sid, 2, LATER)
        receipt, note = [x["content"] for x in m.db.sessions.get_session(sid)["context"] if x["role"] == "tool"]
        assert "Recover with read_artifact" in receipt and "recover with read_artifact" in note
        fid = await fork(m, sid, checkpoint(m, sid))
        assert await read(m, fid, FIRST) == (FIRST[:40], True)
        assert await m.erase_session(sid)
        assert m.db.sessions.get_session(sid) is None
        assert await read(m, fid, FIRST, 91, start=29990, end=30000) == (FIRST[-10:], True)
        assert await read(m, fid, LATER, 92) == (LATER[:40], True)
        await m.stop()
    asyncio.run(body())


def test_a_fork_from_an_early_checkpoint_gets_nothing_from_after_it(tmp_path):
    """Not when the new prompt names the later result either: the checkpoint's context doesn't."""
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST)
        early = checkpoint(m, sid)
        await add_result(m, sid, 2, LATER)
        late = checkpoint(m, sid)
        fid = await fork(m, sid, early, f"look at read_artifact(artifact_id={digest_of(LATER)})")
        assert stored(m, fid) == {"first"}
        assert await read(m, fid, LATER) == NOT_FOUND
        assert stored(m, await fork(m, sid, late)) == {"first", "later"}
        await m.stop()
    asyncio.run(body())


def test_a_fork_copies_no_result_that_its_context_does_not_name(tmp_path):
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST)
        m.db.sessions.put_artifact(sid, digest_of(OTHER), OTHER)  # as of a result that a summary has replaced
        assert stored(m, await fork(m, sid, checkpoint(m, sid))) == {"first"}
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("where", ["a note", "a message", "a call's arguments"])
def test_a_fork_never_gets_another_sessions_result(tmp_path, where):
    """The parent's context can quote any digest, from a file or the user: only the parent's own result comes along."""
    async def body():
        m = await manager(tmp_path)
        foreign, sid = await idle(m), await idle(m)
        await add_result(m, foreign, 1, OTHER)
        await add_result(m, sid, 1, FIRST)
        named = f"recover with read_artifact(artifact_id={digest_of(OTHER)}, start=0, end=20000)"
        asked = call("read_artifact", 2, artifact_id=digest_of(OTHER))
        more = {"a note": [{"role": "assistant", "content": None, "tool_calls": [call("run_shell", 2, command="cat x")]},
                           {"role": "tool", "tool_call_id": "c2-run_shell", "content": named}],
                "a message": [{"role": "user", "content": named}],
                "a call's arguments": [{"role": "assistant", "content": None, "tool_calls": [asked]},
                                       {"role": "tool", "tool_call_id": asked["id"], "content": NOT_FOUND[0]}]}[where]
        m.db.sessions.update_session(sid, context=m.db.sessions.get_session(sid)["context"] + more)
        turn = checkpoint(m, sid)
        fid = await fork(m, sid, turn)
        assert stored(m, foreign) == {"other"} and stored(m, fid) == {"first"}
        assert await read(m, fid, OTHER) == NOT_FOUND
        assert await read(m, await fork(m, fid, turn), OTHER) == NOT_FOUND
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("where", ["summary", "arguments"])
def test_a_result_named_by_a_summary_or_a_call_comes_along(tmp_path, where):
    """After a summary only its text, or a later call, can still name a result."""
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        m.db.sessions.put_artifact(sid, digest_of(FIRST), FIRST)
        more = ([{"role": "user", "content": f"[Context summary] The log is artifact {digest_of(FIRST)}."}]
                if where == "summary" else
                [{"role": "assistant", "content": None, "tool_calls": [call("read_artifact", 1, artifact_id=digest_of(FIRST))]},
                 {"role": "tool", "tool_call_id": "c1-read_artifact", "content": "first"}])
        m.db.sessions.update_session(sid, context=m.db.sessions.get_session(sid)["context"] + more)
        fid = await fork(m, sid, checkpoint(m, sid))
        assert await read(m, fid, FIRST) == (FIRST[:40], True)
        await m.stop()
    asyncio.run(body())


def test_a_rewind_to_the_forks_first_checkpoint_and_a_fork_of_the_fork_keep_the_results(tmp_path):
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST)
        turn = checkpoint(m, sid)
        fid = await fork(m, sid, turn)
        await add_result(m, fid, 2, LATER)
        checkpoint(m, fid)
        await m.rewind(fid, turn)
        assert await read(m, fid, FIRST) == (FIRST[:40], True)
        second = await fork(m, fid, turn)
        for gone in (sid, fid):
            assert await m.erase_session(gone)
        assert stored(m, second) == {"first"}
        assert await read(m, second, FIRST) == (FIRST[:40], True)
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_a_fork_moved_to_another_backend_and_back_keeps_what_its_summary_names(tmp_path):
    async def body():
        m, s = await started_with_backends(tmp_path)
        sid = s["id"]
        m.db.sessions.put_artifact(sid, digest_of(FIRST), FIRST)
        m.db.sessions.update_session(sid, context=[*s["context"], {"role": "user", "content": f"see {digest_of(FIRST)}"}])
        turn = checkpoint(m, sid)
        moved = await fork(m, sid, turn, backend="codex")
        back = await fork(m, moved, turn, backend="local")
        assert await m.erase_session(sid)
        assert await read(m, back, FIRST) == (FIRST[:40], True)
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("name,tainted,what", [
    ("mcp__notes__read", False, "MCP tool result"), ("session_read", False, "session transcript"),
    ("session_search", True, "session transcript"), ("session_search", False, ""), ("read_file", False, "")])
def test_an_untrusted_result_stays_marked_in_a_fork(tmp_path, name, tainted, what):
    """The mark of a range comes from the log of the session that got the result, and a fork's log starts later."""
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST, name, tainted)
        turn = checkpoint(m, sid)
        mark = taint.banner(what) + "\n" if what else ""
        assert await read(m, sid, FIRST) == (mark + FIRST[:40], True)
        fid = await fork(m, sid, turn)
        second = await fork(m, fid, turn)
        assert await read(m, fid, FIRST) == (mark + FIRST[:40], True)
        for gone in (sid, fid):
            assert await m.erase_session(gone)
        assert await read(m, second, FIRST) == (mark + FIRST[:40], True)
        await m.send(second, "one more")  # a new run keeps it
        await finished(m, second)
        assert await read(m, second, FIRST, 91) == (mark + FIRST[:40], True)
        await m.stop()
    asyncio.run(body())


def test_the_copies_go_with_the_fork_and_the_parents_stay(tmp_path):
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST)
        fid = await fork(m, sid, checkpoint(m, sid))
        assert stored(m, fid) == {"first"}
        assert await m.erase_session(fid)
        assert stored(m, fid) == set() and stored(m, sid) == {"first"}
        await m.stop()
    asyncio.run(body())


def test_an_apps_fork_gets_them_in_the_apps_own_store(tmp_path):
    async def body():
        m = await manager(tmp_path)
        app, _ = m.db.main.credentials.create_api_key("shop", "sessions", "app")
        sid = await idle(m, app=app)
        await add_result(m, sid, 1, FIRST)
        fid = await fork(m, sid, checkpoint(m, sid))
        assert await m.erase_session(sid)
        assert await read(m, fid, FIRST) == (FIRST[:40], True)
        assert m.db.main.sessions.full_artifact(fid, digest_of(FIRST)) is None
        await m.stop()
    asyncio.run(body())


def test_a_fork_that_cannot_be_recorded_leaves_no_copies(tmp_path, monkeypatch):
    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST)
        turn, made = checkpoint(m, sid), []
        put = app_stores.SessionStore.put_artifact

        def fails(self, sid_, hash_, content):
            put(self, sid_, hash_, content)
            made.append(sid_)
            raise RuntimeError("the disk is full")
        with monkeypatch.context() as patched:
            patched.setattr(app_stores.SessionStore, "put_artifact", fails)
            with pytest.raises(RuntimeError, match="disk is full"):
                await m.fork(sid, turn, "carry on")
        assert made and made[0] != sid
        assert m.db.sessions.get_session(made[0]) is None and stored(m, made[0]) == set()
        assert not list((Path(m.cfg.data_dir) / "checkpoints").glob(made[0]))
        await m.stop()
    asyncio.run(body())


def test_a_fork_whose_parents_log_cannot_be_read_leaves_nothing(tmp_path, monkeypatch):
    def folders(m: Manager) -> set[str]:
        root = Path(m.cfg.data_dir)
        return {f"{kind}/{p.name}" for kind in ("workspaces", "checkpoints") for p in (root / kind).glob("*")}

    async def body():
        m = await manager(tmp_path)
        sid = await idle(m)
        await add_result(m, sid, 1, FIRST, "mcp__notes__read")
        turn, before = checkpoint(m, sid), folders(m)
        rows = {s["id"] for s in m.db.sessions.list_sessions()}
        assert any(name.endswith(sid) for name in before)
        fork_made, log, banners = [], app_stores.SessionStore.events, m.runner.artifact_banners

        def fails(self, sid_, *args, **kwargs):
            if fork_made:
                raise sqlite3.OperationalError("disk I/O error")
            return log(self, sid_, *args, **kwargs)

        def read_banners(*args):
            fork_made.extend(folders(m) - before)
            return banners(*args)
        with monkeypatch.context() as patched:
            patched.setattr(app_stores.SessionStore, "events", fails)
            patched.setattr(m.runner, "artifact_banners", read_banners)
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                await m.fork(sid, turn, "carry on")
        assert {name.split("/")[0] for name in fork_made} == {"workspaces", "checkpoints"}
        assert folders(m) == before and {s["id"] for s in m.db.sessions.list_sessions()} == rows
        fid = await fork(m, sid, turn)  # the next one works
        assert await read(m, fid, FIRST) == (taint.banner("MCP tool result") + "\n" + FIRST[:40], True)
        await m.stop()
    asyncio.run(body())


# the branch
def instructions(m: Manager, sid: str) -> str:
    return m.db.sessions.get_session(sid)["context"][0]["content"]


@needs_host_git
@pytest.mark.parametrize("backend", [None, "codex"], ids=["same backend", "moved to Codex"])
def test_a_forks_instructions_name_its_own_branch(tmp_path, backend):
    async def body():
        m, s = await started_with_backends(tmp_path)
        sid = s["id"]
        assert f"on branch `agent/{sid}`, created from `main`" in instructions(m, sid)
        fid = await fork(m, sid, 1, backend=backend)
        second = await fork(m, fid, 1, backend=backend)
        for own, others in ((fid, (sid, second)), (second, (sid, fid))):
            text = instructions(m, own)
            assert f"on branch `agent/{own}`, created from `main`" in text
            assert not [x for x in others if x in text]
            assert text.replace(own, sid) == instructions(m, sid) or backend  # nothing else changed
        if backend is None:
            rewound = await m.rewind(second, 1)
            assert f"on branch `agent/{second}`" in rewound["context"][0]["content"]
            assert sid not in rewound["context"][0]["content"] and fid not in rewound["context"][0]["content"]
        assert f"on branch `agent/{sid}`" in instructions(m, sid)
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_a_projects_own_instructions_keep_the_parents_branch_name(tmp_path):
    """They come after the harness's own sentence, whatever they quote."""
    async def body():
        cfg = project_cfg(tmp_path, str(make_repo(tmp_path / "src")))
        m = Manager(cfg, chat=Script([Completion(tool_calls=[call("write_file", 0, path="a.txt", content="a\n")]),
                                      Completion(content="done")]))
        await m.start(maintenance=False)
        s = await finished(m, m.create("go", project="proj")["id"])
        quoted = REPO_PROMPT.format(repo_name="src", branch=s["branch"], base_branch="main")
        theirs = f"\n\nProject instructions (proj):\nNever push {s['branch']}.\n\n{quoted}"
        m.db.sessions.update_session(s["id"], context=[
            {"role": "system", "content": s["context"][0]["content"] + theirs}, *s["context"][1:]])
        text = instructions(m, await fork(m, s["id"], checkpoint(m, s["id"])))
        assert text.endswith(theirs)
        assert s["branch"] not in text.removesuffix(theirs)
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_a_fork_without_a_repository_is_not_told_of_a_branch(tmp_path):
    """The parent's workspace has lost its `.git`, so the fork has the files and no branch."""
    async def body():
        m, s = await started_with_backends(tmp_path)
        shutil.rmtree(Path(s["workspace"]) / ".git")
        fid = await fork(m, s["id"], 1)
        assert m.db.sessions.get_session(fid)["branch"] == ""
        assert "Project repository" not in instructions(m, fid) and s["branch"] not in instructions(m, fid)
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("prompt", [REPO_PROMPT, MAC_REPO_PROMPT], ids=["server", "Mac"])
def test_only_the_harness_own_sentence_changes(prompt):
    def text(branch, rest=""):
        return "You are an agent.\n\n" + prompt.format(repo_name="a repo", branch=branch, base_branch="agent/one-x") + rest
    rest = "\n\nProject instructions (p):\nagent/one is special.\n\nProject repository: `x` ... on branch `agent/one`"
    assert runner.on_branch(text("agent/one", rest), "agent/two") == text("agent/two", rest)
    assert runner.on_branch(text("agent/one", rest), "") == "You are an agent." + rest
    assert runner.on_branch("You are an agent.", "agent/two") == "You are an agent."
