"""Who did what, through which door: the immutable context stamped on `account_audit` rows (#467).

A context is built only after authentication succeeded, from server-observed facts. It never reads a
caller-supplied actor or source header, and a credential that failed validation never becomes an identity: such
callers are `unknown` and the supplied token is neither stored nor hashed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import catalog_ids
from .principal import OWNER_USER_ID

SOURCES = frozenset({"admin_api", "legacy_api", "app_api", "notification_link", "job", "maintenance", "agent",
                     "local_cli", "system", "unknown"})
UNKNOWN = "unknown"
MAX_METADATA_BYTES = 1024

ACCOUNT_FIELDS = ("display_name", "login", "enabled", "disk_quota_bytes", "max_running", "max_queued")
DENIAL_REASONS = frozenset({"login_is_owner", "login_is_guest", "login_is_google_device", "login_already_member",
                            "login_occupies_role"})
_INT_KEYS = ("old_disk_quota_bytes", "new_disk_quota_bytes", "old_max_running", "new_max_running",
             "old_max_queued", "new_max_queued")
_BOOL_KEYS = ("old_enabled", "new_enabled")
_LIMITS = _INT_KEYS
# Per action: the only metadata keys that may be stored. Everything else is dropped, not stored.
METADATA_ALLOWLIST: dict[str, frozenset[str]] = {
    "create": frozenset({"fields", "new_disk_quota_bytes", "new_max_running", "new_max_queued", "reason"}),
    "rename": frozenset({"fields"}),
    "rebind": frozenset({"fields", "reason"}),
    "enable": frozenset({"fields", "old_enabled", "new_enabled"}),
    "disable": frozenset({"fields", "old_enabled", "new_enabled"}),
    "quota": frozenset({"fields", "old_disk_quota_bytes", "new_disk_quota_bytes"}),
    "concurrency": frozenset({"fields", *(k for k in _LIMITS if "max_" in k)}),
}

# Credential, pairing and provider-grant lifecycle (#468). Metadata is opaque ids, enums, booleans, scope and field
# names: never a secret, code, origin, URL, secret reference, path or model list.
CREDENTIAL_REASONS = frozenset({"invalid_request", "not_found", "already_revoked", "unknown_code", "code_used",
                                "code_expired", "origin_mismatch", "runner_unavailable", "unsupported_backend",
                                "invalid_key", "no_key", "grace_over", "audit_unavailable",
                                # pairing requests (#519)
                                "rate_limited", "too_many_pending", "match_mismatch", "acknowledgement_required",
                                "invalid_verifier", "not_claimable", "not_approvable", "request_used",
                                "request_expired", "request_denied", "native_only", "expired",
                                # the exclusive Hub claim (#543)
                                "host_proof_required", "hub_key", "hub_claimed", "no_hub"})
KEY_KINDS = frozenset({"owner", "app", "device", "web", "member"})
POLICIES = frozenset({"subscription", "api_key", "subscription_then_api_key"})
MEMBER_KEY_OUTCOMES = frozenset({"ok", "rejected", "unavailable", "noop"})
GRANT_FIELDS = frozenset({"backend", "policy", "models", "secret_ref"})
_CRED_ID_KEYS = ("key_id", "pairing_id", "request_id", "app_id", "grant_id", "previous_grant_id")
_CRED_BOOL_KEYS = ("configured", "replaced", "armed", "browser", "acknowledged", "confirmed")
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ERASER = re.compile(r"harness-erase-[0-9a-f]{16}")  # an eraser container name (cli_domains.ERASER_NAME)
_NAME = re.compile(r"[a-z][a-z0-9_:.-]{0,39}")
_BACKEND = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_CRED_COMMON = frozenset({*_CRED_ID_KEYS, "reason"})
METADATA_ALLOWLIST.update({
    "key.create": _CRED_COMMON | {"kind", "scopes", "catalog_app_id"},
    "key.revoke": _CRED_COMMON | {"kind"},
    "pairing.create": _CRED_COMMON | {"scopes", "catalog_app_id"},
    "pairing.revoke": _CRED_COMMON,
    "pairing.redeem": _CRED_COMMON | {"kind", "scopes", "catalog_app_id"},
    # Zero-touch pairing requests (#519): request and key ids, scope names, browser/native and armed flags only.
    "pairing_request.create": _CRED_COMMON | {"scopes", "catalog_app_id", "armed", "browser", "acknowledged"},
    "pairing_request.claim": _CRED_COMMON | {"browser"},
    "pairing_request.approve": _CRED_COMMON | {"scopes", "acknowledged", "confirmed"},
    "pairing_request.deny": _CRED_COMMON,
    "pairing_request.redeem": _CRED_COMMON | {"kind", "scopes", "catalog_app_id", "browser"},
    "pairing_request.expire": _CRED_COMMON,
    # Exclusive Hub claim (#543): request and key ids and the browser/native flag only; never the secret or a code.
    "hub.claim.request": _CRED_COMMON | {"scopes", "catalog_app_id", "armed", "browser"},
    "hub.claim.approve": _CRED_COMMON,
    "hub.claim.deny": _CRED_COMMON,
    "hub.claim.redeem": _CRED_COMMON | {"catalog_app_id", "browser"},
    "hub.claim.refused": _CRED_COMMON | {"browser"},
    "hub.claim.expire": _CRED_COMMON,
    "hub.release": _CRED_COMMON,
    "runner_pairing.create": _CRED_COMMON,
    "runner_pairing.revoke": _CRED_COMMON,
    "runner_pairing.redeem": _CRED_COMMON | {"kind"},
    "app.restore": _CRED_COMMON | {"kind"},
    "app.retention": _CRED_COMMON | {"old_retention_days", "new_retention_days"},
    "app.limits": _CRED_COMMON | {"old_max_running", "new_max_running", "old_max_queued", "new_max_queued"},
    "provider_grant.set": _CRED_COMMON | {"backend", "policy", "fields", "replaced"},
    "provider_grant.revoke": _CRED_COMMON | {"backend", "policy"},
    "member_key.set": _CRED_COMMON | {"backend", "configured", "replaced", "result"},
    "member_key.delete": _CRED_COMMON | {"backend", "configured", "result"},
    "member_key.test": _CRED_COMMON | {"backend", "configured", "result"},
})


@dataclass(frozen=True)
class AuditContext:
    actor_id: str
    actor_kind: str = UNKNOWN
    key_id: str = ""
    source: str = UNKNOWN

    def __post_init__(self):
        if self.source not in SOURCES:
            object.__setattr__(self, "source", UNKNOWN)


SYSTEM = AuditContext("system", "system", "", "system")


def owner_context(key: dict | None, source: str = "admin_api") -> AuditContext:
    """The owner behind an authenticated admin request: a validated owner bearer key (which wins over any
    ambient identity) or the ambient localhost/Tailscale owner. `key` is the row `require_admin` returned. The Hub's
    key (#543) acts for the owner but is attributed as `hub`."""
    if key is not None and key.get("role") == "hub":
        return AuditContext(OWNER_USER_ID, "hub", str(key.get("id") or ""), source)
    if key is not None:
        return AuditContext(OWNER_USER_ID, "owner_key", str(key.get("id") or ""), source)
    return AuditContext(OWNER_USER_ID, "owner", "", source)


def access_context(access, source: str) -> AuditContext:
    """An ambient human identity (`Access`) for routes that are not token-authenticated."""
    if access is None or not getattr(access, "allowed", False) or not getattr(access, "user_id", ""):
        return AuditContext(UNKNOWN, UNKNOWN, "", source)
    kind = "owner" if access.role == "owner" else "member" if access.role == "member" else UNKNOWN
    return AuditContext(access.user_id, kind, "", source)


def coerce(actor) -> AuditContext:
    """Accept a context or a bare actor id (legacy callers); a bare id carries no further attribution."""
    if isinstance(actor, AuditContext):
        return actor
    return AuditContext(str(actor or UNKNOWN))


def _int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2 ** 53


def _clean_credential(key: str, value, out: dict) -> bool:
    """Handle the #468 metadata keys; returns False for a key that belongs to the account actions."""
    if key in _CRED_ID_KEYS:
        if isinstance(value, str) and _ID.fullmatch(value):
            out[key] = value
    elif key == "reason":
        if value in CREDENTIAL_REASONS:
            out[key] = value
    elif key == "kind":
        if value in KEY_KINDS:
            out[key] = value
    elif key == "policy":
        if value in POLICIES:
            out[key] = value
    elif key == "result":
        if value in MEMBER_KEY_OUTCOMES:
            out[key] = value
    elif key == "backend":
        if isinstance(value, str) and _BACKEND.fullmatch(value):
            out[key] = value
    elif key == "catalog_app_id":
        if catalog_ids.valid(value):
            out[key] = value
    elif key in _CRED_BOOL_KEYS:
        if isinstance(value, bool):
            out[key] = value
    elif key == "scopes":
        if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
            names = sorted({v for v in value if _NAME.fullmatch(v)})[:20]
            if names:
                out[key] = names
    elif key in _LIMITS and key.endswith(("_max_running", "_max_queued")):  # an App's caps (#524); None: default
        if value is None or (_int(value) and value >= 1):
            out[key] = value
    elif key in ("old_retention_days", "new_retention_days"):
        if value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)
                             and 0 < value <= 36500):
            out[key] = value
    else:
        return False
    return True


