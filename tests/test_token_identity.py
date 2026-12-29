"""A request that an App's, device's, inference or runner token lets on isn't the owner, and each route that takes such
a token still does."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.routing import Route

from harness import api, apps, credential_audit, local_owner
from harness.admin import ADMIN_PATHS, require_admin
from harness.config import RunnerConfig
from harness.manager import HarnessError
from harness.modules import admin_paths
from harness_modules.runners import service as runners
from request_limit import limit_requests
from test_phase6 import app_client

PUBLIC = "https://tower.example.ts.net"
RUNNER_TOKEN = "made-up-runner-token"
UNSCOPED = ("app without scopes", "device without scopes")


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A Server whose sessions never run and whose streams end at once, with a token of each kind that isn't the
    owner's. The client sends no local owner token by itself."""
    token_file = tmp_path / "runner.token"
    token_file.write_text(RUNNER_TOKEN, encoding="utf-8")
    monkeypatch.setattr("test_phase6.make_cfg", _with_runner(token_file))
    client, m = app_client(tmp_path, [])
    monkeypatch.setattr(m, "_spawn", lambda sid, **_: None)
    monkeypatch.setattr(apps, "_stream_active", lambda *_: False)
    monkeypatch.setattr(runners, "POLL_HOLD_SECONDS", 0.01)
    limit_requests(client.app)
    client.local_owner = False
    with client:
        def mint(kind: str, scopes: str) -> str:
            return m.db.main.credentials.create_api_key(kind, scopes, kind)[1]

        every = " ".join(apps.all_scopes(m.cfg))
        tokens = {"app": mint("app", every), "device": mint("device", every), "inference": mint("device", "inference"),
                  "app without scopes": mint("app", ""), "device without scopes": mint("device", ""),
                  "runner": RUNNER_TOKEN}
        yield SimpleNamespace(client=client, m=m, app=client.app, tokens=tokens, owner=mint("owner", "admin"))


def _with_runner(token_file):
    from test_daemon import make_cfg

    def cfg_with_runner(tmp_path):
        cfg = make_cfg(tmp_path)
        cfg.endpoint.enabled = True
        cfg.runners = {"mac": RunnerConfig(name="mac", token_file=str(token_file))}
        return cfg
    return cfg_with_runner


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def sample_body(route) -> dict:
    """A body with a value of the right type for each field the route requires."""
    field = getattr(route, "body_field", None)
    if field is None:
        return {}
    model = getattr(field, "type_", None) or field.field_info.annotation
    values = (("list", []), ("bool", True), ("int", 1), ("float", 1), ("dict", {}))
    return {info.alias or name: next((v for word, v in values if word in str(info.annotation).lower()), "hello")
            for name, info in getattr(model, "model_fields", {}).items() if info.is_required()}


def registered(server) -> list[tuple[str, str, Route]]:
    """Every method and route that a token may be let on to, the owner API's second names included."""
    second = ADMIN_PATHS | admin_paths(server.m.cfg)
    found = []
    for route in server.app.routes:
        if not isinstance(route, Route):
            continue
        for path in (route.path, *(["/api/admin/v1" + route.path] if route.path in second else [])):
            if path.startswith((*local_owner.API_PREFIXES, "/v1/", "/runners/")):
                found += [(method, path, route) for method in sorted((route.methods or set()) - {"HEAD"})]
    return found


def ask(server, method: str, path: str, route, token: str, extra: dict) -> tuple:
    """How the route answers: the status, and an error's text or the names in a reply. A route about a session gets a
    new one of the caller's, so that no answer depends on an earlier request."""
    client, sid = server.client, "none"
    if "{ref}" in path and path.startswith("/api/v1/"):
        made = client.post("/api/v1/sessions", headers=bearer(token), json={"prompt": "x"})
        if made.status_code == 201:
            sid = made.json()["id"]
            server.m.db.sessions.update_session(sid, status="done")
    url = re.sub(r"\{[^}]+\}", "none", path.replace("{ref}", sid).replace("/runners/{name}", "/runners/mac"))
    answer = client.request(method, url, params={"follow": "false"}, headers={**bearer(token), **extra},
                            json=None if method == "GET" else sample_body(route))
    try:
        reply = answer.json()
    except ValueError:
        return answer.status_code, ""
    said = reply.get("detail", sorted(reply)) if isinstance(reply, dict) else type(reply).__name__
    return answer.status_code, str(said).replace(sid, "<session>")


