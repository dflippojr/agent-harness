"""`/metrics` event totals (#1176): a scrape adds only the events since the last one, and the output still equals a
recompute from the whole table."""

import json
import random
import threading
import time

import pytest

from harness import metrics
from harness.db import Database
from harness.llm import Completion
from harness.manager import Manager
from test_daemon import Script, make_cfg


def _session(sid: str, **over) -> dict:
    now = time.time()
    return {"id": sid, "project": "scratch", "target": "local", "model": "fake", "title": sid, "status": "running",
            "workspace": "/w", "created_at": now, "updated_at": now, "context": "[]", **over}


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    d.sessions.insert_session(_session("s1"))
    yield d
    d.close()


def _rows(db) -> dict:
    with db.reading():
        return metrics._cached_core_rows(db)


def _from_scratch(db) -> dict:
    """The event totals by the whole-table queries that `/metrics` ran before #1176, as an independent reference."""
    def total(expr: str, given: str) -> float:
        return db.conn.execute(
            f"SELECT COALESCE(SUM(json_extract(data, '$.{expr}')), 0) FROM events WHERE type = 'turn_metrics' "
            f"AND json_extract(data, '$.{given}') IS NOT NULL").fetchone()[0]

    def read() -> dict:
        retries = "compaction_correlated_retries"
        return {
            "tools": [tuple(r) for r in db.conn.execute(
                "SELECT json_extract(data, '$.name'), json_extract(data, '$.ok'), COUNT(*) FROM events "
                "WHERE type = 'tool_result' GROUP BY 1, 2")],
            "kinds": {r[0]: r[1] for r in db.conn.execute(
                "SELECT type, COUNT(*) FROM events WHERE type IN ('error', 'llm_retry', 'compaction', 'gpu_paused', "
                "'model_waking') GROUP BY type")},
            "round_resets": db.conn.execute(
                "SELECT COUNT(*) FROM events WHERE type = 'compaction' "
                "AND json_extract(data, '$.tier') = 'round_reset'").fetchone()[0],
            "dead_end": total("dead_end_retries", "dead_end_retries"),
            "correlated": {tier: total(f"{retries}.{tier}", retries) for tier in ("elide", "summary", "round_reset")},
            "cache_row": (total("cache_tokens", "cache_tokens"), total("recomputed_tokens", "cache_tokens")),
            "activity": (total("edit_mismatches", "edit_mismatches"),
                         total("elide_only_compactions", "edit_mismatches")),
        }
    return db.read(read)


def _assert_matches_from_scratch(db) -> dict:
    expected = _from_scratch(db)
    rows = _rows(db)
    seen = {key: rows[key] for key in expected}
    seen.update(tools=[tuple(r) for r in seen["tools"]], cache_row=tuple(seen["cache_row"]),
                activity=tuple(seen["activity"]))
    assert seen == expected
    return expected


def _random_event(rng: random.Random) -> tuple[str, dict]:
    kind = rng.choice(["tool_result", "turn_metrics", "turn_metrics", "compaction", "error", "llm_retry",
                       "gpu_paused", "model_waking", "status"])
    if kind == "tool_result":
        # a missing name or outcome is a group of its own, sorted first
        fields = {"name": rng.choice(["read_file", "Bash", "\u00e9dit"]), "ok": rng.choice([True, False])}
        return kind, {k: v for k, v in fields.items() if rng.random() > 0.15}
    if kind == "turn_metrics":
        fields = {"dead_end_retries": rng.randrange(4), "cache_tokens": rng.randrange(900),
                  "recomputed_tokens": rng.randrange(900), "edit_mismatches": rng.randrange(3),
                  "elide_only_compactions": rng.randrange(3),
                  "compaction_correlated_retries": {"elide": rng.randrange(3), "summary": rng.randrange(3),
                                                    "round_reset": rng.randrange(3)}}
        return kind, {k: v for k, v in fields.items() if rng.random() > 0.3}
    if kind == "compaction":
        return kind, {"tier": rng.choice(["elide", "summary", "round_reset"])}
    return kind, {"message": "x"}


