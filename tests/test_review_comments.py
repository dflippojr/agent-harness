"""Line comments on the Changes diff: parsing, staleness, and the draft -> one follow-up flow."""

from __future__ import annotations

import asyncio
import subprocess
from concurrent.futures import ThreadPoolExecutor
from itertools import count

from harness import review_comments as rc
from harness import session_store
from harness.llm import Completion
from harness.manager import HarnessError

from test_api import make_client, wait_for
from test_daemon import call
from host_git import needs_host_git

DIFF = """diff --git a/a.txt b/a.txt
index 111..222 100644
--- a/a.txt
+++ b/a.txt
@@ -1,4 +1,4 @@
 one
-two
-three
+TWO
+THREE
 four
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
--- a/gone.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-bye
-now
"""


def test_parse_diff_sides_and_ranges():
    files = rc.parse_diff(DIFF)
    assert [f["name"] for f in files] == ["a.txt", "gone.txt"]
    assert rc.side_lines(files, "a.txt", "old") == {1: "one", 2: "two", 3: "three", 4: "four"}
    assert rc.side_lines(files, "a.txt", "new") == {1: "one", 2: "TWO", 3: "THREE", 4: "four"}
    assert rc.side_lines(files, "gone.txt", "old") == {1: "bye", 2: "now"}
    assert rc.side_lines(files, "gone.txt", "new") == {}


def _comment(**kw):
    base = {"repo": ".", "path": "gone.txt", "side": "old", "start_line": 1, "end_line": 2,
            "quoted": ["bye", "now"], "comment": "why delete?", "base": "b", "head": "h"}
    return rc.validate({**base, **kw})


