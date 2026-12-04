"""Exclusive Hub claim (#543): the standalone Hub pairs by itself, then administers this daemon alone.

1. **Claim request.** The Hub asks with the #519 request model (`POST /api/v1/pair/requests` with `kind: "hub"`, a PKCE
   challenge, the same match code and TTLs). While a Hub is recorded the request is refused at once with 409.
2. **Host-only approval.** The owner approves (`harness hub approve <rid> --match <code>`) or denies it on the daemon
   host. The daemon writes a fresh random secret to `<data_dir>/hub-approval.secret` (owner-only) at every start;
   the CLI reads it and sends it in the `X-Agent-Harness-Hub-Approval` header to the `/hub-claim` routes, which also
   require owner auth. Holding an owner token, a Web session, an App key or the Hub's own token is not enough, and
   neither is reaching the daemon on loopback. A missing or wrong secret is refused with 403 and audited.
3. **Redeem.** The Hub fetches its token once with its verifier: an owner-kind key with the admin scope and role
   `hub`, recorded as the one Hub (`hub_claim`). It can call every owner API route except these three host routes, and
   it can never mint another Hub key (only a claim does) nor any other owner key: `POST /keys` with the admin scope
   and runner pairing codes (which redeem to an owner key) are refused with 403 `hub_key` and audited, so release
   leaves the Hub no owner access behind.
4. **Release.** `harness hub release --confirm` (same host proof) revokes the Hub key and clears the record, so a new
   Hub may claim. `DELETE /keys/{kid}` on the Hub key is refused and names that command.

The secret is never logged, audited or returned by any route; audit rows carry ids and names only.
"""
from __future__ import annotations

import hmac
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import audit_context, credential_audit
from .local_owner import HUB_HEADER as HEADER
from .manager import HarnessError
from . import response_docs as docs
from .response_docs import documented
from .request_body import BODY_PARSE_ERRORS, HAND_READ_BODY_BYTES, BodyTooLarge, read_limited

ROLE = "hub"
RELEASE_COMMAND = "harness hub release --confirm"
HOST_ONLY = ("approve, deny and release of a Hub claim run on the daemon host: use `harness hub approve`, "
             "`harness hub deny` or `harness hub release --confirm` there")


def is_hub_key(key: dict | None) -> bool:
    return bool(key and key.get("role") == ROLE)


async def refuse_owner_key(m, ctx: audit_context.AuditContext, action: str, target_kind: str) -> None:
    """Refuse, with a `denied` audit row, a Hub asking for a new owner credential: a key it minted would outlive
    `harness hub release`."""
    if ctx.actor_kind != ROLE:
        return
    await m.db.main.awrite(credential_audit.record, m.db, ctx, action, "", "denied", target_kind,
                           {"reason": "hub_key"})
    raise HarnessError(403, "the Hub cannot mint owner keys; make one on the daemon host with `harness keys create`",
                       code="hub_key")


def record_view(row: dict | None) -> dict | None:
    """The Hub record as anyone with owner access sees it: ids, names and times only."""
    if row is None:
        return None
    return {"key_id": row["key_id"], "name": row["name"], "kind": row["kind"], "origin": row["origin"],
            "request_id": row["request_id"], "claimed_at": row["claimed_at"]}


class ApproveHubClaim(BaseModel):
    match: str = Field(max_length=32, description="The match code the Hub shows")


class ReleaseHub(BaseModel):
    confirm: bool = False


