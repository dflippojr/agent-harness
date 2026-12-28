"""Phase 2 API tests: web app, security guard, notifications, token approvals, templates, changes, rerun."""

from __future__ import annotations

import subprocess
import time

import pytest

from fastapi.testclient import TestClient

from harness.api import create_app
from harness import config as config_mod, runner
from harness.config import NotifyConfig
from harness.digests import sha256_hex
from harness.llm import Completion
from harness.manager import Manager

from test_daemon import Script, call, make_cfg
from host_git import needs_host_git
from waits import looks_no_more, scaled

LOGIN = "me@example.com"
PUBLIC = "https://tower.example.ts.net"


def make_client(tmp_path, steps, rules=None):
    cfg = make_cfg(tmp_path, rules=rules)
    cfg.public_url = PUBLIC
    cfg.allowed_logins = [LOGIN]
    cfg.notify = NotifyConfig(enabled=True, server="http://127.0.0.1:9", topic="t")
    m = Manager(cfg, chat=Script(steps))
    sent: list[dict] = []

    async def fake_publish(client, payload):
        sent.append(payload)
    m.notifier.publish = fake_publish
    return TestClient(create_app(m)), m, sent


def wait_for(fn):
    """For a decided approval see `looks_no_more` too: a run reads its approval again within this time."""
    end = time.monotonic() + scaled(30)
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def test_github_routes_are_owner_only(tmp_path):
    client, _, _ = make_client(tmp_path, [Completion(content="hi")])
    with client:
        path = "/github/projects/scratch/items"
        assert client.get(path, headers={"Tailscale-User-Login": LOGIN}).status_code == 400
        assert client.get(path, headers={"Tailscale-User-Login": "intruder@example.com"}).status_code == 403
        assert client.post("/github/sessions", json={"prompt": "x", "project": "scratch", "number": 1},
                           headers={"Tailscale-User-Login": "intruder@example.com"}).status_code == 403


def test_github_routes_serve_owner_and_build_prompt(tmp_path, monkeypatch):
    from harness import github_tasks
    from harness.config import Project
    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    m.cfg.projects["ghp"] = Project(name="ghp", repo="https://github.com/o/r")
    m.cfg.projects["remote"] = Project(name="remote", repo="https://github.com/o/r", target="macbook")
    seen = {}
    monkeypatch.setattr(github_tasks, "list_items", lambda cfg, repo, page, q: {"items": [], "repo": repo, "page": page, "q": q})
    issue = {"kind": "issue", "number": 5, "title": "T", "author": "a", "labels": [], "body": "b",
             "comments": [], "base_branch": ""}
    pr = {**issue, "kind": "pr", "base_branch": "feat/x"}
    sources = {5: issue, 6: pr}
    monkeypatch.setattr(github_tasks, "item", lambda cfg, repo, number: sources[number])
    monkeypatch.setattr(m, "create", lambda prompt, **kw: seen.update(prompt=prompt, **kw) or {"id": "s1"})
    monkeypatch.setattr(m, "summary", lambda s: s)
    oh = {"Tailscale-User-Login": LOGIN}
    with client:
        listed = client.get("/github/projects/ghp/items?page=2&q=bug", headers=oh).json()
        assert (listed["repo"], listed["page"], listed["q"]) == ("o/r", 2, "bug")
        assert client.get("/github/projects/ghp/items/5", headers=oh).json()["number"] == 5
        made = client.post("/github/sessions", json={"prompt": "x", "project": "ghp", "number": 6}, headers=oh)
        assert made.status_code == 201
        assert seen["app_metadata"] == {"github_base_branch": "feat/x",
                                        "github_item": {"repo": "o/r", "kind": "pr", "number": 6}}
        assert "EXTERNAL CONTENT" in seen["prompt"] and seen["title"] == "T"
        # A PR on a remote runner project is refused; an issue is fine.
        bad = client.post("/github/sessions", json={"prompt": "x", "project": "remote", "number": 6}, headers=oh)
        assert bad.status_code == 400
        ok = client.post("/github/sessions", json={"prompt": "x", "project": "remote", "number": 5}, headers=oh)
        assert ok.status_code == 201


