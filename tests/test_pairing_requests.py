"""Zero-touch App pairing (#519): the daemon hands an App its token directly; the owner never sees one.

Synthetic data only: example origins, made-up catalog ids and verifiers generated here."""
from __future__ import annotations

import json
import re
import secrets
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from harness import cli
from harness import pairing_requests as pr
from harness.admin import PREFIX
import sdk.harness_client as sdk_module
from sdk.harness_client import Harness

from test_household import H, OWNER, household

ORIGIN = "https://shop.example"
OTHER = "https://other.example"
CATALOG_ID = "com.example.shopping-list"
BASE = PREFIX + "/pairing-requests"
SECRET_PREFIXES = ("ha-", "ho-", "hp-")


@pytest.fixture
def hh(tmp_path):
    client, m = household(tmp_path)
    with client:
        yield client, m


@pytest.fixture
def clock(monkeypatch):
    now = [1_900_000_000.0]
    monkeypatch.setattr(pr, "clock", lambda: now[0])
    return now


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, pr.challenge_of(verifier)


class Recorder:
    """Every owner-side response body in a flow, to prove none of them carries a secret."""

    def __init__(self, client):
        self.client, self.texts = client, []

    def owner(self, method: str, path: str, **kwargs):
        r = self.client.request(method, path, headers=H(OWNER), **kwargs)
        self.texts.append(r.text)
        return r


def _ask(client, origin="", scopes=("sessions",), name="Shopping list", headers=None, **extra):
    verifier, challenge = _pkce()
    headers = {**(headers or {}), **({"Origin": origin} if origin else {})}
    r = client.post("/api/v1/pair/requests", headers=headers, json={
        "name": name, **({"scopes": list(scopes)} if scopes is not None else {}), "code_challenge": challenge, **extra})
    return r, verifier


def _redeem(client, rid, verifier, origin=""):
    headers = {"Origin": origin} if origin else {}
    return client.post(f"/api/v1/pair/requests/{rid}/token", headers=headers, json={"code_verifier": verifier})


def _audit(client, action: str, **params) -> list[dict]:
    r = client.get(f"{PREFIX}/audit", params={"limit": 500, "action": action, **params}, headers=H(OWNER))
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _app_keys(m) -> list[dict]:
    return [k for k in m.db.listed_api_keys() if k["kind"] == "app"]


def _assert_no_secrets(texts, *secrets_seen):
    for text in texts:
        for prefix in SECRET_PREFIXES:
            assert prefix not in text, text
        for value in secrets_seen:
            assert value not in text


def test_owner_view_never_exposes_a_match_code_in_any_state(hh, monkeypatch):
    """`owner_view` and `app_view` are pure over a row, so one app and one request per (kind, origin) is enough."""
    client, m = hh
    monkeypatch.setattr(pr, "SOURCE_PENDING_CAP", 4)  # four requests from this one caller stay pending
    states = (pr.PENDING, pr.ARMED, pr.CLAIMED, pr.APPROVED, pr.DENIED, pr.REDEEMED, pr.EXPIRED)
    for kind in ("app", "hub"):
        for origin in ("", ORIGIN):
            asked, _ = _ask(client, origin, kind=kind, scopes=None if kind == "hub" else ("sessions",))
            assert asked.status_code == 201, asked.text
            for state in states:
                row = m.db.main.credentials.get_pairing_request(asked.json()["id"])
                row["state"] = state
                owner = pr.owner_view(row, m.cfg)
                where = (kind, origin, state)
                assert owner["match_code"] == "", where
                assert (owner["kind"], owner["state"], owner["origin"], owner["browser"]) == (
                    kind, state, origin, bool(origin)), where
                assert "challenge_hash" not in owner and "source" not in owner, where
                expected_code = asked.json()["match_code"] if state in (pr.PENDING, pr.CLAIMED) else ""
                assert pr.app_view(row)["match_code"] == expected_code, where


# Two paths allocate a match code: a request an App or Hub makes, and a claim on an owner-armed slot.
@pytest.mark.parametrize("first_flow", ["app", "browser_slot"])
@pytest.mark.parametrize("second_flow", ["hub", "native_slot"])
def test_open_pairing_requests_redraw_duplicate_match_codes(hh, monkeypatch, first_flow, second_flow):
    client, m = hh
    codes = iter(["123456", "123456", "654321"])
    monkeypatch.setattr(pr, "_match_code", lambda: next(codes))

    def allocate(flow):
        if flow in ("app", "hub"):
            return _ask(client, kind=flow, scopes=None if flow == "hub" else ("sessions",))[0]
        origin = ORIGIN if flow == "browser_slot" else ""
        rid = client.post(BASE, headers=H(OWNER), json={
            "catalog_app_id": CATALOG_ID, "origin": origin}).json()["id"]
        return client.post(f"/api/v1/pair/requests/{rid}/claim", headers={"Origin": origin} if origin else {},
                           json={"code_challenge": _pkce()[1]})

    first, second = allocate(first_flow), allocate(second_flow)
    assert first.status_code in (200, 201), first.text
    assert second.status_code in (200, 201), second.text
    assert first.json()["match_code"] == "123456"
    assert second.json()["match_code"] == "654321"
    for response in (first, second):
        assert m.db.main.credentials.get_pairing_request(response.json()["id"])["match_code"] == response.json()["match_code"]
    assert {row["match_code"] for row in client.get(BASE, headers=H(OWNER)).json()} == {""}


