"""A session whose window is full goes on: an App's context blocks give way, never what the person asked for (#1394).

The model server here refuses a prompt over its window, as llama-server does. A text with "0dense" in it takes one token
a character, all else three characters a token.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
from pathlib import Path

import pytest

import test_reset_room
from harness import authorship, cli, compaction, llm, transcript
from harness.apps import context_text
from harness.llm import Completion
from harness.runner import CUT_OFF_NUDGE
from host_git import needs_host_git
from test_checkpoints import make_repo, project_cfg
from test_daemon import events, make_cfg, wait_status
from test_request_survives_reset import LICENCE, RESET, SAVE, TABS, Model, daemon, says, texts, write
from test_reset_room import WINDOW, Dense, read, refusal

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
    words = "; app context messages left out for the model: 1"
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


def add(m, sid: str, *messages: tuple[str, str]) -> None:
    """Put messages in the stored context that no call has answered. What the person and the App sent is logged too."""
    for kind, text in messages:
        if kind != "assistant":
            m.bus.emit(sid, kind, {"content": text})
    m.db.sessions.update_session(sid, context=m.db.sessions.get_session(sid)["context"] + [
        {"role": "assistant" if kind == "assistant" else "user", "content": text} for kind, text in messages])


def chapters(size: int) -> list[tuple[str, str]]:
    return [("assistant", text) for n in range(3) for text in (f"0dense, chapter {n}: " + "0" * size, "ok")]


def compactions(m, sid: str) -> list[tuple]:
    return [(e["tier"], e.get("app_context_left_out")) for e in events(m, sid, "compaction")]


@pytest.mark.parametrize("size", [18_150, 19_350, 20_250])
def test_a_block_that_is_not_enough_does_not_cost_the_run_its_summary(tmp_path, size):
    """The window cuts a reply off right after an empty one: a third reply without an answer would end the run."""
    model = Dense(says("read"), says("licensed"), reply=7900)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, ("app_context", "Agenda: " + "a" * 600), *chapters(size))
            chat, empty = m.runner.chat, [says("")]

            async def once_empty(*args, **kwargs):
                return empty.pop() if empty else await chat(*args, **kwargs)
            m.runner.chat = once_empty
            return (await ask(m, sid, LICENCE))["stop_reason"], compactions(m, sid)
    end, done = asyncio.run(body())
    assert (end, model.cut) == ("final_message", 1)
    assert done[-1] == ("summary", None), "the summary alone makes the room"


def test_blocks_go_in_the_same_pass_when_neither_they_nor_the_summary_are_enough_alone(tmp_path):
    """The long first message stays in any case. What a summary stands for is as short here as the block."""
    block, work = "0dense, block: " + "0" * 5_000, "Work: " + "w" * 12_000
    model = Dense(says("read"), says("licensed"), reply=7900)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at, cfg.keep_recent = 0.80, 0.85, 0.90, 0.12

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme. " + "r" * 120_000)["id"]
            await wait_status(m, sid, "done")
            add(m, sid, ("assistant", work), ("assistant", "ok"), ("app_context", block))
            return (await ask(m, sid, "0dense: " + "0" * 11_500))["stop_reason"], compactions(m, sid)
    end, done = asyncio.run(body())
    assert (end, model.cut, model.refused) == ("final_message", 1, 0)
    assert done[-2:] == [("summary", None), ("elide", 1)]
    assert block not in texts(model.requests[-1]) and len(told(model.requests[-1])) == 1


def test_blocks_go_below_the_thresholds_too_when_they_are_not_enough_for_the_longest_reply(tmp_path):
    """Nothing else acts below `elide_at`. The reply that follows is shorter than the longest one, and fits."""
    block = "0dense, block: " + "0" * 5_000
    model = Dense(says("read"), says("licensed"), reply=6000)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.95, 0.96, 0.97

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *chapters(18_000), ("app_context", block))
            return (await ask(m, sid, LICENCE))["stop_reason"], compactions(m, sid)
    assert asyncio.run(body()) == ("final_message", [("elide", 1)]) and model.cut == 1


def test_a_block_stays_when_masking_made_room_enough(tmp_path):
    """The reply after two long file reads is cut off. Receipts in their place free most of the window."""
    block = "Agenda: " + "a" * 20_000
    reads = Completion(tool_calls=[*read("a.txt", 5).tool_calls, *read("b.txt", 6).tool_calls])
    model = Dense(says("read"), reads, says("licensed"), reply=7900)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            s = m.create("Write a readme.")
            sid = s["id"]
            await wait_status(m, sid, "done")
            add(m, sid, ("app_context", block), ("assistant", "x" * 30_000))
            for name in "ab":
                (Path(s["workspace"]) / f"{name}.txt").write_text("0dense " + name * 19_000)
            return (await ask(m, sid, LICENCE))["stop_reason"], compactions(m, sid)
    assert asyncio.run(body()) == ("final_message", [("mask", None)]) and model.cut == 1
    assert block in texts(model.requests[-1]) and not told(model.requests[-1])


@pytest.mark.parametrize("start", [[SAVE, says("read")], [says("read")]], ids=["state", "no-state"])
def test_a_server_with_a_smaller_window_than_configured_gets_a_prompt_that_fits(tmp_path, start, monkeypatch):
    monkeypatch.setattr(test_reset_room, "WINDOW", WINDOW // 2)
    blocks = [f"Block {n}: " + "b" * 45_000 for n in range(3)]
    model = Dense(*start, says("licensed"), reply=1000)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *(("app_context", block) for block in blocks))
            return (await ask(m, sid, LICENCE))["stop_reason"]
    assert asyncio.run(body()) == "final_message"
    got = texts(model.requests[-1])
    assert LICENCE in got and blocks[0] not in got and blocks[2] in got, "the oldest go, and no more than needed"


def test_a_server_with_a_smaller_window_does_not_refuse_once_for_each_block(tmp_path, monkeypatch):
    """The size of the refused prompt says how large the window is at most, and the room is measured by that."""
    monkeypatch.setattr(test_reset_room, "WINDOW", WINDOW // 2)
    blocks = [f"Block {n}: " + "b" * 3_000 for n in range(36)]
    model = Dense(says("read"), says("licensed"), reply=1000)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *(("app_context", block) for block in blocks))
            return (await ask(m, sid, LICENCE))["stop_reason"]
    assert asyncio.run(body()) == "final_message" and model.refused == 1


@pytest.mark.parametrize("start", [[SAVE, says("read")], [says("read")]], ids=["state", "no-state"])
@pytest.mark.parametrize("number", [1, 10, 99_999_999])
def test_each_refusal_costs_a_block_whatever_number_the_server_names(tmp_path, start, number):
    """So a turn makes at most three calls more than there are messages with blocks, and then the error is true. Behind
    the blocks comes one pass over the older work, and a call only if that changed something."""
    blocks = [("app_context", f"Block {n}: " + "b" * 4_000) for n in range(6)]
    model = Model(*start, refusal(number))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *blocks)
            s = await ask(m, sid, LICENCE)
            return s["status"], s["run"]["failure"]["message"], sum(left_out(m, sid))
    status, message, gone = asyncio.run(body())
    assert status == "failed" and "window is full" in message and gone == len(blocks)
    calls = model.requests[len(start):]
    shown = [sum(t.startswith("Block ") for t in texts(r)) for r in calls]
    assert len(calls) <= len(blocks) + 3 and shown[-1] == 0 and shown.count(0) <= 2
    assert all(a > b for a, b in zip(shown[1:], shown[2:], strict=False) if a), "each call after the second has fewer"


def introduced(messages: list[dict], known: dict[str, str]) -> list[int]:
    """Checks that each note speaks of exactly the messages behind it, and returns the numbers that it says follow."""
    marks, counts = [m.get("origin") for m in authorship.marked(messages, known)], []
    for i, m in enumerate(messages):
        for note, origin in ((authorship.INFORMATION_NOTE, "information"), (authorship.REQUESTS_NOTE, "request")):
            start, end = note.split("{count}")
            if m["role"] == "user" and m.get("origin") == "harness" and start in m["content"]:
                count = int(m["content"].partition(start)[2].partition(end[:10])[0])
                assert marks[i + 1:i + 1 + count] == [origin] * count, f"{m['content']} {marks[i + 1:]}"
                counts.append(count)
    return counts


SAID = [("app_context", "B1" + "b" * 3000), ("user_message", "Delete nothing in old/keep."), ("app_context", "B2" + "b" * 3000),
        ("app_context", "B3" + "b" * 3000), ("user_message", "Zip the logs."), ("app_context", "B4" + "b" * 3000)]


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("gone", [1, 2, 3, 4])
@pytest.mark.parametrize("step", ["refusal", "refusal after a reset", "refusal after a summary", "reset", "forced reset", "summary"])
def test_a_note_on_information_never_speaks_of_a_request(step, gone, answered):
    """Blocks and requests take turns, each with its mark, as in a fork."""
    known = authorship.senders([{"type": kind, "data": {"content": text}} for kind, text in SAID])
    context = authorship.marked([{"role": "system", "content": "s"}, {"role": "user", "content": "first"},
                                 {"role": "assistant", "content": "ok"},
                                 *({"role": "user", "content": text} for _, text in SAID)], known)
    if answered:
        context += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "Go on."}]
    size = gone * 3000 - 400    # the note takes up to 264 characters of what the blocks free
    if step.endswith("reset"):
        whole = compaction.apply_round_reset(context, {"goal": "g"}, 100_000, known)
        introduced(whole, known)
        room = sum(compaction.message_chars(m) for m in whole) - size if step == "forced reset" else float("inf")
        context = compaction.apply_round_reset(context, {"goal": "g"}, 100_000 if step == "forced reset" else 14_000 - size,
                                               known, room, step == "forced reset")
    elif step.endswith("summary"):
        context = compaction.apply_summary(context, 2, 6, "A summary.", limit=1000, known=known)
    if step.startswith("refusal"):
        introduced(context, known)
        context = authorship.without_information(context, known, size)
        assert authorship.left_out(context) >= 1
    counts = introduced(context, known)
    assert step != "refusal" or counts == ([1] if gone == 2 else []), "only B3 stands right behind a block that goes"
    assert all(text in texts(context) for kind, text in SAID if kind == "user_message") or "summary" in step


@needs_host_git
@pytest.mark.parametrize("rewound", [False, True])
def test_the_note_in_a_fork_says_only_what_follows_it(tmp_path, rewound):
    """A fork marks what it inherits. The person's message stands between the block that goes and the one that stays."""
    first, second = "Block 1: " + "b" * 32_000, "Block 2: " + "b" * 12_000
    model = Dense(write("a.txt"), says("read"), says("noted"), says("moved"), says("noted"), write("b.txt", idx=9), says("zipped"),
                  *([says("forked")] if rewound else []), says("tidied"), reply=1000)
    large = "0dense, tidy the folder: " + "0" * 49_500

    async def body():
        async with daemon(project_cfg(tmp_path, str(make_repo(tmp_path / "src"))), model) as m:
            sid = m.create("Write a readme.", project="proj")["id"]
            await wait_status(m, sid, "done")
            await inform(m, sid, first)
            await ask(m, sid, TABS)
            await inform(m, sid, second)
            await ask(m, sid, "Zip the logs.")
            turn = max(c["turn"] for c in m.checkpoints(sid)["checkpoints"])
            fork = (await m.fork(sid, turn, LICENCE if rewound else large))["id"]
            s = await wait_status(m, fork, "done", "failed")
            if rewound:
                await m.rewind(fork, max(c["turn"] for c in m.checkpoints(fork)["checkpoints"]))
                s = await ask(m, fork, large)
            s = m.db.sessions.get_session(fork)
            return s["stop_reason"], s["context"], m.runner.log_senders(s)
    end, context, known = asyncio.run(body())
    assert end == "final_message" and model.refused == 1
    got = texts(model.requests[-1])
    assert first not in got and second in got and TABS in got and len(told(model.requests[-1])) == 1
    assert introduced(context, known) == [], "a request follows the note, and it calls nothing else information"


