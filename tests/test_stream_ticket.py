"""A stream ticket lets a request on for the event stream only: GET /api/v1/sessions/{ref}/events."""

from __future__ import annotations

import re
import time
from types import SimpleNamespace

import pytest
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.testclient import TestClient

from harness import apps, credential_audit, local_owner
from harness.admin import require_admin
from harness.api import mgr, owner_id
from harness.google_signin import SESSION_COOKIE
from harness.llm import Completion
from harness.manager import HarnessError
from request_limit import limit_requests
from test_browser_pairing import ORIGIN, OTHER, pair
from test_phase6 import app_client, wait_for

STREAM = "GET /api/v1/sessions/{ref}/events"
BAD_TICKET = "invalid or expired stream ticket"


@pytest.fixture
def stream(tmp_path):
    """A paired browser App with a finished session and a valid ticket. From here on the client sends no local owner
    token, so nothing but the ticket speaks for a request."""
    client, m = app_client(tmp_path, [Completion(content="finished"), Completion(content="finished too")])
    limit_requests(client.app)
    with client:
        headers = {"Authorization": f"Bearer {pair(client)['token']}", "Origin": ORIGIN}
        sids = [client.post("/api/v1/sessions", headers=headers, json={"prompt": "hello"}).json()["id"]
                for _ in range(2)]
        wait_for(lambda: all(m.db.sessions.get_session(sid)["status"] == "done" for sid in sids))
        ticket = client.post(f"/api/v1/sessions/{sids[0]}/events/ticket", headers=headers).json()["ticket"]
        client.local_owner = False
        yield SimpleNamespace(client=client, m=m, sid=sids[0], other_sid=sids[1], ticket=ticket, headers=headers)


def get_stream(client, sid, ticket, origin=ORIGIN, **headers):
    return client.get(f"/api/v1/sessions/{sid}/events", params={"ticket": ticket, "follow": "false"},
                      headers={"Origin": origin, **headers})


def example_paths(template: str, sid: str) -> set[str]:
    """Addresses of a route: each parameter reads "events", once with a real session's id for the session."""
    return {re.sub(r"\{[^}]+\}", "events", text) for text in (template, template.replace("{ref}", sid))}


def opened_by_a_ticket(client, sid: str, ticket: str, routes) -> set[str]:
    """Those of `routes` that answer a request without a credential differently once it carries a ticket."""
    opened = set()
    for route in routes:
        if isinstance(route, Mount) and isinstance(route.app, StaticFiles):
            template, methods = route.path + "/{path}", {"GET"}
        elif isinstance(route, Route):
            template, methods = route.path, set(route.methods or ())
        else:
            raise AssertionError(f"this check doesn't know how to ask a {type(route).__name__}: {route}")
        for path in example_paths(template, sid):
            for method in sorted(methods | {"HEAD", "OPTIONS"}):
                # The ticket is valid from its App's origin only. Off the App API that origin is refused by itself,
                # which would hide what the ticket does.
                headers = {"Origin": ORIGIN} if template.startswith("/api/v1") else {}
                bare = client.request(method, path, params={"follow": "false"}, headers=headers)
                if bare.status_code != 401:
                    continue  # open to everybody: no ticket needed
                asked = client.request(method, path, params={"follow": "false", "ticket": ticket}, headers=headers)
                if (asked.status_code, asked.content) != (bare.status_code, bare.content):
                    opened.add(f"{method} {template}")
    return opened


def test_a_ticket_opens_no_registered_route_but_the_event_stream(stream):
    routes = stream.client.app.routes
    assert opened_by_a_ticket(stream.client, stream.sid, stream.ticket, routes) == {STREAM}


def test_the_check_over_all_routes_notices_a_new_route_that_a_ticket_opens(stream):
    async def ordinary(ref: str, item: str):
        return {"ref": ref, "item": item}

    app = stream.client.app
    known = len(app.router.routes)
    app.add_api_route("/api/v1/sessions/{ref}/notes/{item}", ordinary, methods=["GET", "POST"])
    app.add_api_route("/api/v1/sessions/{ref}/second/events", apps.events, methods=["GET"])
    # Before the web shell's catch-all mount, where create_app registers its routes.
    added = app.router.routes[known:]
    app.router.routes[:] = added + app.router.routes[:known]
    assert opened_by_a_ticket(stream.client, stream.sid, stream.ticket, added) == {
        "GET /api/v1/sessions/{ref}/second/events"}


ELSEWHERE = [
    ("POST", "/api/v1/sessions/{sid}/approvals/events"),
    ("POST", "/api/v1/sessions/{sid}/review/events"),
    ("DELETE", "/api/v1/sessions/{sid}/review-comments/events"),
    ("POST", "/api/v1/sessions/{sid}/tool_calls/events"),
    ("GET", "/api/v1/sessions/events"),
    ("GET", "/api/v1/sessions/{sid}/none/events"),
    ("GET", "/api/v1/sessions/{sid}/none%2Fevents"),
    ("GET", "/api/v1/sessions/{sid}%2Fevents/events"),
    ("GET", "/api/v1/sessions/{sid}/events/"),
    ("GET", "/api/v1/sessions//events"),
    ("GET", "/api/v1/sessions//{sid}/events"),
    ("GET", "//api/v1/sessions/{sid}/events"),
    ("GET", "/api/admin/v1/sessions/{sid}/events"),
    ("GET", "/sessions/{sid}/events"),
    *((method, "/api/v1/sessions/{sid}/events") for method in ("HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")),
]