_BODY = {"requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}}}


async def _parse(request: Request, model: type[BaseModel], m, ctx, action: str):
    """The body, validated only after `host_proof`, so a caller without the secret gets 403 and a `denied` row
    whatever it sent. A malformed body from a proven caller is a 400, audited too."""
    try:
        raw = await read_limited(request, HAND_READ_BODY_BYTES)
        return model.model_validate(json.loads(raw) if raw.strip() else {})
    except (*BODY_PARSE_ERRORS, BodyTooLarge, ValidationError):
        await m.db.main.awrite(credential_audit.record, m.db, ctx, action, "", "denied", "hub_claim",
                               {"reason": "invalid_request"})
        raise HarnessError(400, f"the request body is not a valid {model.__name__}") from None


def register_admin(app: FastAPI, mgr, require_admin) -> list[dict]:
    """The owner side (/api/admin/v1/hub-claim): status, and the host-only approve, deny and release."""
    from . import pairing_requests as pr
    from .admin import PREFIX
    base = PREFIX + "/hub-claim"

    async def host_proof(request: Request, action: str) -> audit_context.AuditContext:
        """Owner auth, not the Hub's own key, and the host-only secret; or 403 with a `denied` audit row (which
        stores nothing the caller sent)."""
        m = mgr(request)
        try:
            key = require_admin(request, mgr)
        except HarnessError:  # an App or device key, a member, a bad token: refused and audited all the same
            await m.db.main.awrite(credential_audit.record, m.db, credential_audit.unknown_context("admin_api"),
                                   action, "", "denied", "hub_claim", {"reason": "host_proof_required"})
            raise
        ctx = audit_context.owner_context(key)
        reason = ""
        if is_hub_key(key):
            reason = "hub_key"
        else:
            expected = getattr(m, "hub_approval_secret", "")
            sent = request.headers.get(HEADER, "")
            if not (expected and sent and hmac.compare_digest(sent.encode(), expected.encode())):
                reason = "host_proof_required"
        if reason:
            await m.db.main.awrite(credential_audit.record, m.db, ctx, action, "", "denied", "hub_claim",
                                   {"reason": reason})
            raise HarnessError(403, "the Hub cannot approve, deny or release a Hub claim" if reason == "hub_key"
                               else HOST_ONLY, code=reason)
        return ctx

    async def decide(request: Request, rid: str, action: str, states: tuple[str, ...], check, fields, model=None):
        ctx = await host_proof(request, action)
        m = mgr(request)
        body = await _parse(request, model, m, ctx, action) if model else None

        def commit():
            db, now = m.db.main, pr.clock()
            pr.sweep(db, now)
            row = db.credentials.get_pairing_request(rid)
            refusal: tuple[int, str, str] | None = None
            if row is None or row["kind"] != ROLE:
                refusal = (404, "no Hub claim request has that id", "not_found")
            elif row["state"] not in states:
                refusal = (409, f"this Hub claim request is {row['state']}", "not_approvable")
            else:
                refusal = check(db, row, body)
            if refusal:
                status, detail, reason = refusal
                known = row is not None and row["kind"] == ROLE
                outcome = "noop" if status in (404, 409) else "denied"
                credential_audit.record(db, ctx, action, rid if known else "", outcome, "pairing_request",
                                        {"request_id": rid, "reason": reason} if known else {"reason": "not_found"})
                return pr._refuse(status, detail, reason)
            if not db.credentials.update_pairing_request(rid, states, **fields(now)):
                return pr._refuse(409, "this Hub claim request changed; check `harness hub status`", "not_approvable")
            credential_audit.record(db, ctx, action, rid, "ok", "pairing_request", {"request_id": rid})
            return {"row": db.credentials.get_pairing_request(rid)}
        out = await m.db.main.awrite(commit)
        pr._raise_refusal(out)
        return JSONResponse(pr.owner_view(out["row"], m.cfg), headers=pr.NO_STORE)

    @app.get(base, responses=documented(docs.HubClaimResponse))
    async def hub_claim_status(request: Request):
        """Whether a Hub is claimed, its record (never a token or hash), and Hub claim requests still open."""
        require_admin(request, mgr)
        m = mgr(request)

        def commit():
            db = m.db.main
            pr.sweep(db, pr.clock())
            return db.credentials.hub_claim(), db.credentials.list_pairing_requests(ROLE)
        record, requests = await m.db.main.awrite(commit)
        return JSONResponse({"claimed": record is not None, "hub": record_view(record),
                             "requests": [pr.owner_view(r, m.cfg) for r in requests]}, headers=pr.NO_STORE)

    @app.post(base + "/requests/{rid}/approve", openapi_extra=_BODY)
    async def approve_hub_claim(rid: str, request: Request):
        """Approve a Hub claim with the match code the Hub shows (`{"match": "..."}`). Host only: needs the approval
        secret header, checked before the body."""
        def check(db, row, body):
            if db.credentials.hub_claim() is not None:
                return 409, "a Hub is already claimed; release it first with `harness hub release --confirm`", \
                    "hub_claimed"
            if not pr._same_match(row, body.match):
                return 400, "the match code does not match the one the Hub shows", "match_mismatch"
            return None
        return await decide(request, rid, "hub.claim.approve", (pr.PENDING,), check,
                            lambda now: {"state": pr.APPROVED, "approved_at": now,
                                         "expires_at": now + pr.REDEEM_TTL_SECONDS}, ApproveHubClaim)

    @app.post(base + "/requests/{rid}/deny")
    async def deny_hub_claim(rid: str, request: Request):
        """Deny a Hub claim request, or withdraw an approval the Hub has not redeemed yet. Host only."""
        return await decide(request, rid, "hub.claim.deny", pr.ACTIVE, lambda _db, _row, _body: None,
                            lambda now: {"state": pr.DENIED, "finished_at": now})

    @app.post(base + "/release", openapi_extra=_BODY)
    async def release_hub(request: Request):
        """Revoke the Hub's key and clear the record so a new Hub may claim (`{"confirm": true}`). Host only; the
        secret is checked before the body."""
        ctx = await host_proof(request, "hub.release")
        m = mgr(request)
        body = await _parse(request, ReleaseHub, m, ctx, "hub.release")
        if not body.confirm:
            await m.db.main.awrite(credential_audit.record, m.db, ctx, "hub.release", "", "denied", "hub_claim",
                                   {"reason": "invalid_request"})
            raise HarnessError(400, "confirm the release: it revokes the Hub's key at once")

        def commit():
            db = m.db.main
            record = db.credentials.release_hub(pr.clock())
            if record is None:
                credential_audit.record(db, ctx, "hub.release", "", "noop", "hub_claim", {"reason": "no_hub"})
                return None
            credential_audit.record(db, ctx, "hub.release", record["key_id"], "ok", "hub_claim",
                                    {"key_id": record["key_id"], "request_id": record["request_id"]})
            return record, db.credentials.hub_minted_owner_keys()
        out = await m.db.main.awrite(commit)
        if out is None:
            raise HarnessError(404, "no Hub is claimed")
        record, minted = out
        body = {"claimed": False, "released": record_view(record), "hub_minted_owner_keys": minted}
        if minted:
            body["next"] = ("the Hub minted these owner keys and they are still live; revoke each with "
                            "`harness keys revoke <id>`")
        return JSONResponse(body, headers=pr.NO_STORE)

    return [{"method": "GET", "path": base}, {"method": "POST", "path": base + "/requests/{rid}/approve"},
            {"method": "POST", "path": base + "/requests/{rid}/deny"}, {"method": "POST", "path": base + "/release"}]