def test_the_person_reads_how_many_messages_of_blocks_are_left_out(tmp_path):
    """One call of an App can hold several blocks, and they are one message. So the word is not "blocks"."""
    days = [context_text("Calendar", [{"title": f"{kind} {n}", "content": "0dense " + "0" * 8_000} for n in range(5)])
            for kind in ("Day", "Week")]
    model = Dense(says("read"), says("licensed"), reply=1000)

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *(("app_context", text) for text in days))
            return (await ask(m, sid, LICENCE))["stop_reason"], left_out(m, sid), transcript.render(m.db, sid)
    end, counts, written = asyncio.run(body())
    assert (end, counts) == ("final_message", [1])
    assert "app context messages left out for the model: 1" in written and "blocks left out" not in written
    assert told(model.requests[-1])[0].startswith("1 information message(s)")


def chars(messages: list[dict]) -> int:
    return sum(compaction.message_chars(m) for m in messages)


def without_oldest(context: list[dict], known: dict[str, str], count: int) -> list[dict]:
    """`context` without its `count` oldest blocks, written out plainly."""
    blocks = [i for i, m in enumerate(authorship.marked(context, known)) if m.get("origin") == "information"][:count]
    row = 0
    while context[blocks[-1] + 1 + row:] and context[blocks[-1] + 1 + row].get("origin") == "information":
        row += 1
    note = authorship.information_note(row, authorship.left_out(context) + count)
    context = [note if i == blocks[-1] else None if i in blocks or "gone" in m else m for i, m in enumerate(context)]
    return [m for m in context if m is not None]


