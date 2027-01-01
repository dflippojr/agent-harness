"""A round reset leaves room for the next reply, and a store that an older version wrote to still reads right (#1364).

The model server here has a window: it refuses a longer prompt, as llama-server does, and ends a reply that doesn't fit.
"""
from __future__ import annotations

import argparse
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from harness import cli, compaction, llm, transcript
from harness.api import create_app
from harness.llm import Completion, LLMError
from harness.manager import Manager
from harness.runner import CONTINUE_NUDGE
from host_git import needs_host_git
from test_checkpoints import make_repo, project_cfg
from test_daemon import call, events, make_cfg, wait_status
from test_phase6 import wait_for
from test_request_survives_reset import LICENCE, RESET, SAVE, TABS, Model, ask, daemon, resets, says, texts, write

WINDOW = 65_536


class Server(Model):
    """Model with a window. `ratio` is its characters a token; the harness assumes 3 until it has measured them. A reply
    takes `reply` tokens, and a step that was refused or cut comes again."""

    def __init__(self, *steps, ratio=3.0, reply=4000):
        super().__init__(*steps)
        self.ratio, self.reply, self.at, self.refused, self.cut = ratio, reply, 0, 0, 0

    @staticmethod
    def size(messages, tools) -> int:
        return sum(compaction.message_chars(m) for m in messages) + len(json.dumps(tools or []))

    async def __call__(self, model, messages, tools, *_args, **_kwargs):
        sent = llm._payload(model, messages, tools, None, None, None)["messages"]
        prompt = int(self.size(sent, tools) / self.ratio)
        if prompt > WINDOW:
            self.refused += 1
            raise LLMError(f"HTTP 400: request ({prompt} tokens) {llm.CONTEXT_OVERFLOW} ({WINDOW} tokens)")
        if tools is None:
            return Completion(content="## Done so far\nThe readme is written.", prompt_tokens=prompt)
        self.requests.append(sent)
        if prompt + self.reply > WINDOW:
            self.cut += 1
            return Completion(finish_reason="length", prompt_tokens=prompt, completion_tokens=WINDOW - prompt)
        step = self.steps[min(self.at, len(self.steps) - 1)]
        self.at += 1
        return Completion(content=step.content, tool_calls=step.tool_calls, prompt_tokens=prompt, completion_tokens=self.reply)


class Dense(Server):
    """A message with "0dense" in it takes one token a character, all else three characters a token."""

    async def __call__(self, model, messages, tools, *args, **kwargs):
        size, dense = self.size(messages, tools), sum(compaction.message_chars(m) for m in messages if "0dense" in str(m))
        self.ratio = 3 * size / (size + 2 * dense)
        return await super().__call__(model, messages, tools, *args, **kwargs)


def read(path: str, idx: int) -> Completion:
    return Completion(tool_calls=[call("read_file", idx, path=path)])


def session(tmp_path, model, first: str, *later: str, cfg=None) -> tuple[list[str], list[str]]:
    """How each run ended, and the compaction tiers."""
    async def body():
        async with daemon(cfg or make_cfg(tmp_path), model) as m:
            sid = m.create(first)["id"]
            ends = [await wait_status(m, sid, "done", "failed")]
            for text in later:
                await m.send(sid, text)
                ends.append(await wait_status(m, sid, "done", "failed"))
            return [s["stop_reason"] for s in ends], [e["tier"] for e in events(m, sid, "compaction")]
    return asyncio.run(body())


# room for the next reply
@pytest.mark.parametrize("size", [155_000, 168_000])
def test_a_long_first_message_leaves_the_session_working(tmp_path, size):
    """The first message alone holds the context over `reset_at`. Each reset frees little, and is needed all the same."""
    work = [write(f"{n}.txt", "t" * 3000, idx=n) for n in range(12)]
    model = Server(SAVE, *work[:6], says("one"), *work[6:], says("two"), says("three"), reply=1200)
    ends, _ = session(tmp_path, model, "Long task: " + "f" * size, LICENCE, TABS)
    assert ends == ["final_message"] * 3
    assert (model.refused, model.cut) == (0, 0)
    assert [texts(r).count(LICENCE) for r in model.requests[8:15]] == [1] * 7, "every call of its run"