def test_every_route_answers_a_token_as_it_answers_the_same_token_from_the_owner(server):
    """The local owner token beside another token gives the request the owner's identity. An answer that differs without
    it comes from a route that goes by that identity, and which would be closed to the token alone."""
    as_owner = {local_owner.HEADER: server.m.local_owner_token}
    differ, taken = {}, {kind: set() for kind in server.tokens}
    for method, path, route in registered(server):
        for kind, token in server.tokens.items():
            if (kind == "runner") != path.startswith("/runners/") or (kind == "inference" and path[:4] == "/api"):
                continue
            alone, owner = (ask(server, method, path, route, token, extra) for extra in ({}, as_owner))
            if alone != owner:
                differ[f"{kind}: {method} {path}"] = (alone, owner)
            if alone[0] not in (401, 403):
                taken[kind].add(f"{method} {path}")
    assert differ == {}
    # Not empty talk: the tokens did reach the routes that are there for them.
    assert {"POST /api/v1/sessions", "GET /api/v1/sessions/{ref}", "GET /api/v1/sessions/{ref}/events",
            "DELETE /api/v1/sessions/{ref}", "GET /api/v1/me", "GET /v1/models"} <= taken["app"] & taken["device"]
    assert taken["inference"] == {f"{method} {path}" for method, path, _ in registered(server) if path[:4] == "/v1/"}
    assert taken["runner"] == {"POST /runners/{name}/poll", "POST /runners/{name}/results"}
    for kind in UNSCOPED:
        assert "GET /api/v1/auth/session" in taken[kind] and "GET /api/v1/sessions" not in taken[kind]


@pytest.fixture
def forgetful(server):
    """Routes that never look at the token, at each address where one lets a request on."""
    async def handler(request: Request):
        try:
            admin = require_admin(Request({**request.scope, "headers": []}), api.mgr) is None
        except HarnessError:
            admin = False
        access, audit = request.state.access, credential_audit.request_context(request, server.m)
        return {"identity": [access.kind, access.user_id, access.is_owner, access.owns("owner"), access.bundled],
                "scope is the owner's": api.owner_id(request) == "owner", "admin": admin,
                "audit": [audit.actor_id, audit.actor_kind]}

    known = len(server.app.router.routes)
    for path in ("/api/v1/forgetful", "/api/admin/v1/forgetful", "/v1/forgetful", "/runners/forgetful"):
        server.app.add_api_route(path, handler, methods=["GET"])
    server.app.router.routes[:] = server.app.router.routes[known:] + server.app.router.routes[:known]
    return server


NOBODY = {"identity": ["token", "", False, False, False], "scope is the owner's": False, "admin": False,
          "audit": ["unknown", "unknown"]}


def test_a_route_that_forgets_its_check_does_not_take_a_token_for_the_owner(forgetful):
    get, tokens = forgetful.client.get, forgetful.tokens
    for kind in ("app", "device", "inference", *UNSCOPED):
        for path in ("/api/v1/forgetful", "/api/admin/v1/forgetful"):
            assert get(path, headers=bearer(tokens[kind])).json() == NOBODY, (kind, path)
    # These routes check their keys and runner tokens themselves, so any value lets a request on to them.
    for path, headers in (("/v1/forgetful", bearer(tokens["inference"])), ("/v1/forgetful", {"x-api-key": "x"}),
                          ("/runners/forgetful", bearer(RUNNER_TOKEN))):
        assert get(path, headers=headers).json() == NOBODY, path


def test_the_owners_own_tokens_are_the_owner(forgetful):
    for headers in (bearer(forgetful.owner), {local_owner.HEADER: forgetful.m.local_owner_token}):
        for path in ("/api/v1/forgetful", "/api/admin/v1/forgetful", "/v1/forgetful", "/runners/forgetful"):
            answer = forgetful.client.get(path, headers=headers).json()
            assert answer["identity"] == ["owner", "owner", True, True, True], path


def test_a_token_has_no_role_in_the_sign_in_state_of_a_browser(server):
    for kind in ("app", "device", *UNSCOPED):
        answer = server.client.get("/api/v1/auth/session", headers=bearer(server.tokens[kind]))
        assert answer.status_code == 200
        assert (answer.json()["role"], answer.json()["signed_in"], answer.json()["csrf"]) == (None, False, None), kind
    assert server.client.get("/api/v1/auth/session", headers=bearer(server.owner)).json()["role"] == "owner"


def test_a_logout_with_a_token_ends_nothing_of_the_owners(server):
    server.m.cfg.public_url = PUBLIC
    server.m.stream_epoch["owner"] = 7
    before = server.m.db.accounts.audit_page(100, None)["items"]
    answer = server.client.post("/api/v1/auth/logout", headers={**bearer(server.tokens["app"]), "Origin": PUBLIC,
                                                                "Sec-Fetch-Site": "same-origin"})
    assert (answer.status_code, answer.json()) == (200, {"ok": True})
    assert server.m.stream_epoch == {"owner": 7}
    assert server.m.db.accounts.audit_page(100, None)["items"] == before