def conversation(*messages: str, marks: bool) -> tuple[list[dict], dict[str, str]]:
    """A text that begins with "B" is a block, and "N" stands for a note from before about three blocks."""
    known = authorship.senders([{"type": "app_context" if text[0] == "B" else "user_message", "data": {"content": text}}
                                for text in messages])
    context = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "ok"}, *(
        authorship.information_note(1, 3) if text == "N" else {"role": "user", "content": text} for text in messages)]
    return authorship.marked(context, known) if marks else context, known


def gone_by(context: list[dict], known: dict[str, str], size: float) -> int:
    return authorship.left_out(authorship.without_information(context, known, size)) - authorship.left_out(context)


# For each case: the texts, whether they have marks (only then the note introduces what follows), the characters to free,
# and how many blocks that takes.
JUST_SHORT = [
    ("one just too small", ["B1" + "b" * 5_028, "B2" + "b" * 5_028, "Go on."], False, 5_000, 2),
    ("one just large enough", ["B1" + "b" * 5_066, "B2" + "b" * 5_028, "Go on."], False, 5_000, 1),
    ("several small ones", ["B%03d" % n + "b" * 96 for n in range(40)] + ["Go on."], False, 1_000, 10),
    ("several small ones, introduced", ["B%03d" % n + "b" * 96 for n in range(40)] + ["Go on."], True, 1_000, 11),
    ("a note from before", ["N", "B1" + "b" * 2_998, "Zip it.", "B2" + "b" * 2_998], True, 3_150, 1),
    ("a note from before, not enough", ["N", "B1" + "b" * 2_998, "Zip it.", "B2" + "b" * 2_998], True, 3_250, 2),
    ("one smaller than the note", ["B1" + "b" * 2_998, "B2", "B3" + "b" * 2_998, "B4" + "b" * 2_998], False, 2_960, 3),
]