def test_match_code_uniqueness_includes_requests_outside_the_owner_list(hh, clock, monkeypatch):
    client, m = hh
    codes = iter(["123456", "123456", "654321"])
    monkeypatch.setattr(pr, "_match_code", lambda: next(codes))
    first, _ = _ask(client)
    row = m.db.main.credentials.get_pairing_request(first.json()["id"])
    clock[0] += 1
    # The owner's newest-100 list is a projection, not the set of codes that must stay unique.
    for i in range(100):
        m.db.main.credentials.insert_pairing_request({**row, "id": f"pr-finished-{i}", "state": pr.DENIED,
                                                     "source": "", "created_at": clock[0], "finished_at": clock[0]})
    assert first.json()["id"] not in {r["id"] for r in m.db.main.credentials.list_pairing_requests()}
    second, _ = _ask(client)
    assert second.status_code == 201 and second.json()["match_code"] == "654321"


def test_look_alike_request_cannot_be_approved_with_the_real_apps_code(hh, monkeypatch):
    client, m = hh
    codes = iter(["123456", "654321"])
    monkeypatch.setattr(pr, "_match_code", lambda: next(codes))
    real, verifier = _ask(client, ORIGIN, catalog_app_id=CATALOG_ID)
    fake, attacker_verifier = _ask(client, ORIGIN, catalog_app_id=CATALOG_ID)
    assert real.status_code == fake.status_code == 201
    rid, fake_id = real.json()["id"], fake.json()["id"]
    rec = Recorder(client)
    listed = rec.owner("GET", BASE).json()
    assert len(listed) == 2 and {r["match_code"] for r in listed} == {""}
    assert len({(r["name"], r["origin"], r["catalog_app_id"]) for r in listed}) == 1
    assert rec.owner("POST", f"{BASE}/{fake_id}/approve",
                     json={"match": real.json()["match_code"]}).status_code == 400
    assert _redeem(client, fake_id, attacker_verifier, ORIGIN).status_code == 409
    assert _app_keys(m) == []
    assert rec.owner("POST", f"{BASE}/{fake_id}/deny").status_code == 200
    assert rec.owner("POST", f"{BASE}/{rid}/approve", json={"match": real.json()["match_code"]}).status_code == 200
    assert _redeem(client, rid, verifier, ORIGIN).status_code == 201
    assert _redeem(client, fake_id, attacker_verifier, ORIGIN).status_code == 403
    assert len(_app_keys(m)) == 1
    _assert_no_secrets(rec.texts, real.json()["match_code"], fake.json()["match_code"])


def test_hijacked_native_slot_hides_the_attackers_code_and_can_be_withdrawn(hh):
    client, m = hh
    rec = Recorder(client)
    rid = rec.owner("POST", BASE, json={"catalog_app_id": CATALOG_ID}).json()["id"]
    attacker_verifier, attacker_challenge = _pkce()
    claimed = client.post(f"/api/v1/pair/requests/{rid}/claim", json={"code_challenge": attacker_challenge})
    assert claimed.status_code == 200 and claimed.json()["match_code"]
    # The intended App shows an error instead of a code: the owner must withdraw, never copy the attacker's code.
    real_claim = client.post(f"/api/v1/pair/requests/{rid}/claim", json={"code_challenge": _pkce()[1]})
    assert real_claim.status_code == 409
    listed = next(r for r in rec.owner("GET", BASE).json() if r["id"] == rid)
    assert listed["state"] == "claimed" and listed["match_code"] == ""
    assert rec.owner("POST", f"{BASE}/{rid}/confirm", json={"match": ""}).status_code == 400
    assert _redeem(client, rid, attacker_verifier).status_code == 409
    withdrawn = rec.owner("POST", f"{BASE}/{rid}/deny")
    assert withdrawn.status_code == 200 and withdrawn.json()["state"] == "denied"
    assert _redeem(client, rid, attacker_verifier).status_code == 403
    assert _app_keys(m) == []
    _assert_no_secrets(rec.texts, claimed.json()["match_code"], attacker_verifier)