def _add_events(db, rng: random.Random, sids: list[str], count: int) -> None:
    for _ in range(count):
        db.sessions.insert_event(rng.choice(sids), *_random_event(rng))


def test_a_second_scrape_reads_none_of_the_events_already_counted(db):
    db.sessions.insert_event("s1", "tool_result", {"name": "Bash", "ok": True})
    db.sessions.insert_event("s1", "compaction", {"tier": "round_reset"})
    db.sessions.insert_event("s1", "turn_metrics", {"dead_end_retries": 2, "cache_tokens": 5, "recomputed_tokens": 7})
    first = _rows(db)
    assert first["kinds"] == {"compaction": 1} and first["dead_end"] == 2
    # Nothing rewrites an event. Here it marks the counted ones: a scrape that read one again would count an error or
    # fail on the text that is not JSON.
    db.write(lambda: db.conn.execute(
        "UPDATE events SET data = 'not json', type = CASE type WHEN 'compaction' THEN 'error' ELSE type END"))
    db.sessions.insert_event("s1", "tool_result", {"name": "Bash", "ok": True})
    db.sessions.insert_event("s1", "turn_metrics", {"dead_end_retries": 1, "cache_tokens": 10, "recomputed_tokens": 1})

    statements: list[str] = []
    with db.reading() as conn:
        conn.set_trace_callback(statements.append)
        try:
            second = metrics._cached_core_rows(db)
        finally:
            conn.set_trace_callback(None)
        scans = [s for s in statements if "FROM events" in s and "MAX(seq)" not in s]
        plans = [[r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + s)] for s in scans]
    assert [tuple(r) for r in second["tools"]] == [("Bash", 1, 2)]
    assert second["kinds"] == {"compaction": 1} and second["round_resets"] == 1
    assert second["dead_end"] == 3 and tuple(second["cache_row"]) == (15, 8)
    # and it goes straight to the new rows, rather than walking the old ones to skip them
    assert plans and all("SEARCH events USING INTEGER PRIMARY KEY (rowid>?)" in p for p in plans), plans


@pytest.mark.parametrize("seed", range(4))
def test_scrapes_between_events_deletes_and_a_restart_equal_a_recompute(tmp_path, seed):
    rng = random.Random(seed)
    path = tmp_path / "t.db"
    db = Database(path)
    sids = [f"s{i}" for i in range(6)]
    for sid in sids:
        db.sessions.insert_session(_session(sid))
    _assert_matches_from_scratch(db)  # nothing yet
    for step in range(12):
        _add_events(db, rng, sids, rng.randrange(25))
        if step % 4 == 1:
            db.sessions.delete_session(sids.pop(rng.randrange(len(sids))))
        if step == 6:
            db.close()
            db = Database(path)
        _assert_matches_from_scratch(db)
        _assert_matches_from_scratch(db)  # nothing new
    db.close()


def test_a_deleted_sessions_events_leave_the_totals(db):
    db.sessions.insert_session(_session("s2"))
    db.sessions.insert_event("s1", "error", {"message": "x"})
    db.sessions.insert_event("s2", "error", {"message": "x"})
    assert _rows(db)["kinds"] == {"error": 2}
    db.sessions.delete_session("s2")  # the newest event goes with it
    assert _rows(db)["kinds"] == {"error": 1}
    db.sessions.insert_event("s1", "error", {"message": "x"})
    assert _assert_matches_from_scratch(db)["kinds"] == {"error": 2}


