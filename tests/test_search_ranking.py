"""Term coverage must use whole FTS terms, including quoted operator text (#1106)."""

from types import SimpleNamespace

import pytest

from harness.db import Database
from harness_modules.search import service as search


def test_term_coverage_counts_a_phrase_containing_or():
    terms = search._fts_terms('"fish OR chips" vinegar', any_term=True)
    asked = []

    class Sessions:
        def search_events(self, term, **kwargs):
            asked.append((term, kwargs))
            # Several matching events in one session still count the term only once.
            return [{"session_id": "s1"}, {"session_id": "s1"}]

    coverage = search._term_coverage(SimpleNamespace(sessions=Sessions()), terms, "self", "owner", "app", "chat")
    assert [term for term, _ in asked] == ['"fish OR chips"', '"vinegar"']
    assert coverage == {"s1": 2}
    assert all(kwargs == {"exclude": "self", "max_rows": 2000, "user_id": "owner", "app_id": "app",
                          "session_kind": "chat"} for _, kwargs in asked)


def test_end_to_end_coverage(tmp_path):
    db = Database(tmp_path / "h.sqlite3")
    try:
        for sid, text in (("both", "we ate fish OR chips with vinegar"), ("one", "vinegar only here " * 3)):
            db.conn.execute("INSERT INTO search_index (text, session_id, seq, kind, ts, user_id) VALUES (?,?,?,?,?,?)",
                            (text, sid, 1, "user", 1.0, "owner"))
        terms = search._fts_terms('"fish OR chips" vinegar', any_term=True)
        coverage = search._term_coverage(db, terms, "", None, None, session_kind=None)
    finally:
        db.close()
    assert coverage == {"both": 2, "one": 1}


@pytest.mark.parametrize("phrase", [
    "fish OR chips", "fish OR chips OR peas", "salt AND pepper", "tea NOT coffee", "near NEAR far", "pâté OR 薯条",
])
def test_any_term_ranking_preserves_quoted_operator_text(tmp_path, phrase):
    """Real FTS5 invariant: a phrase and a prefix outrank just the prefix across events."""
    db = Database(tmp_path / "h.sqlite3")
    try:
        # A literal OR without the phrase must not earn spurious phrase coverage either.
        for sid, texts in (("both", [phrase, "vinegar", "vinegar again"]), ("one", ["OR vinegar only here " * 3])):
            db.sessions.insert_session({"id": sid, "project": "", "target": "tower", "model": "fake", "title": sid,
                                        "status": "done", "workspace": "", "created_at": 1.0, "updated_at": 1.0,
                                        "context": [], "answer": ""})
            for text in texts:
                db.sessions.insert_event(sid, "user_message", {"content": text})
        # No event matches all the terms; stopwords drop out and prefix matching survives in the fallback.
        found = search.search(db, f'"{phrase}" vineg* missingterm the')
    finally:
        db.close()
    assert found["mode"] == "any"
    assert [(row["id"], row["terms"]) for row in found["results"]] == [("both", 2), ("one", 1)]
