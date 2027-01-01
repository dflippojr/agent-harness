"""What the user wrote after the first message survives a round reset (#1364).

A reset replaces the conversation with the system text, the first message, the saved state and the latest exchange.
The scripted model below saves its state, gets a later request and resets; each test reads what the model was sent.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from harness import compaction
from harness.llm import Completion
from harness.manager import Manager
from host_git import needs_host_git
from test_checkpoints import make_repo, project_cfg
from test_daemon import call, events, make_cfg, wait_status

LICENCE = "Now add an MIT licence, in a file named LICENCE.txt."
TABS = "One more thing: indent with tabs."
BIG = "x" * 130_000  # with 3 characters a token, two thirds of the 65,536-token window


class Model:
    """Answers call N with step N (the last one from then on) and keeps a copy of what it was sent. A step may be an
    async function that does something during the call and returns the reply."""

    def __init__(self, *steps):
        self.steps, self.requests = list(steps), []

    async def __call__(self, model, messages, tools, *_args, **_kwargs):
        if tools is None:
            return Completion(content="## Done so far\nThe readme is written.")
        self.requests.append([dict(m) for m in messages])
        step = self.steps[min(len(self.requests), len(self.steps)) - 1]
        return await step() if callable(step) else step


@contextlib.asynccontextmanager
async def daemon(cfg, model):
    m = Manager(cfg, chat=model)
    await m.start(maintenance=False)
    try:
        yield m
    finally:
        await m.stop()


def does(name: str, idx: int = 0, **args) -> Completion:
    return Completion(tool_calls=[call(name, idx, **args)])


SAVE = does("update_state", 1, goal="write the readme", plan="1. readme", next_step="finish the readme")
RESET = does("reset_round", 2)


def write(path: str, content: str = "text\n", idx: int = 3) -> Completion:
    return does("write_file", idx, path=path, content=content)


def says(text: str) -> Completion:
    return Completion(content=text)


def texts(messages: list[dict]) -> list[str]:
    """The user-role messages a model call was sent, in order."""
    return [m["content"] for m in messages if m["role"] == "user"]


def resets(m: Manager, sid: str) -> list[dict]:
    return [e for e in events(m, sid, "compaction") if e["tier"] == "round_reset"]


async def ask(m: Manager, sid: str, text: str) -> dict:
    await m.send(sid, text)
    return await wait_status(m, sid, "done")


@pytest.mark.parametrize("reset", ["threshold", "explicit"])
def test_a_later_runs_request_is_in_every_call_after_a_reset(tmp_path, reset):
    first = write("big.txt", BIG) if reset == "threshold" else RESET
    model = Model(write("README.md"), SAVE, says("The readme is done."),
                  first, write("LICENCE.txt"), write("more.txt"), says("The licence is added."))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, LICENCE)
            assert resets(m, sid)  # the one at the threshold comes twice: the big call is the latest exchange at first
    asyncio.run(body())
    later = model.requests[3:]
    assert len(later) == 4
    assert [texts(r).count(LICENCE) for r in later] == [1, 1, 1, 1]


def test_a_state_saved_after_the_request_does_not_replace_its_words(tmp_path):
    resaved = does("update_state", 4, goal="add a licence")
    model = Model(SAVE, says("done"), resaved, RESET, write("LICENCE.txt"), says("added"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, LICENCE)
            assert len(resets(m, sid)) == 1
    asyncio.run(body())
    assert [texts(r).count(LICENCE) for r in model.requests[2:]] == [1, 1, 1, 1]


def test_a_message_sent_during_a_run_is_in_every_call_after_a_reset(tmp_path):
    box: dict = {}

    async def told_meanwhile():
        await box["m"].send(box["sid"], TABS)
        return write("README.md")

    model = Model(SAVE, told_meanwhile, RESET, write("a.txt"), write("b.txt"), says("done"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            box.update(m=m, sid=m.create("Write a readme.")["id"])
            await wait_status(m, box["sid"], "done")
            assert len(resets(m, box["sid"])) == 1
    asyncio.run(body())
    assert [texts(r).count(TABS) for r in model.requests] == [0, 0, 1, 1, 1, 1]


@needs_host_git
def test_a_forks_instruction_is_in_every_call_after_a_reset(tmp_path):
    """The fork starts from a checkpoint whose conversation already holds a later request: both stay, in order."""
    model = Model(SAVE, write("README.md"), says("done"), write("LICENCE.txt"), says("added"),
                  RESET, write("c.txt"), says("forked"))
    instruction = "Take another way: use the Apache licence."

    async def body():
        async with daemon(project_cfg(tmp_path, str(make_repo(tmp_path / "src"))), model) as m:
            sid = m.create("Write a readme.", project="proj")["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, LICENCE)
            fork = await m.fork(sid, s["turn_seq"], instruction)
            await wait_status(m, fork["id"], "done")
            assert len(resets(m, fork["id"])) == 1
    asyncio.run(body())
    for sent in model.requests[5:]:
        assert [t for t in texts(sent) if t in (LICENCE, instruction)] == [LICENCE, instruction]


def test_several_requests_stay_in_order_through_two_resets(tmp_path):
    asked = [f"Request {n}: write file {n}." for n in range(4)]
    model = Model(SAVE, says("done"), says("0"), says("1"), RESET, says("2"), RESET, write("x.txt"), says("3"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            for text in asked:
                await ask(m, sid, text)
            assert len(resets(m, sid)) == 2
    asyncio.run(body())
    assert [t for t in texts(model.requests[5]) if t in asked] == asked[:3]
    for sent in model.requests[-2:]:
        assert [t for t in texts(sent) if t in asked] == asked
        assert sum(t.startswith(compaction.STATE_TAG) for t in texts(sent)) == 1


def test_a_request_that_a_summary_took_in_is_back_after_the_next_reset(tmp_path):
    """Before the model has saved a state, a full context is summarized. The reset after it drops the summary."""
    model = Model(says("done"), write("a.txt", "a" * 90_000), write("b.txt", "b" * 90_000), SAVE, RESET,
                  write("c.txt"), says("added"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, LICENCE)
            tiers = [e["tier"] for e in events(m, sid, "compaction")]
            assert [t for t in tiers if t in ("summary", "round_reset")] == ["summary", "round_reset"]
    asyncio.run(body())
    assert [texts(r).count(LICENCE) for r in model.requests[-2:]] == [1, 1]
