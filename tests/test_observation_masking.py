import hashlib
import random

import pytest

from harness import compaction
from harness.config import _mask_min_chars
from harness.db import Database


def _turn(tool_id="c1", name="read_file", content="x" * 2000):
    return [
        {"role": "assistant", "content": None, "tool_calls": [{"id": tool_id, "function": {
            "name": name, "arguments": '{"path":"a.txt"}'}}]},
        {"role": "tool", "tool_call_id": tool_id, "content": content},
        {"role": "assistant", "content": "I used the result."},
    ]


def test_mask_threshold_boundary_and_receipt_artifact():
    content = "x" * 2000
    masked, artifacts, saved = compaction.mask_used_results(
        _turn(content=content), {"c1": {"ok": True, "name": "read_file"}}, 2000)
    assert masked[1]["content"].startswith("[Observation receipt]")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert digest in masked[1]["content"]
    assert artifacts == {digest: content}
    assert saved > 0

    unchanged, artifacts, saved = compaction.mask_used_results(
        _turn(content=content[:-1]), {"c1": {"ok": True}}, 2000)
    assert unchanged[1]["content"] == content[:-1]
    assert not artifacts and saved == 0


def test_only_older_successful_results_are_masked_and_read_results_are_exempt():
    messages = _turn()
    messages.extend([
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "function": {
            "name": "run_shell", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "y" * 2000},
    ])
    masked, artifacts, _ = compaction.mask_used_results(
        messages, {"c1": {"ok": True}, "c2": {"ok": True}}, 2000)
    assert masked[1]["content"].startswith("[Observation receipt]")
    assert masked[-1]["content"] == "y" * 2000
    assert len(artifacts) == 1

    recovered, artifacts, _ = compaction.mask_used_results(
        _turn(name="read_artifact"), {"c1": {"ok": True}}, 2000)
    assert recovered[1]["content"] == "x" * 2000
    assert not artifacts


def test_failures_and_unknown_legacy_outcomes_stay_verbatim():
    messages = _turn()
    for outcomes in ({"c1": {"ok": False}}, {}):
        unchanged, artifacts, _ = compaction.mask_used_results(messages, outcomes, 2000)
        assert unchanged[1]["content"] == "x" * 2000
        assert not artifacts
    diagnostic = _turn(content="Error: successful diagnostic output" + "x" * 2000)
    masked, artifacts, _ = compaction.mask_used_results(diagnostic, {"c1": {"ok": True}}, 2000)
    assert masked[1]["content"].startswith("[Observation receipt]")
    assert artifacts


@pytest.mark.parametrize("value, expected", [
    (None, 2000), ("invalid", 2000), (0, 2000), (3500, 3500),
    (1, 1), (10_000_000, 10_000_000), (10_000_001, 2000), (-5, 2000), (True, 2000), (float("inf"), 2000),
    ("4096", 4096),
])
def test_mask_threshold_from_config_values(value, expected):
    assert _mask_min_chars(value) == expected


def test_mask_receipt_uses_full_output_when_context_result_was_capped():
    full = "z" * 25000
    messages = _turn(content=full[:2000])
    masked, artifacts, _ = compaction.mask_used_results(
        messages, {"c1": {"ok": True}}, 2000, {"c1": full})
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    assert f"characters={len(full)}" in masked[1]["content"]
    assert digest in artifacts and artifacts[digest] == full


def test_receipts_are_not_masked_again():
    once, artifacts, saved = compaction.mask_used_results(_turn(), {"c1": {"ok": True}}, 2000)
    assert artifacts and saved > 0
    twice, artifacts, saved = compaction.mask_used_results(once, {"c1": {"ok": True}}, 2000)
    assert twice == once
    assert not artifacts and saved == 0
    # Even with a tiny threshold a receipt is never wrapped in a second receipt.
    again, artifacts, _ = compaction.mask_used_results(once, {"c1": {"ok": True}}, 1)
    assert again == once and not artifacts


def _call(tool_id, path):
    return {"id": tool_id, "function": {"name": "read_file", "arguments": f'{{"path":"{path}"}}'}}


@pytest.mark.parametrize("one_reply", [True, False], ids=["one reply", "two replies"])
def test_each_note_names_its_own_call_when_an_id_repeats(one_reply):
    """The model writes the ids and can repeat one, also within a reply: a result answers one call."""
    first, second = {"role": "tool", "tool_call_id": "c1", "content": "a" * 2000}, {
        "role": "tool", "tool_call_id": "c1", "content": "b" * 2000}
    calls = [_call("c1", "a.txt"), _call("c1", "b.txt")]
    reply = {"role": "assistant", "content": None}
    messages = ([{**reply, "tool_calls": calls}, first, second] if one_reply else
                [{**reply, "tool_calls": calls[:1]}, first, {**reply, "tool_calls": calls[1:]}, second])
    masked, artifacts, _ = compaction.mask_used_results(
        [*messages, {"role": "assistant", "content": "done"}], {"c1": {"ok": True}}, 2000)
    notes = [m["content"] for m in masked if m["role"] == "tool"]
    for note, path, content in zip(notes, ("a.txt", "b.txt"), ("a" * 2000, "b" * 2000), strict=True):
        assert path in note and hashlib.sha256(content.encode()).hexdigest() in note
    assert len(artifacts) == 2