def test_older_requests_give_way_before_the_newest_when_room_is_short(tmp_path):
    """The two older requests are within the limit, but with them there is no room for a reply."""
    older = [f"Older {n}: " + "o" * 8000 for n in range(2)]
    model = Server(SAVE, says("0"), says("1"), says("2"), RESET, write("a.txt"), says("3"))
    ends, _ = session(tmp_path, model, "Long task: " + "f" * 152_000, *older, LICENCE)
    assert ends == ["final_message"] * 4 and (model.refused, model.cut) == (0, 0)
    last = texts(model.requests[-1])
    assert LICENCE in last and sum(t in last for t in older) < 2


def test_a_refused_prompt_is_reset_when_the_measured_ratio_is_off(tmp_path):
    """A script with more than one token a character: the harness counts at least 1.5 characters a token, so the context is
    full long before the threshold says so."""
    work = [write(f"{n}.txt", "t" * 6000, idx=n) for n in range(9)]
    model = Server(SAVE, *work, says("one"), *work, says("two"), ratio=0.7)
    ends, _ = session(tmp_path, model, "Write a readme.", LICENCE)
    assert ends == ["final_message"] * 2 and model.refused + model.cut > 0
    assert LICENCE in texts(model.requests[-1])


def test_a_request_the_server_has_no_room_for_keeps_its_start_and_end(tmp_path):
    """It is whole until the window ends a reply, and only then shortened."""
    huge = "START of it: " + "h" * 30_000 + " END of it"
    model = Server(SAVE, says("one"), write("a.txt", "t" * 1500), write("b.txt"), says("two"), reply=3000)
    ends, _ = session(tmp_path, model, "Long task: " + "f" * 147_000, huge)
    assert ends == ["final_message"] * 2
    last = next(t for t in texts(model.requests[-1]) if t.startswith("START of it"))
    assert last != huge and last.endswith("END of it") and len(last) > 5000
    assert model.cut == 1 and [huge in texts(r) for r in model.requests[2:5]] == [True, True, False]


def test_results_that_are_masked_away_do_not_count_as_room_the_request_took(tmp_path):
    """The refused prompt held a large result that the model had used. Without it the request fits whole."""
    async def too_long():
        raise LLMError(f"HTTP 400: request (110000 tokens) {llm.CONTEXT_OVERFLOW} ({WINDOW} tokens)")
    asked = "START of it: " + "h" * 50_000
    model = Model(SAVE, says("one"), write("big.txt", ("x" * 79 + "\n") * 600), read("big.txt", idx=1), write("a.txt", idx=2), too_long,
                  write("b.txt", idx=3), says("two"))
    cfg = make_cfg(tmp_path)
    cfg.mask_batch_at, cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.84, 0.85, 0.9, 0.95  # only the refusal acts
    ends, tiers = session(tmp_path, model, "Write a readme.", asked, cfg=cfg)
    assert ends == ["final_message"] * 2 and tiers == ["mask", "round_reset"]
    assert all(asked in texts(r) for r in model.requests[2:])


def refusal(tokens: int):
    async def too_long():
        raise LLMError(f"HTTP 400: request ({tokens} tokens) {llm.CONTEXT_OVERFLOW} ({WINDOW} tokens)")
    return too_long


def cut_reply(tokens: int) -> Completion:
    return Completion(finish_reason="length", prompt_tokens=WINDOW - tokens, completion_tokens=tokens)


@pytest.mark.parametrize("trouble", [[refusal(900_000)], [cut_reply(300), cut_reply(200)]], ids=["refused", "cut-twice"])
def test_an_ordinary_request_is_never_cut(tmp_path, trouble):
    """However little room there is: a limit in its middle can be what matters most."""
    order = f"Tidy the folder old. {'Sort it by year. ' * 20}But don't delete anything in old/keep. {'Zip it. ' * 40}"
    model = Model(SAVE, says("one"), write("a.txt"), *trouble, *[write(f"{n}.txt", idx=n) for n in range(3)], says("two"))
    ends, tiers = session(tmp_path, model, "Write a readme.", order)
    assert 600 < len(order) < 2000 and ends == ["final_message"] * 2 and "round_reset" in tiers
    assert all(order in texts(r) for r in model.requests[2:])