def test_an_event_that_lands_after_its_session_was_deleted_counts_alone(db):
    db.sessions.insert_event("s1", "error", {"message": "x"})
    db.sessions.insert_event("s1", "tool_result", {"name": "Bash", "ok": True})
    _assert_matches_from_scratch(db)
    db.sessions.delete_session("s1")
    db.sessions.insert_event("s1", "error", {"message": "late"})
    for _ in range(2):
        expected = _assert_matches_from_scratch(db)
        assert expected["kinds"] == {"error": 1} and expected["tools"] == []


def test_a_scrape_that_fails_counts_nothing_twice(db):
    db.sessions.insert_event("s1", "error", {"message": "x"})
    _rows(db)
    db.sessions.insert_event("s1", "error", {"message": "x"})
    bad = db.sessions.insert_event("s1", "tool_result", {"name": "Bash", "ok": True})["seq"]
    db.write(lambda: db.conn.execute("UPDATE events SET data = 'not json' WHERE seq = ?", (bad,)))
    with pytest.raises(Exception, match="malformed JSON"):
        _rows(db)
    db.write(lambda: db.conn.execute("UPDATE events SET data = ? WHERE seq = ?",
                                     (json.dumps({"name": "Bash", "ok": True}), bad)))
    assert _assert_matches_from_scratch(db)["kinds"] == {"error": 2}


def test_scrapes_at_the_same_time_count_each_event_once(db):
    rng = random.Random(7)
    failures: list[BaseException] = []
    for _ in range(5):
        _add_events(db, rng, ["s1"], 20)
        gate = threading.Barrier(4)

        def scrape(gate=gate) -> None:
            try:
                gate.wait(timeout=30)
                with db.reading():
                    metrics._core_rows(db)
            except BaseException as e:  # reported by the test's thread
                failures.append(e)
        threads = [threading.Thread(target=scrape) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not failures and not any(t.is_alive() for t in threads)
        _assert_matches_from_scratch(db)


def test_the_rendered_page_equals_one_from_a_new_tally(tmp_path):
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    web, rng = m.db.for_app(""), random.Random(3)

    def core() -> list[str]:
        out = metrics._Out()
        with web.reading():
            metrics._core_metrics(m, out, web)
        return out.lines
    try:
        for sid in ("s1", "s2", "s3"):
            m.db.sessions.insert_session(_session(sid))
        for _ in range(4):
            _add_events(web, rng, ["s1", "s2", "s3"], 30)
            counted = core()
            metrics._event_tallies.pop(web)
            assert counted == core()
        assert any(line.startswith('harness_tool_calls_total{tool="Bash"') for line in counted)
    finally:
        m.db.close()


def test_a_page_never_has_two_samples_with_the_same_labels(tmp_path):
    """Prometheus keeps one sample per label set in a scrape and drops the others, so a repeated one is lost counts."""
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    try:
        # rows that SQL groups apart and the labels do not: the text after a stop reason's colon, and a missing outcome
        for i, reason in enumerate(("internal_error: KeyError", "internal_error: OSError", "internal_error", "")):
            m.db.sessions.insert_session(_session(f"f{i}", status="failed", stop_reason=reason))
        for data in ({"name": "Bash"}, {"name": "Bash", "ok": False}, {"name": "Bash", "ok": True},
                     {"ok": True}, {"name": "", "ok": True}, {"name": "?", "ok": True}):
            m.db.sessions.insert_event("f0", "tool_result", data)
        samples = [line.rpartition(" ") for line in metrics.render(m).splitlines() if not line.startswith("#")]
        names = [name for name, _, _ in samples]
        assert sorted(n for n in set(names) if names.count(n) > 1) == []
        values = {name: float(value) for name, _, value in samples}
        assert values['harness_sessions_finished_total{status="failed",reason="internal_error"}'] == 3
        assert values['harness_sessions_finished_total{status="failed",reason=""}'] == 1
        assert values['harness_tool_calls_total{tool="Bash",ok="false"}'] == 2
        assert values['harness_tool_calls_total{tool="?",ok="true"}'] == 3
    finally:
        m.db.close()