def test_browser_request_approve_and_redeem_once(hh):
    client, m = hh
    rec = Recorder(client)
    asked, verifier = _ask(client, ORIGIN, catalog_app_id=CATALOG_ID)
    assert asked.status_code == 201, asked.text
    assert asked.headers["cache-control"] == "no-store"
    req = asked.json()
    assert req["state"] == "pending" and req["browser"] is True and re.fullmatch(r"\d{6}", req["match_code"])
    assert set(req) == {"id", "state", "match_code", "expires_at", "browser"}
    rid = req["id"]

    listed = next(r for r in rec.owner("GET", BASE).json() if r["id"] == rid)
    assert listed["origin"] == ORIGIN and listed["match_code"] == "" and listed["needs"] == "approve"
    assert listed["scopes"] == ["sessions"] and listed["catalog_app_id"] == CATALOG_ID and listed["elevated"] == []
    assert listed["disclosures"] == [{"scope": "sessions", "tier": "standard", "text": pr.DISCLOSURES["sessions"]}]

    # Before approval the verifier's holder hears "pending"; nothing is minted.
    pending = _redeem(client, rid, verifier, ORIGIN)
    assert pending.status_code == 409 and pending.json()["error"]["code"] == "pairing_pending"
    assert rec.owner("POST", f"{BASE}/{rid}/approve", json={}).status_code == 422
    assert rec.owner("POST", f"{BASE}/{rid}/approve", json={"match": "000000" if req["match_code"] != "000000"
                                                            else "111111"}).status_code == 400
    approved = rec.owner("POST", f"{BASE}/{rid}/approve", json={"match": req["match_code"]})
    assert approved.status_code == 200 and approved.json()["state"] == "approved"
    assert approved.json()["needs"] == "redeem" and approved.json()["match_code"] == ""
    assert _app_keys(m) == []  # approval is a state change only
    columns = {r["name"] for r in m.db.main.conn.execute("PRAGMA table_info(pairing_requests)")}
    assert not columns & {"token", "verifier", "code_verifier", "secret"}  # the table holds no secret

    assert _redeem(client, rid, _pkce()[0], ORIGIN).status_code == 400          # wrong verifier
    assert _redeem(client, rid, "short", ORIGIN).status_code == 400              # not a verifier at all
    assert _redeem(client, rid, verifier, OTHER).status_code == 403              # wrong origin (CORS refuses it)
    assert _redeem(client, rid, verifier).status_code == 403                     # no origin: not the browser App
    assert _app_keys(m) == []

    paired = _redeem(client, rid, verifier, ORIGIN)
    assert paired.status_code == 201, paired.text
    assert paired.headers["cache-control"] == "no-store"
    token, app = paired.json()["token"], paired.json()["app"]
    assert token.startswith("ha-") and app["origins"] == [ORIGIN] and app["catalog_app_id"] == CATALOG_ID
    assert app["scopes"] == "sessions" and app["kind"] == "app" and "key" not in app and "hash" not in app
    assert client.get("/api/v1/sessions", headers={"Authorization": f"Bearer {token}", "Origin": ORIGIN}
                      ).status_code == 200
    assert _redeem(client, rid, verifier, ORIGIN).status_code != 201             # exactly once
    assert len(_app_keys(m)) == 1

    done = next(r for r in rec.owner("GET", BASE).json() if r["id"] == rid)
    assert done["state"] == "redeemed" and done["key_id"] == app["id"]
    audit = rec.owner("GET", f"{PREFIX}/audit?limit=500")
    rows = [r for r in audit.json()["items"] if r["action"].startswith("pairing_request.")]
    assert {r["action"] for r in rows} >= {"pairing_request.create", "pairing_request.approve",
                                           "pairing_request.redeem"}
    redeem = next(r for r in rows if r["action"] == "pairing_request.redeem" and r["outcome"] == "ok")
    assert redeem["actor_kind"] == "app" and redeem["key_id"] == app["id"] and redeem["source"] == "app_api"
    assert redeem["metadata"] == {"key_id": app["id"], "request_id": rid, "kind": "app", "scopes": ["sessions"],
                                  "catalog_app_id": CATALOG_ID, "browser": True}
    reasons = {r["metadata"].get("reason") for r in rows if r["outcome"] == "denied"}
    assert {"match_mismatch", "invalid_verifier", "origin_mismatch"} <= reasons
    _assert_no_secrets(rec.texts, token, verifier, req["match_code"])
    stored = m.db.main.credentials.get_pairing_request(rid)
    assert verifier not in json.dumps(stored) and pr.challenge_of(verifier) not in json.dumps(stored)


def test_native_request_needs_the_match_code_and_never_redeems_from_a_browser(hh):
    client, _ = hh
    asked, verifier = _ask(client)
    req = asked.json()
    assert asked.status_code == 201 and req["browser"] is False
    rid = req["id"]
    wrong = "123456" if req["match_code"] != "123456" else "654321"
    assert client.post(f"{BASE}/{rid}/approve", json={"match": wrong}, headers=H(OWNER)).status_code == 400
    assert client.post(f"{BASE}/{rid}/approve", json={"match": ""}, headers=H(OWNER)).status_code == 400
    assert _redeem(client, rid, verifier).status_code == 409
    spaced = f"{req['match_code'][:3]} {req['match_code'][3:]}"  # the owner may type it as the App groups it
    assert client.post(f"{BASE}/{rid}/approve", json={"match": spaced}, headers=H(OWNER)).status_code == 200
    assert _redeem(client, rid, verifier, ORIGIN).status_code == 403  # a web page can't take a native App's token
    paired = _redeem(client, rid, verifier)
    assert paired.status_code == 201 and paired.json()["app"]["origins"] == []
    assert _redeem(client, rid, verifier).status_code == 400


def test_denied_request_mints_nothing(hh):
    client, m = hh
    asked, verifier = _ask(client, ORIGIN)
    rid = asked.json()["id"]
    denied = client.post(f"{BASE}/{rid}/deny", headers=H(OWNER))
    assert denied.status_code == 200 and denied.json()["state"] == "denied"
    assert client.post(f"{BASE}/{rid}/deny", headers=H(OWNER)).status_code == 409
    assert client.post(f"{BASE}/{rid}/approve", json={"match": asked.json()["match_code"]},
                       headers=H(OWNER)).status_code == 409
    refused = _redeem(client, rid, verifier, ORIGIN)
    assert refused.status_code == 403 and "denied" in refused.json()["detail"]
    assert refused.headers["access-control-allow-origin"] == ORIGIN  # the browser App can read why
    assert client.post(f"{BASE}/pr-nope/deny", headers=H(OWNER)).status_code == 404
    assert _redeem(client, "pr-nope", verifier).status_code == 404
    assert _app_keys(m) == []
    assert _audit(client, "pairing_request.deny", outcome="ok")[0]["metadata"] == {"request_id": rid}