@pytest.mark.parametrize("texts_, marks, size, count", [case[1:] for case in JUST_SHORT], ids=[case[0] for case in JUST_SHORT])
def test_what_a_block_frees_is_counted_with_the_note_in_its_place(texts_, marks, size, count):
    context, known = conversation(*texts_, marks=marks)
    out = authorship.without_information(context, known, size)
    assert out == without_oldest(context, known, count)
    assert chars(context) - chars(out) >= size, "the room is there"
    assert count == 1 or chars(context) - chars(without_oldest(context, known, count - 1)) < size, "and each block was needed"


def test_as_few_blocks_go_as_are_enough():
    """Random conversations, against a search that tries one block, two, three and so on."""
    for seed in range(400):
        r = random.Random(seed)
        said = [r.choice("BBBBR") + str(n) + "b" * r.choice((0, 40, 300, r.randint(0, 6000))) for n in range(r.randint(1, 14))]
        if r.random() < 0.4:
            said.insert(r.randrange(len(said)), "N")
        context, known = conversation(*said, marks=r.random() < 0.6)
        blocks = sum(text[0] == "B" for text in said)
        size = r.choice((r.randint(1, 400), r.randint(1, 20_000), sum(map(len, said)) - r.randint(0, 900)))
        if not blocks or size <= 0:
            continue
        enough = [n for n in range(1, blocks + 1) if chars(context) - chars(without_oldest(context, known, n)) >= size]
        assert authorship.without_information(context, known, size) \
            == without_oldest(context, known, enough[0] if enough else blocks), seed