def test_pushed_session_links_to_github_pull_request(tmp_path):
    """#665: a GitHub push offers GitHub's compare page with the title and `Closes #N`, or the PR it updated."""
    from urllib.parse import parse_qs, urlsplit
    from harness.config import Project
    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    m.cfg.projects["ghp"] = Project(name="ghp", repo="https://github.com/o/r.git")
    m.cfg.projects["gitlab"] = Project(name="gitlab", repo="https://gitlab.com/o/r")
    oh = {"Tailscale-User-Login": LOGIN}
    with client:
        sid = client.post("/sessions", json={"prompt": "hi"}, headers=oh).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")

        def url(project="ghp", review="pushed", item=None, base="", title="Fix A & B #2 now"):
            meta = {"github_base_branch": base, **({"github_item": item} if item else {})}
            m.db.sessions.update_session(sid, project=project, review=review, branch="agent/abc", base_branch="main",
                                title=title, app_metadata=meta)
            return client.get(f"/sessions/{sid}", headers=oh).json().get("pull_request_url")

        issue = url(item={"repo": "o/r", "kind": "issue", "number": 5})
        assert issue.startswith("https://github.com/o/r/compare/main...agent/abc?expand=1&title=")
        assert "title=Fix%20A%20%26%20B%20%232%20now" in issue and issue.endswith("&body=Closes%20%235")
        query = parse_qs(urlsplit(issue).query)
        assert query == {"expand": ["1"], "title": ["Fix A & B #2 now"], "body": ["Closes #5"]}
        # A PR session pushed its own branch, so the compare page targets the PR's head branch, without `Closes`.
        assert url(item={"repo": "o/r", "kind": "pr", "number": 6}, base="feat/x") == (
            "https://github.com/o/r/compare/feat/x...agent/abc?expand=1&title=Fix%20A%20%26%20B%20%232%20now")
        plain = url()
        assert plain == "https://github.com/o/r/compare/main...agent/abc?expand=1&title=Fix%20A%20%26%20B%20%232%20now"
        assert parse_qs(urlsplit(url(title="x" * 300)).query)["title"] == ["x" * 200]
        # An item from another repository (the project URL changed) is not trusted for `Closes #N`.
        assert "body" not in url(item={"repo": "o/other", "kind": "issue", "number": 5})
        # App session metadata is caller-supplied; a malformed item is ignored instead of breaking the summary.
        for bad in ("reference", ["o/r", 5], {"repo": "o/r", "kind": "issue", "number": "5"}):
            assert "body" not in url(item=bad)
        assert "/compare/main...agent/abc?" in url(base=5)
        assert url(project="scratch") is None
        assert url(project="gitlab") is None
        assert url(review="") is None
        assert url(review="merged") is None
        # A member's push goes to their stored GitHub source URL, not the managed local repository.
        m.cfg.projects["local"] = Project(name="local", repo=str(tmp_path / "managed"))
        m._member_github_project = lambda s, project: {"source_url": "https://github.com/alice/repo.git"}
        assert url(project="local") == ("https://github.com/alice/repo/compare/main...agent/abc"
                                        "?expand=1&title=Fix%20A%20%26%20B%20%232%20now")