def test_unapproved_and_unredeemed_requests_expire(hh, clock):
    client, m = hh
    late, _ = _ask(client)
    clock[0] += pr.APPROVE_TTL_SECONDS + 1
    rid = late.json()["id"]
    assert next(r for r in client.get(BASE, headers=H(OWNER)).json() if r["id"] == rid)["state"] == "expired"
    assert client.post(f"{BASE}/{rid}/approve", json={"match": late.json()["match_code"]},
                       headers=H(OWNER)).status_code == 409

    asked, verifier = _ask(client)
    rid2 = asked.json()["id"]
    clock[0] += pr.APPROVE_TTL_SECONDS - 5  # approved just in time
    assert client.post(f"{BASE}/{rid2}/approve", json={"match": asked.json()["match_code"]},
                       headers=H(OWNER)).status_code == 200
    clock[0] += pr.REDEEM_TTL_SECONDS + 1
    gone = _redeem(client, rid2, verifier)
    assert gone.status_code == 400 and "expired" in gone.json()["detail"]
    browser, browser_verifier = _ask(client, ORIGIN)
    clock[0] += pr.APPROVE_TTL_SECONDS + 1
    late_browser = _redeem(client, browser.json()["id"], browser_verifier, ORIGIN)
    assert late_browser.status_code == 400 and late_browser.headers["access-control-allow-origin"] == ORIGIN
    assert _app_keys(m) == []
    expired = _audit(client, "pairing_request.expire")
    assert {r["target_id"] for r in expired} == {rid, rid2, browser.json()["id"]}
    assert all(r["actor_kind"] == "system" and r["outcome"] == "ok" for r in expired)


def test_elevated_scopes_need_a_separate_acknowledgement_and_admin_is_refused(hh):
    client, _ = hh
    for scope in ("sessions:all", "approvals", "remote_control"):
        asked, _ = _ask(client, scopes=("sessions", scope))
        assert asked.status_code == 201, (scope, asked.text)
        rid, match = asked.json()["id"], asked.json()["match_code"]
        row = next(r for r in client.get(BASE, headers=H(OWNER)).json() if r["id"] == rid)
        assert row["elevated"] == [scope]
        assert next(d for d in row["disclosures"] if d["scope"] == scope)["tier"] == "elevated"
        no_ack = client.post(f"{BASE}/{rid}/approve", json={"match": match}, headers=H(OWNER))
        assert no_ack.status_code == 400 and "acknowledge" in no_ack.json()["detail"]
        ok = client.post(f"{BASE}/{rid}/approve", json={"match": match, "acknowledge_elevated": True},
                         headers=H(OWNER))
        assert ok.status_code == 200
        client.post(f"{BASE}/{rid}/deny", headers=H(OWNER))  # keep under the pending cap
    assert _audit(client, "pairing_request.approve", outcome="ok")[0]["metadata"]["acknowledged"] is True
    refused, _ = _ask(client, scopes=("admin",))
    assert refused.status_code == 400 and "owner scope" in refused.json()["detail"]
    assert _ask(client, scopes=("bogus",))[0].status_code == 400
    assert _ask(client, scopes=())[0].status_code == 400
    assert _ask(client, code_challenge_method="plain")[0].status_code == 400
    bad = client.post("/api/v1/pair/requests", json={"name": "x", "code_challenge": "too-short"})
    assert bad.status_code == 400
    assert client.post(BASE, json={"catalog_app_id": CATALOG_ID, "scopes": ["approvals"]},
                       headers=H(OWNER)).status_code == 400
    assert client.post(BASE, json={"catalog_app_id": CATALOG_ID, "scopes": ["admin"]},
                       headers=H(OWNER)).status_code == 400
    assert _audit(client, "pairing_request.create", outcome="denied")


def test_hub_armed_browser_slot(hh):
    client, m = hh
    rec = Recorder(client)
    armed = rec.owner("POST", BASE, json={"catalog_app_id": CATALOG_ID, "scopes": ["sessions"], "origin": ORIGIN})
    assert armed.status_code == 201, armed.text
    slot = armed.json()
    assert slot["state"] == "armed" and slot["needs"] == "claim" and slot["name"] == CATALOG_ID
    assert slot["armed"] is True and slot["match_code"] == ""
    rid = slot["id"]
    verifier, challenge = _pkce()
    assert client.post(f"/api/v1/pair/requests/{rid}/token", headers={"Origin": ORIGIN},
                       json={"code_verifier": verifier}).status_code == 400  # nothing claimed it yet
    assert client.post(f"/api/v1/pair/requests/{rid}/claim", json={"code_challenge": challenge}).status_code == 403
    claimed = client.post(f"/api/v1/pair/requests/{rid}/claim", headers={"Origin": ORIGIN},
                          json={"code_challenge": challenge})
    assert claimed.status_code == 200 and claimed.json()["state"] == "claimed"
    match = claimed.json()["match_code"]
    assert re.fullmatch(r"\d{6}", match)
    assert _redeem(client, rid, verifier, ORIGIN).status_code == 409
    assert rec.owner("POST", f"{BASE}/{rid}/confirm", json={"match": match}).status_code == 200
    assert _redeem(client, rid, verifier).status_code == 403
    assert _redeem(client, rid, verifier, OTHER).status_code == 403
    assert client.post(f"/api/v1/pair/requests/{rid}/claim", headers={"Origin": ORIGIN},
                       json={"code_challenge": _pkce()[1]}).status_code == 409   # claimed once
    paired = _redeem(client, rid, verifier, ORIGIN)
    assert paired.status_code == 201 and paired.json()["app"]["catalog_app_id"] == CATALOG_ID
    assert _redeem(client, rid, verifier, ORIGIN).status_code != 201
    assert len(_app_keys(m)) == 1
    rec.owner("GET", BASE)
    _assert_no_secrets(rec.texts, paired.json()["token"], verifier)
    create = _audit(client, "pairing_request.create", outcome="ok")[0]
    assert create["actor_kind"] == "owner" and create["metadata"]["armed"] is True