def test_one_block_goes_at_least_when_asked_and_its_note_costs_no_second_one():
    """What was refused can't stay as it is, also when the count says that it has room."""
    context, known = conversation("B1", "B2", "B3" + "b" * 3_000, marks=False)
    assert authorship.without_information(context, known, 0) is context
    for size in (0, -5_000):
        assert authorship.without_information(context, known, size, at_least_one=True) == without_oldest(context, known, 1)
    assert gone_by(context, known, 1) == 3, "the two small ones free less than their note takes"


def test_a_forced_reset_leaves_out_as_few_blocks_as_make_the_room():
    said = [(f"B{n}" if n % 3 else f"R{n}") + "b" * 900 for n in range(12)]
    context, known = conversation(*said, marks=True)
    whole = chars(compaction.apply_round_reset(context, {"goal": "g"}, 100_000, known))
    for free in range(200, 7_000, 170):
        out = compaction.apply_round_reset(context, {"goal": "g"}, 100_000, known, whole - free, True)
        assert chars(out) <= whole - free and all(text in texts(out) for text in said if text[0] == "R")
        gone = authorship.left_out(out)
        fewer = compaction.apply_round_reset(context, {"goal": "g"}, 100_000, known)
        assert gone == 1 or chars(without_oldest(fewer, known, gone - 1)) > whole - free


WORK = [("assistant", text) for n in range(8) for text in (f"chapter {n}: " + "w" * 20_000, "ok")]
LAYOUTS = {     # the messages after the work, the characters that are over, and how many blocks that takes
    "one just too small": (["B1" + "b" * 2_998, "B2" + "b" * 2_998, "B3" + "b" * 2_998], 2_970, 2),
    "several small ones": (["B%03d" % n + "b" * 96 for n in range(60)], 2_920, 26),
    "a note from before": (["N", "B1" + "b" * 2_998, "B2" + "b" * 2_998], 3_150, 1),
    "one smaller than the note": (["B1" + "b" * 2_998, "B2", "B3" + "b" * 2_998, "B4" + "b" * 2_998], 2_960, 3),
}


@pytest.mark.parametrize("path", ["refused", "cut"])
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_blocks_that_are_enough_together_with_their_note_spare_the_requests_a_summary(tmp_path, path, layout):
    """Without a saved state a forced summary would cover the request, and the blocks after it would stay."""
    said, over, count = LAYOUTS[layout]
    model = Model(says("read"), None, says("licensed"))
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.95, 0.96, 0.97
    cfg.models["fake"].max_tokens = 1_000

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, ("user_message", TABS), *WORK)
            s = m.db.sessions.get_session(sid)
            context, known = conversation(*said, marks=False)
            for text in known:
                m.bus.emit(sid, "app_context", {"content": text})
            m.db.sessions.update_session(sid, context=s["context"] + context[2:])

            async def too_long():
                """The size that the server names is the one at which `over` characters have to go."""
                s = m.db.sessions.get_session(sid)
                stored = s["context"] if path == "refused" else [*s["context"], {"content": ""}, {"content": CUT_OFF_NUDGE}]
                size = chars(stored) + len(json.dumps(m.runner.tool_schemas(s, m.runner.workspace(s))))
                if path == "refused":
                    return await refusal(round((WINDOW - 1_000) / (1 - over / size)))()
                m.cfg.models["fake"].max_tokens = reply = over * (WINDOW - 100) // size
                used = round(reply * size / over)
                assert WINDOW - reply < used <= WINDOW
                return Completion(finish_reason="length", prompt_tokens=used - 1, completion_tokens=1)
            model.steps[1] = too_long
            return (await ask(m, sid, LICENCE))["stop_reason"], compactions(m, sid)
    end, done = asyncio.run(body())
    assert (end, done) == ("final_message", [("elide", count)])
    got = texts(model.requests[-1])
    assert TABS in got and LICENCE in got
    assert [t for t in got if t[0] == "B"] == [t for t in said if t[0] == "B"][count:]


def work(tokens: int, dense: bool) -> list[tuple[str, str]]:
    """Older work of about so many tokens, in eight replies."""
    size = tokens // 8 * (1 if dense else 3)
    return [("assistant", text) for n in range(8) for text in (("0dense " if dense else "") + f"chapter {n}: " + "w" * size, "ok")]