def clean_metadata(action: str, metadata: dict | None) -> dict:
    """Keep only allowlisted, safely-typed values for `action`; drop everything else without storing it."""
    if action == "namespace.erase":
        from .namespace_audit import clean
        out = clean({key: value for key, value in (metadata or {}).items() if key in {"count", "reason"}})
        data = metadata or {}
        if isinstance(data.get("category"), str) and data["category"] in {"app", "account"}:
            out["category"] = data["category"]
        if isinstance(data.get("operation_id"), str) and _ID.fullmatch(data["operation_id"]):
            out["operation_id"] = data["operation_id"]
        if isinstance(data.get("eraser"), str) and _ERASER.fullmatch(data["eraser"]):
            out["eraser"] = data["eraser"]  # the eraser container's daemon-chosen name, for a retry to confirm
        return out
    from .operation_audit import ACTIONS, clean_metadata as clean_operation
    if action in ACTIONS:
        return clean_operation(action, metadata)
    allowed = METADATA_ALLOWLIST.get(action, frozenset())
    out: dict = {}
    credential = "." in action
    for key, value in (metadata or {}).items():
        if key not in allowed:
            continue
        if credential:
            if key == "fields":
                if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
                    names = sorted({v for v in value if v in GRANT_FIELDS})
                    if names:
                        out[key] = names
            else:
                _clean_credential(key, value, out)
            continue
        if key == "fields":
            if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
                names = sorted({v for v in value if v in ACCOUNT_FIELDS})
                if names:
                    out[key] = names
        elif key == "reason":
            if value in DENIAL_REASONS:
                out[key] = value
        elif key in _BOOL_KEYS:
            if isinstance(value, bool):
                out[key] = value
        elif key in _INT_KEYS:
            if _int(value):
                out[key] = value
    return out


def dump_metadata(action: str, metadata: dict | None) -> str:
    text = json.dumps(clean_metadata(action, metadata), sort_keys=True, separators=(",", ":"))
    return text if len(text) <= MAX_METADATA_BYTES else "{}"