@pytest.mark.parametrize("valid", [True, False], ids=["valid", "made-up"])
def test_a_ticket_is_no_credential_for_another_address_or_method(stream, valid):
    ticket = stream.ticket if valid else "x"
    let_on = []
    for method, path in ELSEWHERE:
        url = f"http://127.0.0.1:{stream.m.cfg.port}{path.format(sid=stream.sid)}?ticket={ticket}"
        answer = stream.client.request(method, url)
        # An answer to HEAD has no body to read the reason from.
        if answer.status_code != 401 or (method != "HEAD" and answer.json()["detail"] != local_owner.REFUSED):
            let_on.append((method, path, answer.status_code))
    assert let_on == []


def test_a_percent_encoded_address_of_the_event_stream_is_the_event_stream(stream):
    answer = stream.client.get(f"/api/v1/sessions/{stream.sid}/%65vents?ticket={stream.ticket}&follow=false",
                               headers={"Origin": ORIGIN})
    assert answer.status_code == 200 and "run_finished" in answer.text


def test_under_a_path_prefix_a_ticket_still_opens_the_event_stream_only(stream):
    client = TestClient(stream.client.app, root_path="/prefix")  # the app's lifespan already runs in `stream`
    client.local_owner = False
    start = f"/prefix/api/v1/sessions/{stream.sid}"
    ask = {"params": {"ticket": stream.ticket, "follow": "false"}, "headers": {"Origin": ORIGIN}}
    assert client.get(f"{start}/events", **ask).status_code == 200
    other = client.post(f"{start}/tool_calls/events", **ask)
    assert other.status_code == 401 and other.json()["detail"] == local_owner.REFUSED


def test_the_event_stream_checks_the_ticket_that_let_the_request_on(stream):
    client, m, sid, ticket = stream.client, stream.m, stream.sid, stream.ticket
    first = get_stream(client, sid, ticket)
    assert first.status_code == 200 and "run_finished" in first.text
    # EventSource reconnects with the ticket it already used, and resumes after the last event it saw.
    last = m.db.sessions.events(sid)[-1]["seq"]
    again = get_stream(client, sid, ticket, **{"Last-Event-ID": str(last)})
    assert again.status_code == 200 and again.text == ": connected\n\n"

    m.db.conn.execute("UPDATE stream_tickets SET expires_at = ?", (time.time() - 1,))
    fresh = client.post(f"/api/v1/sessions/{sid}/events/ticket", headers=stream.headers).json()["ticket"]
    for case in ((sid, "x"), (sid, ticket), (stream.other_sid, fresh), (sid, fresh, OTHER)):
        refused = get_stream(client, *case)
        assert (refused.status_code, refused.json()["detail"]) == (401, BAD_TICKET), case
    assert get_stream(client, sid, fresh).status_code == 200


def test_a_ticket_still_opens_the_event_stream_after_a_restart(tmp_path):
    client, m = app_client(tmp_path, [Completion(content="finished")])
    with client:
        headers = {"Authorization": f"Bearer {pair(client)['token']}", "Origin": ORIGIN}
        sid = client.post("/api/v1/sessions", headers=headers, json={"prompt": "hello"}).json()["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        ticket = client.post(f"/api/v1/sessions/{sid}/events/ticket", headers=headers).json()["ticket"]
    client, _ = app_client(tmp_path, [])
    client.local_owner = False
    with client:
        answer = get_stream(client, sid, ticket)
        assert answer.status_code == 200 and "run_finished" in answer.text


def test_a_request_let_on_by_its_ticket_is_not_the_owner(stream, monkeypatch):
    seen = {}
    real = apps.visible_session

    def look(request, key, ref):
        seen["access"], seen["scope"] = request.state.access, owner_id(request)
        seen["audit"] = credential_audit.request_context(request, stream.m)
        for name, check in (("admin", lambda: require_admin(request, mgr)),
                            ("app", lambda: apps.auth(request, "sessions"))):
            try:
                seen[name] = check()
            except HarnessError as e:
                seen[name] = e.status
        return real(request, key, ref)

    monkeypatch.setattr(apps, "visible_session", look)
    # The stream's origin counts as the daemon's own here, so that no origin check refuses in the identity's place.
    stream.m.cfg.public_url = ORIGIN
    assert get_stream(stream.client, stream.sid, stream.ticket).status_code == 200
    access = seen["access"]
    assert (access.kind, access.user_id, access.is_owner, access.owns("owner")) == ("ticket", "", False, False)
    assert seen["scope"] != "owner"
    assert (seen["audit"].actor_id, seen["audit"].actor_kind) == ("unknown", "unknown")
    assert (seen["admin"], seen["app"]) == (403, 401)


def test_a_refused_request_with_a_ticket_is_not_recorded_as_the_owner(stream):
    stream.m.cfg.google_signin.enabled = True  # then a Web session's cookie without a tailnet login is refused
    before = stream.m.db.accounts.audit_page(100, None)["items"]
    refused = get_stream(stream.client, stream.sid, stream.ticket, Cookie=f"{SESSION_COOKIE}=x")
    assert refused.status_code == 403
    rows = [row for row in stream.m.db.accounts.audit_page(100, None)["items"] if row not in before]
    assert [(row["actor_id"], row["target_id"], row["outcome"]) for row in rows] == [("unknown", "", "denied")]