def test_validate_rejects_bad_ranges():
    for bad in ({"side": "middle"}, {"start_line": 3, "end_line": 2}, {"quoted": ["x"]}, {"comment": " "}):
        try:
            _comment(**bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_deleted_range_round_trips_and_stale_is_flagged():
    repos = [{"path": ".", "diff": DIFF}]
    fresh = _comment()
    assert rc.current_quote(fresh, repos) == (False, ["bye", "now"])
    msg = rc.format_message([fresh], repos)
    assert "gone.txt, line 1-2 in the removed (old) lines" in msg
    assert "> bye" in msg
    assert "STALE" not in msg
    stale = _comment(path="a.txt", side="new", start_line=2, end_line=3, quoted=["two", "three"])
    is_stale, now = rc.current_quote(stale, repos)
    assert is_stale
    assert now == ["TWO", "THREE"]
    msg = rc.format_message([stale], repos)
    assert "STALE" in msg
    assert "> TWO" in msg
    assert "> two" not in msg
    assert rc.current_quote(_comment(path="missing.txt"), repos)[0]


@needs_host_git
def test_draft_survives_restart_and_sends_one_followup(tmp_path):
    steps = [Completion(tool_calls=[call("write_file", 0, path="repo/new.txt", content="hello\nworld\n")]),
             Completion(content="wrote it"), Completion(content="fixed")]
    client, m, _ = make_client(tmp_path, steps)
    with client:
        s = client.post("/sessions", json={"prompt": "make a file"}).json()
        repo = m.cfg.workspaces_dir / s["id"] / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        wait_for(lambda: m.db.sessions.get_session(s["id"])["status"] == "done")
        parsed = client.get(f"/sessions/{s['id']}/changes").json()["repos"][0]["parsed"]
        assert rc.side_lines(parsed, "new.txt", "new") == {1: "hello", 2: "world"}
        url = f"/sessions/{s['id']}/review-comments"
        made = client.post(url, json={"repo": "repo", "path": "new.txt", "side": "new", "start_line": 1,
                                      "end_line": 2, "quoted": ["hello", "world"], "comment": "greet better"})
        assert made.status_code == 201
        assert client.post(url, json={"path": "x", "side": "new", "start_line": 1, "quoted": [], "comment": "c"}
                           ).status_code == 400
        assert [c["comment"] for c in client.get(url).json()] == ["greet better"]
        # a fresh Database handle on the same file (daemon restart) still sees the draft, in Web's store (#330)
        from pathlib import Path

        from harness.app_stores import APP_STORE_FILE, WEB_APP_ID
        from harness.db import Database
        assert Database(Path(m.cfg.data_dir) / "apps" / WEB_APP_ID / APP_STORE_FILE).sessions.list_review_comments(s["id"])
        sent = client.post(url + "/send")
        assert sent.status_code == 200
        wait_for(lambda: m.db.sessions.get_session(s["id"])["status"] == "done")
        msgs = [e["data"]["content"] for e in m.db.sessions.events(s["id"]) if e["type"] == "user_message"]
        assert len(msgs) == 2
        assert "new.txt, line 1-2 in the new lines" in msgs[1]
        assert "greet better" in msgs[1]
        assert client.get(url).json() == []
        assert client.post(url + "/send").status_code == 400
        assert client.delete(f"{url}/rc-nope").status_code == 404


def _with_drafts(client, m, *comments: str) -> tuple[str, str]:
    """A finished session with one draft for each of `comments`: its id and the address of its drafts."""
    sid = client.post("/sessions", json={"prompt": "make a file"}).json()["id"]
    wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
    for text in comments:
        m.add_review_comment(sid, {"repo": ".", "path": "a.txt", "side": "new", "start_line": 1, "end_line": 1,
                                   "quoted": ["one"], "comment": text})
    return sid, f"/sessions/{sid}/review-comments"


def _sent(m, sid: str) -> list[str]:
    return [e["data"]["content"] for e in m.db.sessions.events(sid) if e["type"] == "user_message"][1:]


def test_drafts_sent_from_two_devices_at_once_reach_the_agent_once(tmp_path):
    client, m, _ = make_client(tmp_path, [Completion(content="ok")])
    with client:
        sid, url = _with_drafts(client, m, "greet better")
        changes, waiting, both = m.changes, [], asyncio.Event()

        async def held(ref):  # each request has read the drafts and goes on only when the other has too
            waiting.append(ref)
            if len(waiting) == 2:
                both.set()
            await both.wait()
            return await changes(ref)
        m.changes = held
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda _: client.post(url + "/send"), range(2)))
        assert len(_sent(m, sid)) == 1
        assert sorted(a.status_code for a in answers) == [200, 400]
        [refused] = [a for a in answers if a.status_code == 400]
        assert refused.json()["detail"] == "no draft comments to send"
        assert client.get(url).json() == []


def test_the_drafts_go_in_the_commit_that_sends_them(tmp_path):
    """So there is no moment between the two at which a crash could send them again or lose them."""
    client, m, _ = make_client(tmp_path, [Completion(content="ok")])
    with client:
        sid, url = _with_drafts(client, m, "greet better")
        spawn, at_commit = m._spawn, []

        def spawned(ref, recovered=False):  # the first thing after the commit
            at_commit.append((len(_sent(m, ref)), len(m.db.sessions.list_review_comments(ref))))
            spawn(ref, recovered)
        m._spawn = spawned
        assert client.post(url + "/send").status_code == 200
        assert at_commit == [(1, 0)]


def test_drafts_stay_when_the_send_fails(tmp_path, monkeypatch):
    client, m, _ = make_client(tmp_path, [Completion(content="ok")])
    with client:
        sid, url = _with_drafts(client, m, "greet better")

        def full(_session):  # one of the last checks of the write
            raise HarnessError(429, "the queue is full")
        with monkeypatch.context() as patch:
            patch.setattr(m, "_enforce_queue_caps", full)
            assert client.post(url + "/send").status_code == 429
        assert [c["comment"] for c in client.get(url).json()] == ["greet better"] and _sent(m, sid) == []
        assert client.post(url + "/send").status_code == 200
        assert len(_sent(m, sid)) == 1 and client.get(url).json() == []


