"""Who wrote each user-role message, and which of them a round reset keeps (#1364, harness/authorship.py).

The calls after a reset are in test_request_survives_reset.py. Here: the limit, what counts as a request, old
conversations, summaries, rewinds, and how often a context full of requests is reset.
"""
from __future__ import annotations

import asyncio

import pytest

from harness import authorship, compaction, llm
from harness.config import ModelConfig
from harness.llm import LLMError
from harness.runner import CONTINUE_NUDGE
from host_git import needs_host_git
from test_checkpoints import make_repo, project_cfg
from test_daemon import events, make_cfg, wait_status
from test_request_survives_reset import LICENCE, RESET, SAVE, TABS, Model, ask, daemon, resets, says, texts, write

WINDOW = 65_536


def sent(*items: str | tuple[str, str]) -> list[dict]:
    """Marked messages: a plain text is a request, a pair is (text, origin)."""
    return [{"role": "user", "content": i if isinstance(i, str) else i[0],
             authorship.ORIGIN: authorship.REQUEST if isinstance(i, str) else i[1]} for i in items]


def contents(messages: list[dict]) -> list[str]:
    return [m["content"] for m in messages]


# the limit
def test_the_limit_is_a_tenth_of_the_window_at_three_characters_a_token():
    assert authorship.limit_chars(65_536) == 19_660
    assert authorship.limit_chars(32_768) == 9_830


def test_requests_within_the_limit_stay_whole_and_above_it_the_older_ones_go_first():
    older = sent("a" * 400, "b" * 400, "c" * 400)
    assert authorship.within(older, [], 1200) == older
    assert authorship.within(older, [], 1199) == older[1:]
    # what is in the latest exchange stays there, and uses up the limit too
    assert authorship.within(older, sent("d" * 400), 1200) == older[1:]


def test_the_newest_request_is_whole_however_long_it_is():
    older = sent("old", "n" * 5000)
    assert authorship.within(older, [], 1000) == older[1:]
    assert authorship.within(older, sent("newer still"), 1000)[0] == older[0], "then it is not the newest"


def test_a_request_too_long_for_the_room_left_is_shortened_and_stays_so():
    """A run's long request and a short message after it: the long one keeps its start and its end."""
    older = sent("old", "START" + "s" * 9000 + "END", "short")
    kept = authorship.within(older, [], 5000)
    assert contents(kept)[0] == "old" and contents(kept)[2] == "short"
    cut = contents(kept)[1]
    assert cut.startswith("START") and cut.endswith("END") and "left out to save room" in cut
    assert sum(len(t) for t in contents(kept)) <= 5000
    assert authorship.within(kept, [], 5000) == kept, "a second reset changes nothing"


def test_a_shortened_request_is_whole_again_when_there_is_room():
    older = sent("s" * 9000, "short")
    kept = authorship.within(older, [], 5000)
    assert len(kept[0]["content"]) < 5000
    back = authorship.within(kept, [], 20_000)
    assert back == [{**older[0], authorship.AGAIN: True}, older[1]]


def test_a_request_counts_as_put_back_once_and_not_for_another_copy_of_its_text():
    older = sent("s" * 9000, "s" * 9000)
    cut = authorship.within(older, [], 15_000)
    assert [authorship.WHOLE in m for m in cut] == [True, False]
    listed = {"role": "assistant", "content": [{"type": "text", "text": "a list"}]}
    assert not authorship.restored([*cut, listed], [*cut, listed]), "the other copy was whole before"
    back = authorship.within(cut, [], 20_000)
    assert authorship.restored(cut, back)
    again = authorship.within(back, [], 15_000)
    assert authorship.WHOLE in again[0] and not authorship.restored(again, authorship.within(again, [], 20_000))


def test_room_in_the_window_bounds_the_older_requests_too():
    older = sent("a" * 400, "b" * 400, "c" * 400)
    assert authorship.within(older, [], 5000, room=900) == older[1:]
    assert authorship.within(older, [], 5000, room=-50) == older[2:], "the newest stays whole"