def _history(rng: random.Random, fork: bool, prune: bool) -> tuple[list[dict], list[dict], dict[int, int]]:
    """A session's context, log and checkpoints after random steps, as the runner and the checkpointer change them. Each
    result's content is its own number, which its event names too; one inherited by a fork has no event."""
    context, events, seqs, saved, turn, number = [], [], {}, {}, 0, 0

    def log(kind, **data):
        events.append({"seq": len(events) + 1, "type": kind, "data": data})
    for _ in range(3 if fork else 0):
        number += 1
        context = [*context, {"role": "tool", "tool_call_id": rng.choice("xyz"), "content": str(number)}]
    if fork:
        seqs[1], saved[1], turn = 0, context, 1
        log("forked", parent="p", turn=1)
    for _ in range(rng.randrange(2, 16)):
        step = rng.choice(["result", "result", "checkpoint", "checkpoint", "rewind", "rewind", "summary", "prune"])
        if step == "result":
            number += 1
            call_id = rng.choice("xyz")
            context = [*context, {"role": "tool", "tool_call_id": call_id, "content": str(number)}]
            log("tool_result", id=call_id, number=str(number))
        elif step == "checkpoint":
            seqs = {t: seq for t, seq in seqs.items() if t <= turn}  # a new turn replaces the ones rewound past
            turn += 1
            seqs[turn], saved[turn] = len(events), context
        elif step == "rewind" and seqs:
            turn = rng.choice(sorted(seqs))
            context = saved[turn]
            log("rewound", turn=turn)
        elif step == "summary":
            context = context[rng.randrange(2):]
        elif step == "prune" and prune and seqs:
            del seqs[rng.choice(sorted(seqs))]
    return context, events, seqs


@pytest.mark.parametrize("prune", [False, True], ids=["all checkpoints", "checkpoints pruned"])
@pytest.mark.parametrize("fork", [False, True], ids=["own", "fork"])
def test_a_result_gets_its_own_outcome_or_none_through_any_history(fork, prune):
    rng = random.Random(1)
    for _ in range(4000):
        context, events, seqs = _history(rng, fork, prune)
        outcomes = compaction.own_outcomes(context, events, seqs)
        found = {i: outcomes[i]["number"] for i in outcomes}
        logged = {e["data"].get("number") for e in events}
        own = {i: m["content"] for i, m in enumerate(context) if m["content"] in logged}
        assert found.items() <= own.items(), (context, events, seqs)
        assert prune or found == own, (context, events, seqs)  # with every checkpoint there, each one is found


def test_artifact_cap_scoping_and_ranges(tmp_path):
    path = tmp_path / "harness.sqlite3"
    db = Database(path)
    text = "abcdefghij" * 3000
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    db.sessions.put_artifact("s1", digest, text)
    db.sessions.put_artifact("s1", digest, "ignored duplicate")
    db.sessions.put_artifact("s2", digest, "other session")

    assert db.sessions.full_artifact("s1", digest) == text  # the daemon-side read is not capped
    assert db.sessions.full_artifact("missing", digest) is None
    head, truncated = db.sessions.read_artifact("s1", digest)
    assert head == text[:20000] and truncated
    assert db.sessions.read_artifact("s1", digest, 5, 15) == (text[5:15], False)
    capped, truncated = db.sessions.read_artifact("s1", digest, 0, 29999)
    assert len(capped) == 20000 and truncated
    assert db.sessions.read_artifact("s1", digest, 29990, 40000) == (text[29990:], False)
    assert db.sessions.read_artifact("s2", digest) == ("other session", False)
    assert db.sessions.read_artifact("s3", digest) is None
    db.sessions.delete_session("s1")
    assert db.sessions.read_artifact("s1", digest) is None
    assert db.sessions.read_artifact("s2", digest) is not None

    emoji = "😀" * 22001                              # multi-byte: ranges count characters, not bytes
    emoji_digest = hashlib.sha256(emoji.encode("utf-8")).hexdigest()
    db.sessions.put_artifact("s4", emoji_digest, emoji)
    db.close()

    db = Database(path)                                # a reopened database resumes where the first left off
    first, truncated = db.sessions.read_artifact("s4", emoji_digest)
    assert first == emoji[:20000] and truncated
    rest, truncated = db.sessions.read_artifact("s4", emoji_digest, 20000, len(emoji))
    assert rest == emoji[20000:] and not truncated
    assert hashlib.sha256((first + rest).encode("utf-8")).hexdigest() == emoji_digest
    assert db.sessions.read_artifact("other-session", emoji_digest) is None
    db.close()


def test_artifact_with_embedded_nuls_round_trips(tmp_path):
    db = Database(tmp_path / "nul.db")
    text = "\0start" + "a" * 100 + "\0mid" + "b" * 30000 + "end\0"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    db.sessions.put_artifact("s1", digest, text)
    assert db.sessions.full_artifact("s1", digest) == text
    got, truncated = db.sessions.read_artifact("s1", digest, 0, 50)
    assert (got, truncated) == (text[:50], False)
    assert db.sessions.read_artifact("s1", digest, 103, 110) == (text[103:110], False)  # spans the middle NUL
    assert db.sessions.read_artifact("s1", digest, len(text) - 6) == (text[-6:], False)  # ends in NUL
    chunks, pos = [], 0
    while True:
        chunk, more = db.sessions.read_artifact("s1", digest, pos)
        chunks.append(chunk)
        pos += len(chunk)
        if not more:
            break
    assert len(chunks[0]) == 20000 and len(chunks) == 2
    recovered = "".join(chunks)
    assert recovered == text
    assert hashlib.sha256(recovered.encode("utf-8")).hexdigest() == digest
    db.sessions.delete_session("s1")
    assert db.sessions.read_artifact("s1", digest) is None