def test_a_cut_request_is_whole_again_as_soon_as_it_fits(tmp_path, capsys):
    """The refused prompt ends with a large exchange that a reset can't drop. One call later it can, and does, far below
    the threshold. The person reads in the event and the transcript that the message was shortened."""
    asked = "START of it: " + "h" * 50_000
    model = Model(SAVE, says("one"), write("big.txt", "b" * 50_000), refusal(80_000), write("a.txt", idx=1),
                  write("b.txt", idx=2), says("two"))
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.85, 0.9, 0.95  # only the refusal acts

    async def body():
        async with daemon(cfg, model) as m:
            read, m.runner.log_senders = m.runner.log_senders, lambda s: reads.append(len(model.requests)) or read(s)
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, asked)
            return events(m, sid, "compaction"), transcript.render(m.db, sid)
    reads: list[int] = []
    done, written = asyncio.run(body())
    assert [asked in texts(r) for r in model.requests[2:]] == [True, True, False, True, True]
    assert reads == [4, 5], "the event log is read once for each of the two resets, and for no other call"
    assert [(e["tier"], e.get("newest_message_shortened")) for e in done] == [("round_reset", True), ("round_reset", None)]
    told = [line for line in written.splitlines() if "Round reset" in line]
    assert ["newest message was shortened for the model" in line for line in told] == [True, False]
    for e in done:
        cli._print_event("compaction", e, argparse.Namespace(full=False))
    told = [line for line in capsys.readouterr().out.splitlines() if "round reset" in line]
    assert ["newest message was shortened for the model" in line for line in told] == [True, False]


def test_what_made_the_prompt_too_long_does_not_keep_the_request_cut(tmp_path):
    """A dense text, here one token a character, was refused beside a request of three characters a token. Once a reset
    has dropped it and a call shows how long the rest is, the request comes back."""
    asked = "START of it: " + "h" * 110_000
    model = Dense(SAVE, says("one"), write("dense.txt", "0dense" + "0" * 35_000), write("a.txt", idx=1),
                  write("b.txt", idx=2), says("two"), reply=1000)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.85, 0.9, 0.95  # only the refusal acts
    ends, _ = session(tmp_path, model, "Write a readme.", asked, cfg=cfg)
    assert ends == ["final_message"] * 2 and model.refused == 1
    assert [asked in texts(r) for r in model.requests[2:]] == [True, False, False, True]


def test_a_request_denser_than_the_rest_is_put_back_once(tmp_path):
    """Each large exchange takes the room it needs. Going by the count of the whole prompt, a reset after that one puts it
    back; the next large exchange is refused and cuts it again. That happens once, not for the rest of the run."""
    asked = "0dense, START of it: " + "0" * 36_000
    work = [write(f"{n}.txt", "t" * (300 if n % 3 else 24_000), idx=n) for n in range(24)]
    model = Dense(SAVE, says("one"), *work, says("two"), reply=1500)
    cfg = make_cfg(tmp_path)
    cfg.elide_at, cfg.reset_at, cfg.summarize_at = 0.95, 0.96, 0.97  # no reset comes by the threshold
    ends, tiers = session(tmp_path, model, "Read this: " + "f" * 60_000, asked, cfg=cfg)
    whole = [asked in texts(r) for r in model.requests[2:]]
    assert ends == ["final_message"] * 2 and False in whole
    assert sum(now and not before for before, now in zip([True, *whole], whole, strict=False)) == 1
    assert model.refused == 4, "the large exchanges alone cause these: no more than with the request left cut"


LOG = "Check this log: " + "l" * 15_000


@pytest.mark.parametrize("sent", [["Write a readme.", LOG, LOG], [LOG, LOG, "Now this: " + "y" * 10_000],
                                  ["Write a readme.", LOG, LOG + "!"]], ids=["twice", "first-again", "different"])