def test_the_newest_request_is_shortened_only_once_the_server_had_no_room_for_it():
    older = sent("old", "START" + "n" * 5000 + "END")
    assert authorship.within(older, [], 9000, room=2000) == older[1:]
    cut = authorship.within(older, [], 9000, room=2500, squeeze=True)
    assert len(cut) == 1 and len(cut[0]["content"]) == 2500
    assert cut[0]["content"].startswith("START") and cut[0]["content"].endswith("END")
    assert authorship.within(cut, [], 9000, room=2500) == cut, "it stays so at the next reset"
    back = authorship.within(cut, [], 9000, room=6000)
    assert back == [{**older[1], authorship.AGAIN: True}], "and is whole again when there is room"
    least = authorship.within(older, [], 9000, room=-50, squeeze=True)
    assert len(least[0]["content"]) == authorship.NEWEST_MIN_CHARS
    assert authorship.within(least, [], 9000, room=-50, squeeze=True) == least
    ordinary = sent("o" * authorship.NEWEST_MIN_CHARS)
    assert authorship.within(ordinary, [], 9000, room=-50, squeeze=True) == ordinary, "never cut"
    bit_longer = sent("o" * (authorship.NEWEST_MIN_CHARS + 100))
    assert authorship.within(bit_longer, [], 9000, room=-50, squeeze=True) == bit_longer, "that would free next to nothing"


def test_what_is_left_out_can_be_a_limit_and_the_model_is_told_so():
    cut = authorship.within(sent("n" * 5000), [], 9000, room=2500, squeeze=True)[0]["content"]
    assert "It can hold a limit or a condition: ask or go carefully, don't guess." in cut


def test_information_stands_before_the_note_on_requests_under_a_note_of_its_own():
    kept = sent("one", ("block", authorship.INFORMATION), "two")
    assert contents(authorship.standing(kept)) == [
        authorship.INFORMATION_NOTE.format(count=1), "block", authorship.REQUESTS_NOTE.format(count=2), "one", "two"]
    assert authorship.standing([]) == []


def test_information_from_an_app_never_takes_the_room_of_a_request():
    older = sent("old request", "the request", ("i" * 6000, authorship.INFORMATION))
    assert authorship.within(older, [], 6000) == older[:2]
    assert authorship.within(older, [], 7000) == older


def test_information_in_the_latest_exchange_takes_no_room_of_a_request_either():
    older = sent("a" * 500, ("j" * 300, authorship.INFORMATION), "b" * 300)
    blocks = sent(("i" * 6000, authorship.INFORMATION))
    assert authorship.within(older, blocks, 1000) == [older[0], older[2]]
    assert authorship.within(older, sent("c" * 300), 1000) == older[1:], "a request there does"


def test_what_is_left_out_stays_so_through_a_second_reset():
    context = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
    for n in range(3):
        context += [*sent(f"{n}" * 600), {"role": "assistant", "content": "ok"}]
    once = compaction.apply_round_reset(context, {}, 1000)
    assert texts(once)[3:] == [authorship.REQUESTS_NOTE.format(count=1), "2" * 600]
    twice = compaction.apply_round_reset([*once, {"role": "assistant", "content": "ok"}], {}, 1000)
    assert texts(twice) == texts(once)


def test_a_request_to_the_model_server_has_no_private_keys():
    fake = ModelConfig(name="fake", base_url="http://unused", context_tokens=1000)
    context = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"},
               authorship.harness_message("note", carried=sent("x"))]
    assert llm._payload(fake, context, None, None, None, None)["messages"] == [
        {"role": "system", "content": "s"}, {"role": "user", "content": "t"}, {"role": "user", "content": "note"}]
    assert context[2][authorship.CARRIED] == sent("x"), "the stored messages keep them"