def test_a_draft_that_is_deleted_or_added_during_the_send_is_not_in_the_message(tmp_path):
    client, m, _ = make_client(tmp_path, [Completion(content="ok")])
    with client:
        sid, url = _with_drafts(client, m, "greet better", "not this one")
        [dropped] = [c["id"] for c in client.get(url).json() if c["comment"] == "not this one"]
        changes = m.changes

        async def meanwhile(ref):
            m.delete_review_comment(ref, dropped)
            m.add_review_comment(ref, {"repo": ".", "path": "a.txt", "side": "new", "start_line": 1, "end_line": 1,
                                       "quoted": ["one"], "comment": "came later"})
            return await changes(ref)
        m.changes = meanwhile
        assert client.post(url + "/send").status_code == 200
        [message] = _sent(m, sid)
        assert "greet better" in message and "not this one" not in message and "came later" not in message
        assert [c["comment"] for c in client.get(url).json()] == ["came later"]


def test_drafts_with_the_same_time_keep_the_order_in_which_they_were_added(tmp_path, monkeypatch):
    client, m, _ = make_client(tmp_path, [Completion(content="ok")])
    with client:
        sid, url = _with_drafts(client, m)
        texts = ["first remark", "second remark", "third remark"]
        now = session_store.time.time()
        falling = count(10 ** 6, -1)  # each id sorts before the one made earlier
        with monkeypatch.context() as patch:
            patch.setattr(session_store.time, "time", lambda: now)  # stands still
            patch.setattr(session_store.secrets, "token_hex", lambda _n=None: f"{next(falling):010d}")
            for text in texts:
                m.add_review_comment(sid, {"repo": ".", "path": "a.txt", "side": "new", "start_line": 1,
                                           "end_line": 1, "quoted": ["one"], "comment": text})
        drafts = client.get(url).json()
        assert len({c["created_at"] for c in drafts}) == 1
        assert [c["comment"] for c in drafts] == texts
        assert client.post(url + "/send").status_code == 200
        [message] = _sent(m, sid)
        assert sorted(texts, key=message.index) == texts


# --- The automated review's summary line (review-v3), read back for readiness tools. ---

HEAD = "b" * 40


def _summary(sha=HEAD, criteria="2/3", findings=1):
    return f"<!-- agent-review: sha={sha} criteria={criteria} findings={findings} -->"


def test_review_summary_is_read_from_a_posted_comment():
    body = "\r\n".join([
        "Reviewed the full diff", "", "## Findings", "- **Spec** criterion two is not met", "",
        f"<!-- agent-review: sha={HEAD} mode=full base=main -->", _summary(),
    ])
    assert rc.parse_review_summary(body) == {"sha": HEAD, "criteria_met": 2, "criteria_total": 3, "findings": 1}


def test_review_summary_is_only_the_final_line():
    quoted = f"The reviewer quoted {_summary(criteria='3/3', findings=0)} inline."
    earlier = _summary(sha="a" * 40, criteria="3/3", findings=0)
    parsed = rc.parse_review_summary("\n".join([quoted, earlier, _summary(criteria="0/2", findings=2), "", ""]))
    assert parsed == {"sha": HEAD, "criteria_met": 0, "criteria_total": 2, "findings": 2}
    # A summary line anywhere but last, such as a quoted example in a comment without the job's footer, is not one.
    fenced = "\n".join(["```", _summary(criteria="3/3", findings=0), "```"])
    assert rc.parse_review_summary(fenced) is None
    assert rc.parse_review_summary("\n".join([earlier, "A later line of text."])) is None
    assert rc.parse_review_summary("\n".join([earlier, _summary(criteria="4/3")])) is None


def test_review_summary_rejects_missing_and_malformed_lines():
    assert rc.parse_review_summary("") is None
    assert rc.parse_review_summary(None) is None
    # The v2 coverage marker alone is not a summary.
    assert rc.parse_review_summary(f"<!-- agent-review: sha={HEAD} mode=full -->") is None
    for bad in (_summary(sha="B" * 40), _summary(sha="b" * 39), _summary(criteria="4/3"),
                _summary(criteria="x/3"), _summary(findings=-1), "x " + _summary(), _summary() + " x"):
        assert rc.parse_review_summary(bad) is None, bad