def test_native_caller_forging_browser_origin_cannot_redeem_without_typed_confirmation(hh):
    client, m = hh
    rid = client.post(BASE, headers=H(OWNER), json={
        "catalog_app_id": CATALOG_ID, "origin": ORIGIN, "scopes": ["sessions", "approvals"],
        "acknowledge_elevated": True}).json()["id"]
    verifier, challenge = _pkce()
    client.local_owner = False  # an unauthenticated native HTTP client supplies the browser's Origin
    claimed = client.post(f"/api/v1/pair/requests/{rid}/claim", headers={"Origin": ORIGIN},
                          json={"code_challenge": challenge})
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["state"] == "claimed" and claimed.json()["browser"] is True
    match = claimed.json()["match_code"]
    assert re.fullmatch(r"\d{6}", match)
    assert _redeem(client, rid, verifier, ORIGIN).json()["error"]["code"] == "pairing_pending"
    assert _app_keys(m) == []
    wrong = "123456" if match != "123456" else "654321"
    for given in ("", wrong):
        refused = client.post(f"{BASE}/{rid}/confirm", headers=H(OWNER), json={"match": given})
        assert refused.status_code == 400 and refused.json()["error"]["code"] == "match_mismatch"
        assert _redeem(client, rid, verifier, ORIGIN).status_code == 409
        assert _app_keys(m) == []
    assert client.post(f"{BASE}/{rid}/confirm", json={"match": match}).status_code == 401
    assert client.post(f"{BASE}/{rid}/confirm", headers=H(OWNER), json={"match": match}).status_code == 200
    assert _redeem(client, rid, verifier).status_code == 403
    assert _redeem(client, rid, verifier, OTHER).status_code == 403
    assert _app_keys(m) == []
    paired = _redeem(client, rid, verifier, ORIGIN)
    assert paired.status_code == 201 and paired.json()["app"]["scopes"] == "sessions approvals"
    assert len(_app_keys(m)) == 1
    assert len(_audit(client, "pairing_request.approve", outcome="denied")) == 2


def test_hub_armed_native_slot_waits_for_the_owner_to_confirm(hh):
    client, _ = hh
    rec = Recorder(client)
    rid = rec.owner("POST", BASE, json={"catalog_app_id": CATALOG_ID, "scopes": ["sessions", "approvals"],
                                        "acknowledge_elevated": True}).json()["id"]
    verifier, challenge = _pkce()
    assert client.post(f"/api/v1/pair/requests/{rid}/claim", headers={"Origin": ORIGIN},
                       json={"code_challenge": challenge}).status_code == 403  # a web page can't claim a native slot
    claimed = client.post(f"/api/v1/pair/requests/{rid}/claim", json={"code_challenge": challenge})
    assert claimed.status_code == 200 and claimed.json()["state"] == "claimed"
    match = claimed.json()["match_code"]
    assert re.fullmatch(r"\d{6}", match)
    listed = next(r for r in rec.owner("GET", BASE).json() if r["id"] == rid)
    assert listed["needs"] == "confirm" and listed["match_code"] == ""
    assert _redeem(client, rid, verifier).status_code == 409  # no token before the confirm
    assert rec.owner("POST", f"{BASE}/{rid}/approve", json={"match": match}).status_code == 409
    wrong = "123456" if match != "123456" else "654321"
    assert rec.owner("POST", f"{BASE}/{rid}/confirm", json={"match": wrong}).status_code == 400
    assert _redeem(client, rid, verifier).status_code == 409
    confirmed = rec.owner("POST", f"{BASE}/{rid}/confirm", json={"match": match})
    assert confirmed.status_code == 200 and confirmed.json()["state"] == "approved"
    paired = _redeem(client, rid, verifier)
    assert paired.status_code == 201 and paired.json()["app"]["scopes"] == "sessions approvals"
    assert _redeem(client, rid, verifier).status_code == 400
    _assert_no_secrets(rec.texts, paired.json()["token"], verifier, match)
    assert _audit(client, "pairing_request.approve", outcome="ok")[0]["metadata"]["confirmed"] is True