# what is a request, and what isn't
def test_what_the_harness_adds_is_no_request_but_the_same_words_from_the_user_are(tmp_path):
    """Told apart by what is stored: the user types a nudge and a saved state's heading word for word."""
    typed = [CONTINUE_NUDGE, f"{compaction.STATE_TAG} is a heading I saw. What is it?"]
    model = Model(SAVE, says("done"), says("0"), says(""), RESET, write("a.txt"), RESET, write("b.txt"), says("1"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            for text in typed:
                await ask(m, sid, text)
            assert len(resets(m, sid)) == 2
    asyncio.run(body())
    assert texts(model.requests[4]).count(CONTINUE_NUDGE) == 2, "the user's own, and the one after the empty reply"
    for request in (model.requests[5], *model.requests[7:]):
        got = texts(request)
        assert got[1].startswith(compaction.STATE_TAG)
        assert got[2:] == [compaction.ROUND_CONTINUE, authorship.REQUESTS_NOTE.format(count=2), *typed]


@pytest.mark.parametrize("while_running", [False, True])
def test_an_apps_context_blocks_do_not_push_the_request_out(tmp_path, while_running):
    blocks = "Context from the app. " + "i" * 30_000
    box: dict = {}

    async def informed_meanwhile():
        await box["m"].send(box["sid"], blocks, kind="app_context")
        return write("a.txt")

    model = Model(SAVE, says("done"), informed_meanwhile if while_running else says("noted"), RESET, write("b.txt"),
                  says("added"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            box.update(m=m, sid=sid)
            await wait_status(m, sid, "done")
            await ask(m, sid, LICENCE)
            if not while_running:
                await m.send(sid, blocks, kind="app_context")
                await wait_status(m, sid, "done")
            assert len(resets(m, sid)) == 1
    asyncio.run(body())
    assert blocks in texts(model.requests[3])
    for request in model.requests[4:]:
        got = texts(request)
        assert LICENCE in got and blocks not in got
        assert got[3] == "1 information message(s) from an app are left out here to save room."
        assert "can be missing to save room" in got[4]


def test_blocks_that_fill_the_context_cost_no_request_in_the_reset_they_cause(tmp_path):
    first = "Request A: " + "a" * 5000
    blocks = "Context from the app. " + "i" * 30_000
    model = Model(SAVE, says("done"), write("big.txt", "x" * 85_000), says("A done"), says("B done"), says("noted"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, first)
            await ask(m, sid, LICENCE)
            assert not resets(m, sid)
            await m.send(sid, blocks, kind="app_context")
            await wait_status(m, sid, "done")
            assert len(resets(m, sid)) == 1
    asyncio.run(body())
    assert texts(model.requests[-1])[-3:] == [first, LICENCE, blocks]


@needs_host_git
def test_a_fork_of_a_conversation_from_before_the_marks_goes_by_its_parents_log_too(tmp_path):
    model = Model(SAVE, write("README.md"), says(""), says("done"), write("LICENCE.txt"), says("added"),
                  RESET, write("c.txt"), says("forked"))

    async def body():
        async with daemon(project_cfg(tmp_path, str(make_repo(tmp_path / "src"))), model) as m:
            sid = m.create("Write a readme.", project="proj")["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, LICENCE)
            store = m.runner.checkpointer.store(s)
            context, run = store.load_turn(s["turn_seq"])
            store.save_context(s["turn_seq"], authorship.for_model(context), run)
            fork = await m.fork(sid, s["turn_seq"], TABS)
            await wait_status(m, fork["id"], "done")
            assert len(resets(m, fork["id"])) == 1
    asyncio.run(body())
    assert CONTINUE_NUDGE in texts(model.requests[6])
    for request in model.requests[7:]:
        assert texts(request)[2:] == [compaction.ROUND_CONTINUE, authorship.REQUESTS_NOTE.format(count=2), LICENCE, TABS]


def test_a_conversation_from_before_the_marks_goes_by_its_event_log(tmp_path):
    """Nothing in its context says who wrote what: a message that the log holds as sent stays, the rest goes."""
    model = Model(SAVE, says("done"), says(""), says("0"), RESET, write("a.txt"), RESET, write("b.txt"), says("1"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, LICENCE)
            old = authorship.for_model(s["context"])
            assert old != s["context"]
            m.db.sessions.update_session(sid, context=old)
            await ask(m, sid, TABS)
            assert len(resets(m, sid)) == 2
    asyncio.run(body())
    assert CONTINUE_NUDGE in texts(model.requests[4])
    for request in (model.requests[5], *model.requests[7:]):
        assert texts(request)[2:] == [compaction.ROUND_CONTINUE, authorship.REQUESTS_NOTE.format(count=2), LICENCE, TABS]


# summaries, rewinds and the size of the context
def test_a_refused_prompt_is_reset_and_keeps_the_request(tmp_path):
    """The server calls the prompt too long although the estimate is small. A saved state makes a summary needless."""
    async def too_long():
        raise LLMError(f"HTTP 400: the request {llm.CONTEXT_OVERFLOW}")
    model = Model(SAVE, says("done"), RESET, write("a.txt", "a" * 70_000), write("b.txt"), too_long, write("c.txt"),
                  says("added"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, LICENCE)
            done = events(m, sid, "compaction")
            assert [(e["tier"], e.get("reason")) for e in done] == [("round_reset", None), ("round_reset", "overflow")]
    asyncio.run(body())
    assert [texts(r).count(LICENCE) for r in model.requests[2:]] == [1] * 6


@pytest.mark.parametrize("request_text,refused,tiers", [
    (LICENCE, "(900000 tokens)", ["round_reset", "round_reset", "summary"]),
    ("Build what this says: " + "b" * 25_000, "", ["round_reset", "round_reset"]),
], ids=["short", "over-the-limit"])
def test_after_a_reset_a_summary_leaves_the_requests_standing(tmp_path, request_text, refused, tiers):
    """The server calls the prompt too long although the estimate is small. With a saved state that resets at any size,
    and where a reset isn't enough by the server's count, summarizes too."""
    async def too_long():
        raise LLMError(f"HTTP 400: the request {refused} {llm.CONTEXT_OVERFLOW}")
    model = Model(SAVE, says("done"), RESET, write("a.txt", "a" * 20_000), write("b.txt", "b" * 45_000), too_long,
                  write("c.txt"), says("added"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, request_text)
            assert [e["tier"] for e in events(m, sid, "compaction") if e["tier"] != "elide"] == tiers
    asyncio.run(body())
    assert [texts(r).count(request_text) for r in model.requests[2:]] == [1] * 6
    assert any(t.startswith(compaction.SUMMARY_TAG) for t in texts(model.requests[-1])) == ("summary" in tiers)


def test_a_request_too_large_to_stand_beside_a_summary_is_back_after_the_next_reset(tmp_path):
    """It is most of the context that the server refused: with it whole, the one retry would fail as well."""
    huge = "Do all of this: " + "h" * 100_000

    async def too_long():
        raise LLMError(f"HTTP 400: the request {llm.CONTEXT_OVERFLOW}")
    model = Model(SAVE, says("done"), RESET, write("a.txt", "a" * 50_000), too_long, write("b.txt"), RESET,
                  write("c.txt"), says("ok"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, huge)
            tiers = [e["tier"] for e in events(m, sid, "compaction")]
            assert [t for t in tiers if t != "elide"] == ["round_reset"] * 4
    asyncio.run(body())
    assert [texts(r).count(huge) for r in model.requests[2:]] == [1, 1, 1, 0, 1, 1, 1]


@needs_host_git
def test_a_rewind_to_after_a_reset_keeps_what_the_reset_kept(tmp_path):
    model = Model(SAVE, says("done"), RESET, write("a.txt"), write("b.txt"), says("added"),
                  RESET, write("c.txt"), says("tabs"))

    async def body():
        async with daemon(project_cfg(tmp_path, str(make_repo(tmp_path / "src"))), model) as m:
            sid = m.create("Write a readme.", project="proj")["id"]
            await wait_status(m, sid, "done")
            s = await ask(m, sid, LICENCE)
            await m.rewind(sid, s["turn_seq"] - 1)
            await ask(m, sid, TABS)
    asyncio.run(body())
    for request in model.requests[-2:]:
        assert [t for t in texts(request) if t in (LICENCE, TABS)] == [LICENCE, TABS]


def test_many_long_requests_do_not_reset_the_context_on_every_call(tmp_path):
    """Thirty requests of 9,000 characters are more than the window holds."""
    asked = [f"Request {n}: " + "w" * 9000 for n in range(30)]
    model = Model(SAVE, says("done"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            for text in asked:
                await ask(m, sid, text)
            return resets(m, sid)
    done = asyncio.run(body())
    assert len(model.requests) == 32
    assert 1 <= len(done) <= 3
    assert all(r["tokens_before"] >= 0.60 * WINDOW and r["tokens_after"] < 0.33 * WINDOW for r in done)
    last = [t for t in texts(model.requests[-1]) if t in asked]
    assert len(last) >= 2 and last == asked[-len(last):]


def test_one_request_that_fills_the_context_does_not_reset_it_on_every_call(tmp_path):
    """It alone is over `reset_at`, and it is never cut. A reset that would free too little waits for the next tenth of
    the window, and no summary takes the request's place meanwhile."""
    huge = "Do all of this: " + "h" * 130_000
    small = [write(f"{n}.txt", "t" * 2000, idx=n) for n in range(10)]
    model = Model(SAVE, says("done"), *small, says("all done"))

    async def body():
        async with daemon(make_cfg(tmp_path), model) as m:
            sid = m.create("Write a readme.")["id"]
            await wait_status(m, sid, "done")
            await ask(m, sid, huge)
            return [e["tier"] for e in events(m, sid, "compaction")]
    tiers = asyncio.run(body())
    assert [texts(r).count(huge) for r in model.requests[2:]] == [1] * 11
    assert set(tiers) == {"round_reset"} and len(tiers) <= 2