def test_profile_identity_and_csrf_guard(tmp_path):
    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    with client:
        profile = client.get("/profile").json()
        assert profile["emoji"] == "🙂"
        assert "🚀" in profile["choices"]
        assert client.put("/profile", json={"emoji": "🚀"}).json()["emoji"] == "🚀"
        assert client.get("/profile").json()["emoji"] == "🚀"
        assert client.put("/profile", json={"emoji": "nope"}).status_code == 400
        assert client.get("/sw.js").headers["content-type"].startswith("text/javascript")
        manifest = client.get("/manifest.webmanifest").json()
        assert manifest["display"] == "standalone"
        assert manifest["name"] == "Stables"
        assert manifest["short_name"] == "Stables"
        # tailnet identity
        assert client.get("/sessions", headers={"Tailscale-User-Login": "intruder@example.com"}).status_code == 403
        me = client.get("/me", headers={"Tailscale-User-Login": LOGIN}).json()
        assert me["login"] == LOGIN
        assert me["role"] == "owner"
        assert me["guest_until"] is None
        # cross-site browser POSTs are refused; same-origin and non-browser clients are fine
        body = {"prompt": "hello"}
        assert client.post("/sessions", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post("/sessions", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post("/sessions", json=body, headers={"Origin": PUBLIC}).status_code == 201
        assert client.post("/sessions", json=body).status_code == 201


def test_owner_created_project_overlay_roundtrip(tmp_path):
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    (config_dir / "harness.yaml").write_text(
        "default_model: fake\nmodels:\n  fake:\n    base_url: http://127.0.0.1:1\n", encoding="utf-8")
    public_projects = "projects:\n  scratch:\n    description: Built in\n"
    (config_dir / "projects.yaml").write_text(public_projects, encoding="utf-8")

    cfg = config_mod.load(config_dir, data_dir)
    saved = config_mod.add_project(cfg, config_mod.Project(
        name="My-Repo", description="  Reviewable work  ", target="tower",
        repo="https://example.test/owner/repo.git", owner_id="owner"))
    assert saved.name == "my-repo"
    assert saved.managed
    assert cfg.projects["my-repo"].repo.endswith("repo.git")
    assert (config_dir / "projects.yaml").read_text(encoding="utf-8") == public_projects
    assert "my-repo" in (data_dir / "projects.yaml").read_text(encoding="utf-8")

    reloaded = config_mod.load(config_dir, data_dir)
    assert reloaded.projects["scratch"].managed is False
    assert reloaded.projects["my-repo"].managed is True
    assert reloaded.projects["my-repo"].owner_id == "owner"


def test_create_project_api_is_hot_and_private(tmp_path):
    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    owner = {"Tailscale-User-Login": LOGIN}
    with client:
        created = client.post("/projects", headers=owner, json={
            "name": "notes", "description": "Personal notes", "target": "tower", "repo": "",
        })
        assert created.status_code == 201
        assert created.json() == {"name": "notes", "description": "Personal notes", "repo": False,
                                  "homelab": False, "target": "tower", "managed": True}
        assert any(p["name"] == "notes" for p in client.get("/projects", headers=owner).json())
        assert (m.cfg.data_dir / "projects.yaml").exists()
        session = client.post("/sessions", headers=owner, json={"prompt": "hello", "project": "notes"})
        assert session.status_code == 201
        assert m.db.sessions.get_session(session.json()["id"])["owner_id"] == "owner"
        assert client.post("/projects", headers=owner, json={"name": "notes"}).status_code == 400
        assert client.post("/projects", headers=owner, json={"name": "Not a slug"}).status_code == 400
        assert client.post("/projects", headers=owner,
                           json={"name": "away", "target": "macbook"}).status_code == 400


def test_rename_session(tmp_path):
    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    with client:
        sid = client.post("/sessions", json={"prompt": "Make dark mode black"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        renamed = client.patch(f"/sessions/{sid}", json={"title": "  Dark mode  "}).json()
        assert renamed["title"] == "Dark mode"
        assert client.get(f"/sessions/{sid}").json()["title"] == "Dark mode"
        assert client.get("/sessions").json()[0]["title"] == "Dark mode"
        assert client.put(f"/sessions/{sid}", json={"title": "Palette"}).json()["title"] == "Palette"
        assert client.patch(f"/sessions/{sid}", json={"title": "   "}).status_code == 400
        assert client.patch(f"/sessions/{sid}", json={"title": "x" * 121}).status_code == 400


def test_session_list_has_whole_chat_summary(tmp_path):
    client, m, _ = make_client(tmp_path, [Completion(content="Changed the palette."),
                                          Completion(content="Moved the control to the header.")])
    with client:
        sid = client.post("/sessions", json={"prompt": "Make dark mode black"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        client.post(f"/sessions/{sid}/messages", json={"content": "Also move the profile control"})
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        card = next(item for item in client.get("/sessions").json() if item["id"] == sid)
        assert "Make dark mode black" in card["chat_summary"]
        assert "Also move the profile control" in card["chat_summary"]
        assert "Moved the control to the header" in card["chat_summary"]
        assert "answer_preview" not in card


def test_approval_notification_and_token_buttons(tmp_path, monkeypatch):
    looks_no_more(monkeypatch, runner)  # a run that waits for a decision would read the approval again every 30 s
    rules = [{"tool": "read_file", "action": "ask", "reason": "test gate"}]  # a call every platform can ask about
    steps = [Completion(tool_calls=[call("read_file", 0, path="a.txt")]), Completion(content="all done")]
    client, m, sent = make_client(tmp_path, steps, rules=rules)
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        note = wait_for(lambda: next((p for p in sent if p.get("actions")), None))
        approval = m.db.sessions.pending_approvals(sid)[0]
        assert note["title"].startswith("Approve?")
        assert note["sequence_id"] == approval["id"]
        assert note["click"] == f"{PUBLIC}/#/s/{sid}/approval/{approval['id']}"
        approve_url = note["actions"][0]["url"]
        assert approve_url.startswith(f"{PUBLIC}/a/") and approve_url.endswith("/approve")
        assert sha256_hex(approve_url.split("/")[-2]) == approval["token"]  # the store keeps the link's digest
        # tokens never leak through the API
        assert "token" not in client.get(f"/sessions/{sid}").json()["pending_approvals"][0]
        shown = client.get(f"/sessions/{sid}/approvals?all=1").json()
        private = {"token", "run_id", "binding", "used_at"}  # the harness's own fields never leak through the API
        assert shown and private <= set(approval) and all(not private & set(a) for a in shown)
        # the button: POST with no body, as the ntfy app sends it
        assert client.post("/a/not-a-token/approve").status_code == 404
        path = approve_url[len(PUBLIC):]
        assert client.post(path).json()["status"] == "approved"
        assert client.post(path).json()["status"] == "approved"  # pressing twice is harmless
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        replaced = wait_for(lambda: next((p for p in sent if p.get("sequence_id") == approval["id"]
                                          and "Approved" in p["title"]), None))
        assert "a.txt" in replaced["message"]
        done = wait_for(lambda: next((p for p in sent if p["title"].startswith("Done")), None))
        assert done["message"] == "all done"
        assert done["click"].endswith(f"/#/s/{sid}")


def test_approval_requested_is_heard_only_once_the_session_waits(tmp_path, monkeypatch):
    """#1077: whoever hears `approval_requested` (the ntfy notifier, an event stream) and reads the session at once
    finds it `waiting_approval`, with the approval in `pending_approvals`, and has already heard that status."""
    looks_no_more(monkeypatch, runner)  # a run that waits for a decision would read the approval again every 30 s
    rules = [{"tool": "read_file", "action": "ask", "reason": "test gate"}]  # a call every platform can ask about
    steps = [Completion(tool_calls=[call("read_file", 0, path="a.txt")]), Completion(content="done")]
    client, m, _ = make_client(tmp_path, steps, rules=rules)
    heard: list[str] = []
    seen: list[dict] = []

    def probe(event: dict) -> None:  # bus listeners run synchronously, right after the event's commit
        heard.append(event["type"] if event["type"] != "status" else f"status:{event['data']['status']}")
        if event["type"] == "approval_requested":
            s = m.db.sessions.get_session(event["session_id"])
            seen.append({"status": s["status"], "pending": m.summary(s).get("pending_approvals"),
                         "id": event["data"]["id"], "heard": list(heard)})
    m.bus.add_listener(probe)
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        wait_for(lambda: seen)
        approval = seen[0]
        assert approval["status"] == "waiting_approval"
        assert [a["id"] for a in approval["pending"] or []] == [approval["id"]]
        assert "status:waiting_approval" in approval["heard"]
        client.post(f"/sessions/{sid}/approvals/{approval['id']}", json={"decision": "approve"})
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        assert heard.count("status:waiting_approval") == 1  # announced once, not again by the waiting caller


def test_approval_found_pending_again_parks_the_session_once(tmp_path):
    """#1077: an approval found pending again (a retried or recovered call) parks a session that is not yet
    `waiting_approval`, and announces nothing new for one that already is."""
    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    statuses: list[str] = []
    m.bus.add_listener(lambda e: statuses.append(e["data"]["status"]) if e["type"] == "status" else None)
    deliver = m.bus._deliver

    def slow_done(sid, event):
        # #1090: an event is delivered on the loop after its write commits, so a reader of the database can see
        # `done` before the listener hears it. Widen that window so the test cannot pass by luck.
        if event["type"] == "status" and event["data"]["status"] == "done":
            time.sleep(0.3)
        deliver(sid, event)

    m.bus._deliver = slow_done
    with client:
        sid = client.post("/sessions", json={"prompt": "hello"}).json()["id"]
        # Wait for the listener to hear `done`, not for the database to read it: the event is delivered after
        # the commit, so a status it brings late would otherwise land after the clear (#1090).
        wait_for(lambda: "done" in statuses)
        assert m.db.sessions.get_session(sid)["status"] == "done"
        statuses.clear()
        client.portal.call(m.runner._await_approval_status, sid)
        assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
        client.portal.call(m.runner._await_approval_status, sid)
        assert statuses == ["waiting_approval"]


@needs_host_git
def test_templates_rerun_and_changes(tmp_path):
    steps = [
        Completion(tool_calls=[call("write_file", 0, path="repo/new.txt", content="hello\n")]),
        Completion(content="wrote it"),
    ]
    client, m, _ = make_client(tmp_path, steps)
    with client:
        t = client.post("/templates", json={"name": "Fix tests", "prompt": "fix the tests"}).json()
        assert client.get("/templates").json()[0]["name"] == "Fix tests"
        assert client.put(f"/templates/{t['id']}", json={"name": "Fix", "prompt": "p"}).json()["name"] == "Fix"
        assert client.post("/templates", json={"name": "x", "prompt": "y", "project": "nope"}).status_code == 400
        assert client.delete(f"/templates/{t['id']}").status_code == 204

        s = client.post("/sessions", json={"prompt": "make a file"}).json()
        repo = m.cfg.workspaces_dir / s["id"] / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        wait_for(lambda: m.db.sessions.get_session(s["id"])["status"] == "done")
        changes = client.get(f"/sessions/{s['id']}/changes").json()["repos"][0]
        assert changes["path"] == "repo"
        assert "+hello" in changes["diff"]
        assert {"path": "new.txt", "status": "??"} in changes["files"]

        again = client.post(f"/sessions/{s['id']}/rerun").json()
        assert again["id"] != s["id"]
        assert again["title"] == s["title"]
        assert m.original_prompt(again["id"]) == "make a file"


def test_sleeping_model_is_announced_and_warmed(tmp_path):
    from harness_modules.local_model.warmup import READY, SLEEPING

    client, m, sent = make_client(tmp_path, [Completion(content="hello")])
    states = {"now": SLEEPING}
    warmed = []

    async def fake_state(model):
        return states["now"]

    async def fake_wake(model):
        warmed.append(model.name)
        states["now"] = READY

    m.warmer.state = fake_state
    m.warmer._wake = fake_wake
    with client:
        assert client.get("/models/status").json()[0]["state"] == SLEEPING
        assert client.post("/models/warm").json()["state"] == SLEEPING
        wait_for(lambda: warmed == ["fake"])
        assert client.get("/models/status").json()[0]["state"] == READY

        states["now"] = SLEEPING  # asleep again when the task starts
        sid = client.post("/sessions", json={"prompt": "hi"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        types = [e["type"] for e in m.db.sessions.events(sid)]
        assert types.index("model_waking") < types.index("model_ready") < types.index("assistant")
        note = wait_for(lambda: next((p for p in sent if p["title"].startswith("Waking the model")), None))
        assert note["priority"] == 2
        assert note["click"].endswith(f"/#/s/{sid}")
        assert "model ready after" in client.get(f"/sessions/{sid}/transcript").text


def test_guest_demo_access(tmp_path):
    from datetime import datetime, timedelta, timezone

    from harness.access import parse_guest_until
    from harness.config import GuestAccess

    now = datetime.now(timezone.utc)
    future = (now + timedelta(hours=2)).isoformat()
    past = (now - timedelta(hours=1)).isoformat()
    until = parse_guest_until(future)
    assert until is not None
    assert until > now

    client, m, _ = make_client(tmp_path, [Completion(content="hi")])
    guest = "buddy@example.com"
    m.cfg.guests = [GuestAccess(login=guest, until=future)]
    gh = {"Tailscale-User-Login": guest, "Tailscale-User-Name": "Buddy"}
    oh = {"Tailscale-User-Login": LOGIN}

    with client:
        me = client.get("/me", headers=gh).json()
        assert me["role"] == "guest"
        assert me["login"] == guest
        assert me["name"] == "Buddy"
        assert me["notify"]["topic"] == ""
        assert me["guest_until"]
        assert client.get("/projects", headers=gh).json() == []
        assert client.get("/sessions", headers=gh).json() == []
        assert client.get("/queue", headers=gh).json() == []
        assert client.get("/search?q=hello", headers=gh).json()["results"] == []
        assert client.get("/templates", headers=gh).json() == []
        assert client.get("/maintenance", headers=gh).status_code == 403
        assert client.get("/keys", headers=gh).status_code == 403
        assert client.get("/metrics", headers=gh).status_code == 403
        assert client.get("/api/admin/v1", headers=gh).status_code == 403
        assert "owner API" in client.get("/api/admin/v1/sessions", headers=gh).json()["detail"]
        denied = client.post("/sessions", json={"prompt": "hello"}, headers=gh)
        assert denied.status_code == 403
        assert "read-only" in denied.json()["detail"]
        assert client.put("/profile", json={"emoji": "🚀"}, headers=gh).status_code == 403
        assert client.post("/models/warm", headers=gh).status_code == 403
        created = client.post("/sessions", json={"prompt": "hello"}, headers=oh)
        assert created.status_code == 201
        sid = created.json()["id"]
        assert m.db.sessions.get_session(sid)["owner_id"] == "owner"
        assert client.patch(f"/sessions/{sid}", json={"title": "Nope"}, headers=gh).status_code == 403
        assert client.get(f"/sessions/{sid}", headers=gh).status_code == 404
        assert client.get(f"/sessions/{sid}/transcript", headers=gh).status_code == 404
        assert client.get(f"/sessions/{sid}/changes", headers=gh).status_code == 404
        assert client.get(f"/sessions/{sid}/approvals", headers=gh).status_code == 404
        assert client.get(f"/sessions/{sid}/events?follow=false", headers=gh).status_code == 404
        assert client.post(f"/sessions/{sid}/cancel", headers=gh).status_code == 403
        assert client.post("/a/not-a-token/approve", headers=gh).status_code == 403

        m.cfg.guests = [GuestAccess(login=guest, until=past)]
        expired = client.get("/sessions", headers=gh)
        assert expired.status_code == 403
        assert "expired" in expired.json()["detail"]

        m.cfg.guests = [GuestAccess(login=guest, until="not-a-date")]
        assert client.get("/sessions", headers=gh).status_code == 403

        m.cfg.guests = [GuestAccess(login=LOGIN, until=future)]
        still_owner = client.get("/me", headers=oh).json()
        assert still_owner["role"] == "owner"

        m.cfg.allowed_logins = []
        m.cfg.guests = [GuestAccess(login=guest, until=future)]
        open_tailnet = client.get("/me", headers=gh).json()
        assert open_tailnet["role"] == "owner"

        from harness.config import _load_guests
        loaded = _load_guests([guest, {"login": "other@example.com", "until": future}])
        assert loaded[0].login == guest
        assert loaded[0].until == ""
        assert loaded[1].login == "other@example.com"
        assert loaded[1].until == future


def test_approval_link_is_kept_as_a_digest_and_still_decides(tmp_path, monkeypatch):
    """The notification's approve link decides the approval; the store keeps only the link's SHA-256, issued once."""
    looks_no_more(monkeypatch, runner)  # a run that waits for a decision would read the approval again every 30 s
    rules = [{"tool": "read_file", "action": "ask", "reason": "test gate"}]  # a call every platform can ask about
    steps = [Completion(tool_calls=[call("read_file", 0, path="a.txt")]), Completion(content="all done")]
    client, m, sent = make_client(tmp_path, steps, rules=rules)
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        note = wait_for(lambda: next((p for p in sent if p.get("actions")), None))
        approve_path = note["actions"][0]["url"][len(PUBLIC):]
        deny_path = note["actions"][1]["url"][len(PUBLIC):]
        link = approve_path.split("/")[2]
        assert approve_path == f"/a/{link}/approve" and deny_path == f"/a/{link}/deny" and len(link) >= 32
        row = m.db.sessions.pending_approvals(sid)[0]
        assert row["token"] == sha256_hex(link)
        assert link not in {str(value) for value in row.values()}
        assert m.db.sessions.issue_approval_link(row["id"]) is None  # one link per approval, never a second
        stores = [p for p in tmp_path.rglob("*") if p.is_file() and p.read_bytes()[:16] == b"SQLite format 3\x00"]
        assert stores
        for path in stores + [p.with_name(p.name + "-wal") for p in stores if p.with_name(p.name + "-wal").is_file()]:
            assert link.encode() not in path.read_bytes(), path
        assert client.post(f"/a/{link}x/approve").status_code == 404  # never equal to the real link
        assert client.post(f"/a/{row['token']}/approve").status_code == 404  # the stored digest is no link
        assert client.post("/a/%ED%A0%80/approve").status_code == 404
        assert m.db.sessions.get_approval(row["id"])["status"] == "pending"
        assert client.post(approve_path).json()["status"] == "approved"
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")


def _pending_link(tmp_path):
    rules = [{"tool": "read_file", "action": "ask", "reason": "test gate"}]
    steps = [Completion(tool_calls=[call("read_file", 0, path="a.txt")]), Completion(content="all done")]
    client, m, sent = make_client(tmp_path, steps, rules=rules)
    return client, m, sent


def test_a_refused_one_tap_request_logs_its_path_without_the_link(tmp_path, monkeypatch, caplog):
    """The refusal log names the one-tap route with the link left out; the link still decides afterwards."""
    looks_no_more(monkeypatch, runner)  # a run that waits for a decision would read the approval again every 30 s
    from datetime import datetime, timedelta, timezone

    from harness.config import GuestAccess

    client, m, sent = _pending_link(tmp_path)
    guest = "buddy@example.com"
    m.cfg.guests = [GuestAccess(login=guest, until=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat())]
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        note = wait_for(lambda: next((p for p in sent if p.get("actions")), None))
        approve_path = note["actions"][0]["url"][len(PUBLIC):]
        link = approve_path.split("/")[2]
        caplog.clear()
        with caplog.at_level("WARNING", logger="harness.api"):
            stranger = client.post(approve_path, headers={"Tailscale-User-Login": "stranger@example.com"})
            visitor = client.post(f"/a/{link}/deny", headers={"Tailscale-User-Login": guest})
        assert (stranger.status_code, visitor.status_code) == (403, 403)
        refusals = [r.getMessage() for r in caplog.records if r.getMessage().startswith("refused")]
        assert len(refusals) == 2, refusals
        assert all(link not in line for line in refusals), refusals
        assert "POST /a/<redacted>/approve from tailnet login" in refusals[0]
        assert "POST /a/<redacted>/deny from" in refusals[1]
        assert m.db.sessions.pending_approvals(sid)
        assert client.post(approve_path).json()["status"] == "approved"
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")


def test_a_decision_note_with_an_unpaired_surrogate_gets_a_422_and_decides_nothing(tmp_path, monkeypatch):
    looks_no_more(monkeypatch, runner)  # a run that waits for a decision would read the approval again every 30 s
    client, m, sent = _pending_link(tmp_path)
    with client:
        sid = client.post("/sessions", json={"prompt": "read a file", "project": "guarded"}).json()["id"]
        wait_for(lambda: m.db.sessions.pending_approvals(sid))
        loose = TestClient(client.app, raise_server_exceptions=False)
        r = loose.post(f"/sessions/{sid}/approvals/pending", content=b'{"decision": "approve", "note": "\\ud800"}',
                       headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.text
        assert [e["loc"] for e in r.json()["detail"]] == [["body", "note"]]
        assert m.db.sessions.pending_approvals(sid)
        assert m.db.sessions.get_session(sid)["status"] == "waiting_approval"
        ok = client.post(f"/sessions/{sid}/approvals/pending", json={"decision": "approve", "note": "fine ✓"})
        assert ok.status_code == 200, ok.text
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")


@pytest.mark.parametrize("path,logged", [
    ("/a/SomeLink123/approve", "/a/<redacted>/approve"),
    ("/a/SomeLink123/deny", "/a/<redacted>/deny"),
    ("/a/SomeLink123/other", "/a/<redacted>/other"),
    ("/api/v1/sessions", "/api/v1/sessions"),
    ("/a/b/c/d", "/a/b/c/d"),
])
def test_refusal_logs_leave_the_one_tap_link_out(path, logged):
    from harness.api import _logged_path
    assert _logged_path(path) == logged


SESSION_JSON = {"Content-Type": "application/json"}


def _post_raw(client, path: str, body: bytes):
    loose = TestClient(client.app, raise_server_exceptions=False)  # a 500 shows as a status, not a raised error
    return loose.post(path, content=body, headers=SESSION_JSON)


@pytest.mark.parametrize("prompt", [
    b'"\\ud800"',                  # an escaped high surrogate
    b'"\\udc00"',                  # an escaped low surrogate
    b'"ok \\ude00\\ud83d"',        # a pair in the wrong order is two lone surrogates
    b'"\\ud83d."',                 # a high surrogate followed by something other than a low one
    b'"\xed\xa0\x80"',             # the UTF-8 bytes of a surrogate, which json decodes as one
], ids=["high", "low", "reversed-pair", "unpaired-high", "raw-bytes"])
def test_a_prompt_with_an_unpaired_surrogate_gets_a_422_and_creates_no_session(tmp_path, prompt):
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        r = _post_raw(client, "/sessions", b'{"prompt": ' + prompt + b'}')
        assert r.status_code == 422, r.text
        assert [(e["type"], e["loc"]) for e in r.json()["detail"]] == [("string_unicode", ["body", "prompt"])]
        assert r.content.isascii()  # the rejected input is echoed with ASCII escapes
        assert m.db.sessions.list_sessions() == []


@pytest.mark.parametrize("body,loc", [
    (b'{"prompt": "hi", "extra": {"list": [1, {"deep": "\\ud800"}]}}', ["body", "extra", "list", 1, "deep"]),
    (b'{"prompt": "hi", "extra": {"\\udfff": 1}}', ["body", "extra", "\udfff"]),
    (b'{"\\ud800": "hi", "prompt": "hi"}', ["body", "\ud800"]),
], ids=["nested-value", "nested-key", "top-level-key"])
def test_an_unpaired_surrogate_anywhere_in_a_body_gets_a_422(tmp_path, body, loc):
    """Even in a key or a field the model ignores: the body is refused while it is decoded, before validation."""
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        r = _post_raw(client, "/sessions", body)
        assert r.status_code == 422, r.text
        assert [(e["type"], e["loc"]) for e in r.json()["detail"]] == [("string_unicode", loc)]
        assert r.content.isascii()
        assert m.db.sessions.list_sessions() == []



def test_a_body_too_wide_to_name_its_unpaired_surrogate_gets_a_422_for_the_whole_body(tmp_path):
    """Naming the string takes a walk of the body. Past a fixed number of items the walk stops, and the body is refused
    as a whole with the same 422 type: the refusal costs the same for a body of any width."""
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        r = _post_raw(client, "/sessions", b'{"prompt": "hi", "extra": [' + b"0," * 2**17 + b'"\\ud800"]}')
        assert r.status_code == 422, r.text[:300]
        [error] = r.json()["detail"]
        assert (error["type"], error["loc"], error["input"]) == ("string_unicode", ["body"], None)
        assert "unpaired surrogate" in error["msg"]
        assert m.db.sessions.list_sessions() == []
        assert len(r.content) < 1000   # nothing of the body is echoed back



def test_a_body_too_deep_and_too_wide_to_check_gets_a_422_for_the_whole_body(tmp_path):
    """Where the C encoder's nesting limit is below the parser's (Python 3.14), a body nested between the two is
    checked by the walk; one that is also too wide for it is refused as a whole, as a body that cannot be decoded."""
    from test_request_body_parse import WALK_BUDGET, _deeper_than_the_encoder
    depth = _deeper_than_the_encoder()
    if not depth:
        pytest.skip("the C encoder and decoder share one nesting limit on this interpreter (Python 3.12)")
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        extra = b'{"a":' * depth + b"[" + b"0," * (2 * WALK_BUDGET) + b"0]" + b"}" * depth
        r = _post_raw(client, "/sessions", b'{"prompt": "hi", "extra": ' + extra + b"}")
        assert r.status_code == 422, r.text[:300]
        [error] = r.json()["detail"]
        assert (error["type"], error["loc"], error["input"]) == ("json_invalid", ["body"], None)
        assert "unpaired surrogate" in error["msg"]
        assert m.db.sessions.list_sessions() == []
        narrow = b'{"a":' * depth + b"1" + b"}" * depth
        assert _post_raw(client, "/sessions", b'{"prompt": "hi", "extra": ' + narrow + b"}").status_code == 201


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-16", "utf-32-le", "utf-32-be"])
@pytest.mark.parametrize("prompt", ['"\\ud800"', '"\ud800"'], ids=["escaped", "code-unit"])
def test_a_utf16_or_utf32_body_holding_a_lone_surrogate_is_refused(tmp_path, encoding, prompt):
    """json decodes a UTF-16 or UTF-32 body too (a lone code unit with `surrogatepass`): the check looks at the decoded
    strings, not at the bytes, so such a body is refused like a UTF-8 one, and the same body without it is taken."""
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        r = _post_raw(client, "/sessions", ('{"prompt": %s}' % prompt).encode(encoding, "surrogatepass"))
        assert r.status_code == 422, r.text
        assert [(e["type"], e["loc"]) for e in r.json()["detail"]] == [("string_unicode", ["body", "prompt"])]
        assert m.db.sessions.list_sessions() == []
        assert _post_raw(client, "/sessions", '{"prompt": "ok \u00e9"}'.encode(encoding)).status_code == 201


@pytest.mark.parametrize("prompt", [
    b'"\\ud83d\\ude00"',               # an escaped surrogate pair
    '"\U0001F600"'.encode("utf-8"),    # the same character, sent as UTF-8
    b'"\\uD83D\\uDE00"',               # an escaped pair in capitals
], ids=["escaped-pair", "literal", "escaped-pair-upper"])
def test_a_prompt_with_a_valid_surrogate_pair_still_creates_the_session(tmp_path, prompt):
    client, m, _ = make_client(tmp_path, [Completion(content="done")])
    with client:
        r = _post_raw(client, "/sessions", b'{"prompt": ' + prompt + b', "title": ' + prompt + b'}')
        assert r.status_code == 201, r.text
        assert m.db.sessions.get_session(r.json()["id"])["title"] == "\U0001F600"