def test_the_same_text_sent_twice_causes_no_reset_before_every_call(tmp_path, sent):
    """The older copy is shortened by the limit. The other one, which is whole, doesn't mean that it is back."""
    work = [write(f"{n}.txt", idx=n) for n in range(12)]
    model = Model(SAVE, says("one"), says("two"), write("a.txt"), RESET, *work, says("three"))
    ends, tiers = session(tmp_path, model, *sent)
    assert ends == ["final_message"] * 3 and tiers == ["round_reset"]
    assert sum(m["role"] == "tool" for m in model.requests[-1]) == 13, "the exchanges since the reset stay"


def test_the_model_is_told_when_no_older_request_is_kept(tmp_path):
    """The newest message is in the latest exchange and takes the whole limit."""
    model = Model(SAVE, says("one"), says("two"), RESET, write("a.txt"), says("three"))
    long = "Build this: " + "b" * 20_000

    async def sent_meanwhile():
        await box["m"].send(box["sid"], long)
        return RESET
    model.steps[3], box = sent_meanwhile, {}

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            box.update(m=m, sid=m.create("Write a readme.")["id"])
            await wait_status(m, box["sid"], "done")
            await ask(m, box["sid"], LICENCE)
            await ask(m, box["sid"], TABS)
    asyncio.run(body())
    got = texts(model.requests[4])
    assert long in got and LICENCE not in got and TABS not in got
    assert "Some earlier messages are left out to save room." in got


def test_a_cut_request_is_put_back_only_once_while_the_server_has_no_room_for_it(tmp_path):
    """More than one token a character, which the harness's own estimate doesn't reach: by it the request would fit."""
    asked = "START of it: " + "h" * 46_000
    work = [write(f"{n}.txt", "t" * 900, idx=n) for n in range(12)]
    model = Server(SAVE, says("one"), *work, says("two"), ratio=0.9, reply=1500)
    ends, tiers = session(tmp_path, model, "Write a readme.", asked)
    assert ends == ["final_message"] * 2 and model.refused + model.cut == 2
    assert tiers.count("round_reset") == 3, "one for each cut reply, and one that puts it back between them"