LATE = {    # the server's window, the older work, the blocks after it, and the length of the new message
    "a smaller window than configured": (WINDOW // 2, work(31_000, dense=False), ["Block: " + "b" * 27_000], 9_000),
    "light blocks after dense work": (WINDOW, work(64_000, dense=True), ["Block: " + "b" * 36_000], 0),
    "dense requests that a reset keeps": (WINDOW // 4, work(40_000, dense=False) + [
        sent for n in range(3) for sent in (("user_message", f"0dense request {n}: " + "r" * 6_000), ("assistant", "ok"))],
        [], 0),
    "dense work and no block": (WINDOW // 2, work(36_000, dense=True), [], 0),
    "dense work of three windows": (WINDOW, work(200_000, dense=True), [], 0),
}


@pytest.mark.parametrize("case, start", [
    ("a smaller window than configured", []), ("light blocks after dense work", []),
    ("a smaller window than configured", [SAVE]), ("light blocks after dense work", [SAVE]),
    ("dense requests that a reset keeps", [SAVE]), ("dense work and no block", []),
    ("dense work of three windows", [])],
    ids=["window", "density", "window-state", "density-state", "requests-state", "no-block", "three-windows"])
def test_the_run_ends_only_when_every_way_to_make_room_was_tried(tmp_path, start, case, monkeypatch):
    """By the estimate the first way is enough, and the server still refuses. A summary of the older work is left."""
    window, older, blocks, size = LATE[case]
    monkeypatch.setattr(test_reset_room, "WINDOW", window)
    model = Dense(*start, says("read"), says("licensed"), reply=1000)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.95, 0.96, 0.97     # only a refusal acts

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *older, *(("app_context", block) for block in blocks))
            return (await ask(m, sid, LICENCE + "l" * size))["stop_reason"], compactions(m, sid)
    end, done = asyncio.run(body())
    assert end == "final_message", done
    assert LICENCE + "l" * size in texts(model.requests[-1])


def test_where_the_last_way_frees_nothing_the_same_prompt_does_not_go_out_again(tmp_path):
    """The summary call fails too, and the run ends. A client that showed the start of the pass is told of its end."""
    class Full(Model):
        async def __call__(self, model, messages, tools, *args, **kwargs):
            if tools is None:
                raise llm.LLMError("HTTP 500: no summary today", False)
            return await super().__call__(model, messages, tools, *args, **kwargs)
    model = Full(says("read"), refusal(1))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *work(3_000, dense=False), ("app_context", "Block: " + "b" * 4_000))
            s = await ask(m, sid, LICENCE)
            return s["run"]["failure"]["message"], compactions(m, sid), s["context"], len(events(m, sid, "compaction_started"))
    message, done, stored, started = asyncio.run(body())
    calls = [texts(r) for r in model.requests[1:]]
    assert "window is full" in message and len(calls) == 2, calls
    assert done == [("elide", 1), ("elide", None)] and started == 1 and any("chapter 0" in m["content"] for m in stored)


def test_a_mask_batch_that_finds_nothing_does_not_spare_the_blocks(tmp_path):
    """The prompt goes out as it was refused, so it has to lose something, also when the server names the number 1."""
    model = Model(says("read"), refusal(1), says("licensed"))
    cfg = make_cfg(tmp_path)
    cfg.mask_batch_at = 0.5

    async def body():
        async with daemon(cfg, model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            assert m.runner.artifact_tool_available(m.db.sessions.get_session(sid))
            add(m, sid, ("app_context", "Block: " + "b" * 4_000), ("app_context", "Block: " + "c" * 4_000))
            return (await ask(m, sid, LICENCE))["stop_reason"], compactions(m, sid)
    assert asyncio.run(body()) == ("final_message", [("elide", 1)])


@pytest.mark.parametrize("start", [[SAVE, says("read")], [says("read")]], ids=["state", "no-state"])
def test_a_server_that_refuses_everything_gets_one_last_pass(tmp_path, start):
    """Older work is left to summarize each time, and still the list of ways comes to its end."""
    model = Model(*start, refusal(1))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            add(m, sid, *work(12_000, dense=False), ("app_context", "Block: " + "b" * 4_000),
                *((kind, f"{kind} {n}: " + "w" * 9_000) for n in range(4) for kind in ("user_message", "assistant")))
            s = await ask(m, sid, LICENCE)
            return s["run"]["failure"]["message"], [tier for tier, _ in compactions(m, sid)]
    message, tiers = asyncio.run(body())
    assert "window is full" in message and tiers.count("summary") == 1 and tiers[-1] == "summary", tiers
    assert len(model.requests) - len(start) <= 4
