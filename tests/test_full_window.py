"""A session whose window is full goes on: an App's context blocks give way, never what the person asked for (#1394).

The model server here refuses a prompt over its window, as llama-server does. A text with "0dense" in it takes one token
a character, all else three characters a token.
"""
from __future__ import annotations

import argparse
import asyncio

import pytest

from harness import authorship, cli, compaction, transcript
from host_git import needs_host_git
from test_checkpoints import make_repo, project_cfg
from test_daemon import events, make_cfg, wait_status
from test_request_survives_reset import LICENCE, RESET, SAVE, TABS, Model, daemon, says, texts, write
from test_reset_room import WINDOW, Dense, refusal

FIRST = "Read this: " + "f" * 60_000
ORDER = "0dense. Sort the folder old. " + "Zip it. " * 600 + "But delete nothing in old/keep."
LARGE, MIDDLE, SMALL = ("0dense, block %d: " % n + "0" * size for n, size in enumerate((42_000, 8_000, 4_000)))
LEFT_OUT = "information message(s) from an app are left out"


def told(messages: list[dict]) -> list[str]:
    return [t for t in texts(messages) if LEFT_OUT in t]


def left_out(m, sid: str) -> list[int]:
    return [e["app_context_left_out"] for e in events(m, sid, "compaction") if "app_context_left_out" in e]


async def ask(m, sid: str, text: str, kind: str = "user_message") -> dict:
    await m.send(sid, text, kind=kind)
    return await wait_status(m, sid, "done", "failed")


async def inform(m, sid: str, block: str) -> dict:
    return await ask(m, sid, block, kind="app_context")