def test_concurrent_redeems_mint_one_key(hh):
    client, m = hh
    asked, verifier = _ask(client)
    rid = asked.json()["id"]
    client.post(f"{BASE}/{rid}/approve", json={"match": asked.json()["match_code"]}, headers=H(OWNER))
    results = []
    threads = [threading.Thread(target=lambda: results.append(_redeem(client, rid, verifier).status_code))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [201, 400, 400, 400]
    assert len(_app_keys(m)) == 1


def test_cap_and_rate_limit_per_caller(hh, clock):
    client, _ = hh
    for _ in range(pr.SOURCE_PENDING_CAP):
        assert _ask(client, ORIGIN)[0].status_code == 201
    capped = _ask(client, ORIGIN)[0]
    assert capped.status_code == 429 and capped.json()["error"]["code"] == "too_many_pending"
    # Another caller is unaffected: a local caller claiming the browser App's Origin spent none of the real
    # App's allowance, reached over the tailnet.
    for _ in range(pr.SOURCE_PENDING_CAP):
        assert _ask(client, ORIGIN, headers=H(OWNER))[0].status_code == 201
    assert _ask(client, ORIGIN, headers=H(OWNER))[0].status_code == 429
    for row in client.get(BASE, headers=H(OWNER)).json():
        client.post(f"{BASE}/{row['id']}/deny", headers=H(OWNER))
    for _ in range(pr.SOURCE_RATE[0] - pr.SOURCE_PENDING_CAP):
        rid = _ask(client, ORIGIN)[0].json()["id"]
        client.post(f"{BASE}/{rid}/deny", headers=H(OWNER))
    limited = _ask(client, ORIGIN)[0]
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
    clock[0] += pr.SOURCE_RATE[1] + 1
    assert _ask(client, ORIGIN)[0].status_code == 201
    reasons = {r["metadata"]["reason"] for r in _audit(client, "pairing_request.create", outcome="denied")}
    assert reasons == {"too_many_pending", "rate_limited"}


def test_a_caller_varying_its_origin_stays_under_its_own_cap(hh, clock):
    """The Origin header is the caller's to choose, so inventing origins earns no more requests (#553 review)."""
    client, _ = hh
    for i in range(pr.SOURCE_PENDING_CAP):
        assert _ask(client, f"https://app{i}.example")[0].status_code == 201
    for origin in ("https://fresh.example", ""):
        capped = _ask(client, origin)[0]
        assert capped.status_code == 429 and capped.json()["error"]["code"] == "too_many_pending"
    for row in client.get(BASE, headers=H(OWNER)).json():
        client.post(f"{BASE}/{row['id']}/deny", headers=H(OWNER))
    for i in range(pr.SOURCE_RATE[0] - pr.SOURCE_PENDING_CAP):
        rid = _ask(client, f"https://more{i}.example")[0].json()["id"]
        client.post(f"{BASE}/{rid}/deny", headers=H(OWNER))
    limited = _ask(client, "https://yet-another.example")[0]
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
    assert _ask(client, ORIGIN, headers=H(OWNER))[0].status_code == 201  # the queue is still open to others


def test_an_app_on_this_machine_pairs_without_the_local_owner_token(hh):
    client, _ = hh
    client.local_owner = False
    try:
        assert client.get("/api/v1/sessions").status_code == 401  # it is not the owner
        assert client.post("/api/v1/pair/requests/pr-x/other").status_code == 401  # only the three pairing routes
        assert client.post("/api/v1/pair/requests/pr-x/token/more").status_code == 401
        asked, verifier = _ask(client)
        assert asked.status_code == 201
        rid = asked.json()["id"]
        client.post(f"{BASE}/{rid}/approve", json={"match": asked.json()["match_code"]}, headers=H(OWNER))
        assert _redeem(client, rid, verifier).status_code == 201
    finally:
        client.local_owner = True


def test_cli_rows_call_the_owner_routes_and_print_no_secret(hh, monkeypatch, capsys, tmp_path):
    client, _ = hh
    asked, verifier = _ask(client, ORIGIN)
    rid, match = asked.json()["id"], asked.json()["match_code"]
    slot = client.post(BASE, json={"catalog_app_id": CATALOG_ID}, headers=H(OWNER)).json()["id"]
    native_verifier, challenge = _pkce()
    claimed = client.post(f"/api/v1/pair/requests/{slot}/claim", json={"code_challenge": challenge}).json()
    hub, _ = _ask(client, kind="hub", scopes=None)
    assert hub.status_code == 201, hub.text

    def api(method, path, **kwargs):
        r = client.request(method, PREFIX + path, headers=H(OWNER), **kwargs)
        assert r.status_code < 400, r.text
        return r.json()
    home = tmp_path / ".agent-harness"
    monkeypatch.setattr(cli, "HARNESS_HOME", home)
    monkeypatch.setattr(cli, "DEFAULT_CONFIG", home / "client" / "config.json")
    monkeypatch.delenv("HARNESS_URL", raising=False)
    monkeypatch.delenv("HARNESS_TOKEN", raising=False)
    monkeypatch.setattr(cli, "api", api)
    out = []
    err = []
    for argv in (["pairing-requests", "list"], ["pairing-requests", "approve", rid, "--match", match],
                 ["pairing-requests", "arm", CATALOG_ID, "--scopes", "sessions", "--origin", ORIGIN]):
        monkeypatch.setattr("sys.argv", ["harness", *argv])
        assert cli.main() == 0
        captured = capsys.readouterr()
        out.append(captured.out)
        err.append(captured.err)
    listed = {r["id"]: r for r in json.loads(out[0])}
    assert listed[rid]["state"] == "pending" and listed[slot]["state"] == "claimed"
    assert listed[hub.json()["id"]]["kind"] == "hub" and {r["match_code"] for r in listed.values()} == {""}
    assert '"approved"' in out[1] and '"armed"' in out[2]
    assert "from the App" in err[0] and "no code or an error, deny" in err[0]
    assert "slot was already claimed, run harness pairing-requests list" in err[0]
    assert "redeemed, revoke its key_id with harness keys revoke <key_id>" in err[0]
    assert "approved or claimed, deny it with harness pairing-requests deny <id>" in err[0]
    assert "Browser and native claims both need harness pairing-requests confirm" in err[0]
    assert _redeem(client, rid, verifier, ORIGIN).status_code == 201
    slot = json.loads(out[2])["id"]
    monkeypatch.setattr("sys.argv", ["harness", "pairing-requests", "deny", slot])
    assert cli.main() == 0
    out.append(capsys.readouterr().out)
    _assert_no_secrets(out + err, verifier, native_verifier, match, claimed["match_code"], hub.json()["match_code"])


def test_sdk_requests_and_redeems_against_the_daemon(hh, monkeypatch):
    client, _ = hh

    class Bridge:
        """httpx.Client for the SDK's one-shot pairing calls, served by the test daemon."""
        def __init__(self, base_url, timeout, headers):
            self.headers = headers

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def post(self, path, json):
            return client.post(path, json=json, headers=self.headers)

        def get(self, path):
            return client.get(path, headers=self.headers)

    real = httpx.Client
    monkeypatch.setattr(sdk_module.httpx, "Client", Bridge)
    pending = Harness.request_pairing("http://testserver", "SDK app", scopes=["sessions"], origin=ORIGIN,
                                      catalog_app_id=CATALOG_ID)
    assert pending.code_verifier not in repr(pending) and re.fullmatch(r"\d{6}", pending.match_code)
    with pytest.raises(sdk_module.HarnessError) as waiting:
        Harness.redeem_pairing(pending, wait=0)
    assert waiting.value.code == "pairing_pending"
    client.post(f"{BASE}/{pending.id}/approve", json={"match": pending.match_code}, headers=H(OWNER))
    monkeypatch.setattr(sdk_module.httpx, "Client", lambda base_url, timeout, headers: real(
        base_url=base_url, timeout=timeout, headers=headers, transport=httpx.MockTransport(lambda r: httpx.Response(
            200))) if "Authorization" in headers else Bridge(base_url, timeout, headers))
    harness = Harness.redeem_pairing(pending)
    try:
        assert harness.token.startswith("ha-") and harness.origin == ORIGIN
        assert harness.paired_app["catalog_app_id"] == CATALOG_ID and "token" not in harness.paired_app
    finally:
        harness.close()

    monkeypatch.setattr(sdk_module.httpx, "Client", Bridge)
    slot = client.post(BASE, json={"catalog_app_id": CATALOG_ID}, headers=H(OWNER)).json()["id"]
    claimed = Harness.claim_pairing("http://testserver", slot)
    assert claimed.state == "claimed" and claimed.match_code
    client.post(f"{BASE}/{slot}/confirm", json={"match": claimed.match_code}, headers=H(OWNER))
    monkeypatch.setattr(sdk_module.httpx, "Client", lambda base_url, timeout, headers: real(
        base_url=base_url, timeout=timeout, headers=headers) if "Authorization" in headers
        else Bridge(base_url, timeout, headers))
    native = Harness.redeem_pairing(claimed)
    try:
        assert native.token.startswith("ha-") and native.paired_app["origins"] == []
    finally:
        native.close()


@pytest.mark.parametrize("escape", ["\\ud800", "\\udc00", "12\\ud83d", "\\udfff34"])
def test_approve_and_confirm_refuse_an_unpaired_surrogate_like_any_wrong_code(hh, escape):
    """A JSON body whose match holds an unpaired surrogate escape gets a validation 422, as any malformed body does,
    and decides nothing."""
    client, m = hh
    asked, _ = _ask(client)
    rid = asked.json()["id"]
    body = ('{"match": "%s"}' % escape).encode("ascii")
    headers = {**H(OWNER), "Content-Type": "application/json"}
    approve = client.post(f"{BASE}/{rid}/approve", content=body, headers=headers)
    assert approve.status_code == 422, approve.text
    assert [e["loc"] for e in approve.json()["detail"]] == [["body", "match"]]
    slot = client.post(BASE, json={"catalog_app_id": CATALOG_ID}, headers=H(OWNER)).json()["id"]
    assert client.post(f"/api/v1/pair/requests/{slot}/claim", json={"code_challenge": _pkce()[1]}).status_code == 200
    confirm = client.post(f"{BASE}/{slot}/confirm", content=body, headers=headers)
    assert confirm.status_code == 422, confirm.text
    assert [e["loc"] for e in confirm.json()["detail"]] == [["body", "match"]]
    rows = {r["id"]: r for r in client.get(BASE, headers=H(OWNER)).json()}
    assert rows[rid]["state"] == "pending" and rows[slot]["state"] == "claimed"
    assert _app_keys(m) == []


def _loose(client):
    """The same app, answering a server error with a 500 instead of raising it into the test."""
    from fastapi.testclient import TestClient
    return TestClient(client.app, raise_server_exceptions=False)


JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("path,body", [
    ("/sessions", b'{"prompt": "check", "skills": "\\ud800"}'),
    ("/api/v1/pair/requests", b'{"name": "\\ud800", "code_challenge": "c"}'),
])
def test_an_unpaired_surrogate_in_rejected_input_gets_a_422_not_a_500(hh, path, body):
    """The rejected input is echoed back in the 422; one UTF-8 cannot encode is escaped instead of failing."""
    client, _ = hh
    r = _loose(client).post(path, content=body, headers={**H(OWNER), **JSON})
    assert r.status_code == 422, r.text
    assert r.content.isascii() and "\\ud800" in r.text
    assert [e["input"] for e in r.json()["detail"]] == ["\ud800"]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999", '["\\ud800", NaN]'])
@pytest.mark.parametrize("path,template", [
    (f"{BASE}/pr-x/approve", '{"match": %s}'),
    (f"{BASE}/pr-x/confirm", '{"match": %s}'),
    ("/api/v1/pair/requests", '{"name": %s, "code_challenge": "c"}'),
])
def test_a_non_finite_number_in_rejected_input_gets_a_422_not_a_500(hh, path, template, value):
    """A JSON body may spell a number no float holds (NaN, Infinity, 1e999); the 422 echoes it back as text."""
    import json as json_mod
    client, _ = hh
    r = _loose(client).post(path, content=(template % value).encode("ascii"), headers={**H(OWNER), **JSON})
    assert r.status_code == 422, r.text
    assert r.content.isascii() and r.headers["content-type"] == "application/json"

    def strict(constant):
        raise AssertionError(f"the 422 holds a bare {constant}")
    detail = json_mod.loads(r.content, parse_constant=strict)["detail"]
    field = template.split('"')[1]
    if value.startswith("["):  # the unpaired surrogate is refused while the body is decoded, before the NaN is seen
        assert [(e["loc"], e["input"]) for e in detail] == [(["body", field, 0], "\ud800")]
        return
    assert [e["loc"] for e in detail] == [["body", field]]
    assert detail[0]["input"] == {"NaN": "NaN", "Infinity": "Infinity", "-Infinity": "-Infinity",
                                  "1e999": "Infinity"}[value]


@pytest.mark.parametrize("path,field", [(f"{BASE}/pr-x/confirm", "match"), ("/api/v1/pair/requests", "name")])
def test_rejected_input_holding_both_a_surrogate_and_a_non_finite_number_renders_escaped(hh, path, field):
    """The 422 renderer's fallback when one rejected input holds an unpaired surrogate and a NaN together. A JSON body
    can no longer bring both (its surrogate is refused while it is decoded), so the app's own handler is given the
    error FastAPI raised for `{"<field>": ["\\ud800", NaN]}` before that refusal existed."""
    import asyncio
    import json as json_mod
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    client, _ = hh
    handler = client.app.exception_handlers[RequestValidationError]
    request = Request({"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b""})
    error = {"type": "string_type", "loc": ("body", field), "msg": "Input should be a valid string",
             "input": ["\ud800", float("nan")]}
    r = asyncio.run(handler(request, RequestValidationError([error])))
    body = bytes(r.body)
    assert r.status_code == 422 and body.isascii() and r.headers["content-type"] == "application/json"

    def strict(constant):
        raise AssertionError(f"the 422 holds a bare {constant}")
    detail = json_mod.loads(body, parse_constant=strict)["detail"]
    assert [(e["loc"], e["input"]) for e in detail] == [(["body", field], ["\ud800", "NaN"])]


@pytest.mark.parametrize("path,body", [
    ("/sessions", {"prompt": 5}),
    ("/sessions", {}),
    ("/api/v1/pair/requests", {"name": "é" * 61, "code_challenge": "c"}),
    ("/api/v1/pair/requests", {"name": "Liste de courses", "code_challenge": "c", "scopes": "sessions"}),
    (f"{BASE}/pr-x/approve", {"match": "ü" * 40}),
    (f"{BASE}/pr-x/confirm", {}),
])
def test_a_422_that_encodes_is_byte_identical_to_fastapis_default(hh, path, body):
    """Every other 422 is exactly FastAPI's own rendering, non-ASCII input included."""
    import asyncio
    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    client, _ = hh
    r = client.post(path, json=body, headers=H(OWNER))
    assert r.status_code == 422, r.text
    request = Request({"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b""})
    default = asyncio.run(request_validation_exception_handler(
        request, RequestValidationError(r.json()["detail"])))
    assert (r.status_code, r.content, r.headers["content-type"]) == (
        default.status_code, bytes(default.body), default.headers["content-type"])


@pytest.mark.parametrize("extra,loc", [
    (b'"name": "Shop \\ud800"', ["body", "name"]),            # a length-limited field: refused by the model too
    (b'"name": "\xed\xb0\x80"', ["body", "name"]),             # the UTF-8 bytes of a low surrogate
    (b'"name": "Shop", "catalog_app_id": "a\\ud800"', ["body", "catalog_app_id"]),  # a plain str field
    (b'"name": "Shop", "note": {"\\ud800": "x"}', ["body", "note", "\ud800"]),     # a key the model ignores
], ids=["name", "name-raw-bytes", "catalog-app-id", "ignored-key"])
def test_a_pairing_request_with_an_unpaired_surrogate_gets_a_422_and_stores_nothing(hh, extra, loc):
    client, m = hh
    loose = TestClient(client.app, raise_server_exceptions=False)
    body = b'{' + extra + b', "code_challenge": "' + _pkce()[1].encode() + b'"}'
    r = loose.post("/api/v1/pair/requests", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert [(e["type"], e["loc"]) for e in r.json()["detail"]] == [("string_unicode", loc)]
    assert r.content.isascii()
    assert m.db.credentials.list_pairing_requests() == []
    assert _ask(client)[0].status_code == 201  # the same route still takes a well-formed request