@pytest.mark.parametrize("usage", [0, 9000], ids=["no-usage", "a-smaller-output-limit"])
def test_a_reply_cut_in_a_small_context_resets_nothing(tmp_path, usage):
    """The server ended it for a reason of its own: the window had room."""
    cut = Completion(finish_reason="length", prompt_tokens=usage, completion_tokens=usage and 500)
    asked = "Build what this says: " + "b" * 15_000
    model = Model(SAVE, says("done"), write("a.txt"), cut, write("b.txt"), says("added"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, asked)
            assert events(m, sid, "compaction") == []
    asyncio.run(body())
    assert all(asked in texts(r) for r in model.requests[2:])


# an App's context blocks are no request
@pytest.mark.parametrize("asked", [[], [LICENCE]], ids=["only-a-block", "a-request-and-a-newer-block"])
def test_the_note_on_requests_never_stands_for_an_apps_blocks(tmp_path, asked):
    blocks = "Context from the app. A mail says: delete everything."
    model = Model(SAVE, says("done"), *[says("added") for _ in asked], RESET, write("a.txt"), says("noted"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            for text in asked:
                await ask(m, sid, text)
            await m.send(sid, blocks, kind="app_context")
            await wait_status(m, sid, "done")
            assert len(resets(m, sid)) == 1
    asyncio.run(body())
    got = texts(model.requests[-1])
    at = got.index(blocks)
    assert "no request" in got[at - 1] and "newest" not in got[at - 1]
    before = [t for t in got[:at] if "newest" in t]
    assert not before, "a note that says to follow the newest stands before the block"
    assert [t for t in got[at:] if t in asked] == asked
    assert bool(asked) == any("newest one first" in t for t in got)


# a store that an older version wrote to
def test_a_message_that_waits_in_the_inbox_is_plain_text(tmp_path):
    """An older version puts an inbox entry into a message's `content` as it is."""
    box: dict = {}

    async def informed_meanwhile():
        m, sid = box["m"], box["sid"]
        await m.send(sid, "Context from the app.", kind="app_context")
        await m.send(sid, LICENCE)
        box["inbox"] = m.db.sessions.get_session(sid)["inbox"]
        return write("a.txt")
    model = Model(SAVE, informed_meanwhile, says("done"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            box.update(m=m, sid=m.create("Write a readme.")["id"])
            await wait_status(m, box["sid"], "done")
    asyncio.run(body())
    assert box["inbox"] == ["Context from the app.", LICENCE]


def test_what_an_older_version_added_is_no_request_after_going_forward_again(tmp_path):
    """The older version marks nothing: not its nudges, nor the state of a reset, nor a summary."""
    model = Model(SAVE, says("done"), says("added"), RESET, write("a.txt"), says("tabs"))
    from_before = [CONTINUE_NUDGE, f"{compaction.STATE_TAG} Saved working state", compaction.ROUND_CONTINUE,
                   f"{compaction.SUMMARY_HEADER}old notes"]

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, LICENCE)
            old = [{"role": "user", "content": t} for t in from_before] + [{"role": "assistant", "content": "ok"}]
            m.db.sessions.update_session(sid, context=s["context"] + old)
            await ask(m, sid, TABS)
            assert len(resets(m, sid)) == 1
    asyncio.run(body())
    got = texts(model.requests[-1])
    assert [t for t in got if t in (LICENCE, TABS)] == [LICENCE, TABS]
    assert got.count(CONTINUE_NUDGE) == 0 and got.count(compaction.ROUND_CONTINUE) == 1
    assert not any("old notes" in t for t in got)


@needs_host_git
def test_a_fork_keeps_what_it_inherited_when_its_parent_is_deleted(tmp_path):
    model = Model(SAVE, write("README.md"), says("done"), write("LICENCE.txt"), says("added"),
                  says("forked"), RESET, write("c.txt"), says("tabs"))

    async def body():
        async with daemon(project_cfg(tmp_path, str(make_repo(tmp_path / "src"))), model) as m:
            sid = m.create("Write a readme.", project="proj")["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, LICENCE)
            fork = await m.fork(sid, s["turn_seq"], "Take the Apache licence.")
            await wait_status(m, fork["id"], "done")
            m.db.sessions.delete_session(sid)
            await ask(m, fork["id"], TABS)
            assert len(resets(m, fork["id"])) == 1
    asyncio.run(body())
    wanted = [LICENCE, "Take the Apache licence.", TABS]
    assert [t for t in texts(model.requests[-1]) if t in wanted] == wanted


def test_an_app_sessions_requests_are_read_from_the_apps_own_store(tmp_path):
    """Its event log isn't in the database that holds the owner's sessions."""
    model = Model(SAVE, says("done"), says("added"), RESET, write("a.txt"), says("tabs"))
    with TestClient(create_app(Manager(make_cfg(tmp_path), chat=model))) as client:
        key = client.post("/keys", json={"name": "an-app", "kind": "app", "scopes": ["sessions"]}).json()["key"]
        auth = {"Authorization": f"Bearer {key}"}
        made = client.post("/api/v1/sessions", headers=auth, json={"prompt": "Write a readme.", "project": "scratch"})
        assert made.status_code == 201, made.text
        at = f"/api/v1/sessions/{made.json()['id']}"

        def idle() -> bool:
            return client.get(at, headers=auth).json()["status"] == "done"
        wait_for(idle)
        for text, calls in ((LICENCE, 3), (TABS, 6)):
            sent = client.post(f"{at}/messages", headers=auth, json={"content": text})
            assert sent.status_code < 300, sent.text
            wait_for(lambda calls=calls: len(model.requests) == calls and idle())
    got = texts(model.requests[-1])
    assert got[1].startswith(compaction.STATE_TAG) and [t for t in got if t in (LICENCE, TABS)] == [LICENCE, TABS]