@pytest.mark.parametrize("start", [[SAVE, says("read")], [says("read")]], ids=["state", "no-state"])
def test_a_short_message_after_blocks_that_filled_the_window_gets_an_answer(tmp_path, start):
    model = Dense(*start, says("sorted"), says("informed"), reply=1000)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create(FIRST)["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, ORDER)
            ends = [(await inform(m, sid, block))["stop_reason"] for block in (LARGE, MIDDLE, SMALL)]
            return [*ends, (await ask(m, sid, LICENCE))["stop_reason"]], left_out(m, sid)
    ends, counts = asyncio.run(body())
    assert ends == ["final_message"] * 4
    assert all(ORDER in texts(r) for r in model.requests[len(start):]), "no block takes the room of what the person asked"
    assert LICENCE in texts(model.requests[-1]) and LARGE not in texts(model.requests[-1])
    assert told(model.requests[-1]) and sum(counts) >= 1


@pytest.mark.parametrize("start", [[SAVE, says("read")], [says("read")]], ids=["state", "no-state"])
def test_a_session_that_is_stuck_already_goes_on_and_only_the_oldest_block_goes(tmp_path, start, capsys):
    """Its stored context holds three blocks that no call has answered, as the version before left it."""
    model = Dense(*start, says("sorted"), says("licensed"), reply=1000)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create(FIRST)["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, ORDER)
            for block in (LARGE, MIDDLE, SMALL):
                m.bus.emit(sid, "app_context", {"content": block})
            m.db.sessions.update_session(
                sid, context=s["context"] + [{"role": "user", "content": b} for b in (LARGE, MIDDLE, SMALL)])
            s = await ask(m, sid, LICENCE)
            return s["stop_reason"], events(m, sid, "compaction"), transcript.render(m.db, sid)
    end, done, written = asyncio.run(body())
    got = texts(model.requests[-1])
    assert end == "final_message"
    assert [t for t in got if t in (ORDER, LARGE, MIDDLE, SMALL, LICENCE)] == [ORDER, MIDDLE, SMALL, LICENCE]
    assert len(told(model.requests[-1])) == 1 and told(model.requests[-1])[0].startswith("1 ")
    done = [e for e in done if "app_context_left_out" in e]
    assert [e["app_context_left_out"] for e in done] == [1]
    words = "; app context blocks left out for the model: 1"
    assert sum(words in line for line in written.splitlines()) == 1
    cli._print_event("compaction", done[0], argparse.Namespace(full=False))
    assert words in capsys.readouterr().out


@pytest.mark.parametrize("start", [[SAVE, says("read")], [says("read")]], ids=["state", "no-state"])
def test_blocks_go_one_after_the_other_until_the_server_takes_the_prompt(tmp_path, start):
    """What is enough by the first count of the server can still be too much by the next one."""
    blocks = [f"Block {n}: " + "b" * 20_000 for n in range(6)]
    model = Model(*start, refusal(75_000), refusal(70_000), refusal(66_000), says("licensed"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            s = await wait_status(m, sid, "done")
            for block in blocks:
                m.bus.emit(sid, "app_context", {"content": block})
            m.db.sessions.update_session(sid, context=s["context"] + [{"role": "user", "content": b} for b in blocks])
            return (await ask(m, sid, LICENCE))["stop_reason"], left_out(m, sid)
    end, counts = asyncio.run(body())
    assert end == "final_message" and len(counts) == 3, "each refusal costs at least one"
    for request, gone in zip(model.requests[-3:], (sum(counts[:n]) for n in (1, 2, 3)), strict=True):
        assert [t for t in texts(request) if t in (*blocks, LICENCE)] == [*blocks[gone:], LICENCE], "the oldest go first"
        assert [t.split()[0] for t in told(request)] == [str(gone)], "one note for all of them"


def test_a_block_stays_when_a_reset_makes_room_enough(tmp_path):
    work = [write(f"{n}.txt", "t" * 12_000, idx=n) for n in range(11)]
    model = Dense(SAVE, *work, says("read"), says("informed"), reply=1000)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.95, 0.96, 0.97  # only the refusal acts
    block = "0dense, block: " + "0" * 20_000

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            return (await inform(m, sid, block))["stop_reason"], left_out(m, sid)
    assert asyncio.run(body()) == ("final_message", []) and model.refused == 1
    assert block in texts(model.requests[-1]) and not told(model.requests[-1])


def test_without_a_saved_state_a_reply_the_window_cut_off_costs_a_block_and_not_the_run(tmp_path):
    block = "0dense, block: " + "0" * 58_000
    model = Dense(says("read"), says("licensed"), reply=6000)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.95, 0.96, 0.97

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme.")["id"]
            s = await wait_status(m, sid, "done")
            m.bus.emit(sid, "app_context", {"content": block})
            m.db.sessions.update_session(sid, context=s["context"] + [{"role": "user", "content": block}])
            return (await ask(m, sid, LICENCE))["stop_reason"], left_out(m, sid)
    assert asyncio.run(body()) == ("final_message", [1])
    assert [block in texts(r) for r in model.requests[1:]] == [True, False] and model.refused == 0
    assert all(LICENCE in texts(r) for r in model.requests[1:])


@needs_host_git
def test_when_nothing_can_be_given_up_the_error_says_what_the_person_can_do(tmp_path):
    model = Dense(write("README.md"), says("read"), says("licensed"), reply=1000)

    async def body():
        async with daemon(project_cfg(tmp_path, str(make_repo(tmp_path / "src"))), model) as m:
            sid = m.create("Write a readme.", project="proj")["id"]
            first = await wait_status(m, sid, "done")
            s = await ask(m, sid, "0dense: " + "0" * (WINDOW + 1000))
            failed = (s["status"], s["run"]["failure"]["message"])
            await m.rewind(sid, first["turn_seq"])
            return *failed, (await ask(m, sid, LICENCE))["stop_reason"]
    status, message, end = asyncio.run(body())
    assert status == "failed" and "exceeds the available context size" in message
    assert "window is full" in message and "start a new session, or rewind this one to an earlier checkpoint if it has one" in message
    assert end == "final_message", "what the message says works"


def test_a_block_that_an_ordinary_reset_has_no_room_for_is_named_too(tmp_path):
    """The requests take most of the limit. The note stays through the next reset, and the event counts a block once."""
    block, long = "Context from the app: " + "b" * 15_000, "Build this: " + "r" * 12_000
    model = Model(SAVE, says("one"), says("two"), says("three"), RESET, write("a.txt"), RESET, write("b.txt"), says("four"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await inform(m, sid, block)
            await ask(m, sid, long)
            await ask(m, sid, TABS)
            return left_out(m, sid)
    assert asyncio.run(body()) == [1]
    for request in (model.requests[5], model.requests[-1]):
        assert block not in texts(request) and [t[:2] for t in told(request)] == ["1 "]
        assert long in texts(request) and TABS in texts(request)


def test_a_block_stays_when_only_the_estimate_calls_the_window_full(tmp_path):
    """The server hasn't refused anything: a reset before the call leaves the block to it."""
    block = "Context from the app: " + "b" * 170_000
    model = Model(SAVE, says("read"), says("informed"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await inform(m, sid, block)
            return [e["tier"] for e in events(m, sid, "compaction")], left_out(m, sid)
    assert asyncio.run(body()) == (["round_reset"], [])
    assert block in texts(model.requests[-1])


def test_a_block_that_a_summary_has_no_room_to_carry_is_named_once(tmp_path):
    """A reset after a summary puts back what the summary carries. This block is past the limit for that."""
    block, long = "Context from the app: " + "b" * 15_000, "Build this: " + "r" * 12_000
    model = Model(says("one"), says("two"), says("three " + "t" * 60_000), refusal(900_000), says("A summary."),
                  SAVE, RESET, write("a.txt"), says("four"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await inform(m, sid, block)
            await ask(m, sid, long)
            await ask(m, sid, TABS)
            await ask(m, sid, LICENCE)
            return [(e["tier"], e.get("app_context_left_out")) for e in events(m, sid, "compaction")]
    assert asyncio.run(body()) == [("summary", 1), ("round_reset", None)]
    assert long in texts(model.requests[-1])
    for request in model.requests[5:]:      # right after the summary, and after the reset
        assert block not in texts(request) and [t[:2] for t in told(request)] == ["1 "]


def test_a_later_summary_keeps_the_note_on_blocks_left_out_before(tmp_path):
    block = "Context from the app: " + "b" * 30_000
    model = Model(says("one"), refusal(80_000), says("two"), says("three " + "t" * 60_000), refusal(900_000),
                  says("A summary."), says("four"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme. " + "r" * 30_000)["id"]
            await wait_status(m, sid, "done")
            await inform(m, sid, block)
            await ask(m, sid, LICENCE)
            await ask(m, sid, TABS)
            return [(e["tier"], e.get("app_context_left_out")) for e in events(m, sid, "compaction")]
    assert asyncio.run(body()) == [("elide", 1), ("summary", None)]
    for request in (model.requests[2], model.requests[-1]):
        assert block not in texts(request) and [t[:2] for t in told(request)] == ["1 "]


def test_what_the_person_sent_is_no_block_whoever_else_sent_it():
    """Two blocks and a request after the last reply: only the blocks go, and the note stands where the last one was."""
    def user(text: str) -> dict:
        return {"role": "user", "content": text}
    known = authorship.senders([{"type": kind, "data": {"content": text}} for kind, text in (
        ("app_context", "both"), ("user_message", "both"), ("app_context", "one"), ("app_context", "two"))])
    context = [user("first"), {"role": "assistant", "content": "ok"}, user("both"), user("one"), user("two")]
    out = authorship.without_information(context, known, 1_000_000)
    assert [m["content"] for m in out[:3]] == ["first", "ok", "both"]
    assert len(out) == 4 and out[3]["content"].startswith("2 ") and authorship.left_out(out) == 2
    assert authorship.without_information(out, known, 1_000_000) == out, "nothing is left to give up"
    assert all(m.keys() == {"role", "content"} for m in authorship.for_model(out)), "the count stays here"
    assert compaction.message_chars(out[3]) < 300
