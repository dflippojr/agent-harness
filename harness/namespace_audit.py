"""Private operational audit (#471). Explicit authenticated context, never caller headers/content."""
from __future__ import annotations

import logging
import asyncio
import contextlib
import functools
import inspect
import re
from contextvars import ContextVar

from . import audit_context, operation_audit
from .db import finish_then_cancel

log = logging.getLogger(__name__)
ERASER = re.compile(r"harness-erase-[0-9a-f]{16}")  # an eraser container name (cli_domains.ERASER_NAME)
gap = ContextVar("namespace_audit_gap", default=None)
FIELDS = frozenset({"prompt", "context", "title", "tools", "metadata", "content", "output", "ok"})
REASONS = frozenset({"manual", "retention", "revoked_app", "account_erasure"})


def key_context(key):
    if key.get("kind") == "member":
        return audit_context.AuditContext(key["user_id"], "member", "" if key.get("bundled") else key.get("id", ""), "app_api")
    if key.get("kind") == "owner":
        return audit_context.owner_context(None if key.get("bundled") else key, "app_api")
    return audit_context.AuditContext(key["id"], "device" if key.get("kind") == "device" else "app", key["id"], "app_api")


def namespace(session):
    return session.get("app_id") or (session.get("owner_id") if session.get("owner_id") != "owner" else "")


def clean(metadata):
    out = {}
    for key, value in (metadata or {}).items():
        if key == "fields" and isinstance(value, (list, tuple)):
            out[key] = sorted({v for v in value if isinstance(v, str) and v in FIELDS})
        elif key in {"backend", "model"} and isinstance(value, str) and operation_audit.CHOICE.fullmatch(value):
            out[key] = value
        elif key in {"count", "sessions"} and isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53:
            out[key] = value
        elif key == "decision" and value in ("approved", "denied"):
            out[key] = value
        elif key == "reason" and isinstance(value, str) and value in REASONS:
            out[key] = value
        elif key == "subject_trust" and value == "caller_asserted":
            out[key] = value
    return out


def record(db, session, context, action, *, target=None, kind="session", outcome="ok", metadata=None):
    scope = namespace(session)
    if not scope:
        return
    data = clean(metadata)
    # Delegated ids stay solely in this namespace; signing in to a provider does not verify an App's human label.
    if session.get("app_id") and session.get("end_user"):
        data.update(subject=session["end_user"], subject_trust="caller_asserted")
    try:
        store = db.for_app(session.get("app_id") or "")
        def commit():
            if store.sessions.get_session(session["id"]) is not None:
                store.sessions.insert_namespace_audit(scope, session["id"], context or audit_context.SYSTEM,
                                                      session["id"] if target is None else target, kind, action,
                                                      outcome, data)
        store.write(commit)
    except Exception:
        warning = gap.get()
        if warning is not None:
            warning.append("audit_gap")
        log.warning("private audit gap: %s", action)


def failures(action):
    """Rejected/interrupting service actions on a known session carry truthful content-free outcomes."""
    def decorate(fn):
        def failure(manager, ref, context, exc, kind=None, approval_id=None):
            session = manager.db.sessions.get_session(ref)
            if session:
                label = "session.context" if action == "session.message" and kind == "app_context" else action
                target, target_kind = failure_target(manager.db, session, action, approval_id)
                record(manager.db, session, context, label,
                       target=target, kind=target_kind,
                       outcome="unknown" if isinstance(exc, asyncio.CancelledError) else "failure")

        @functools.wraps(fn)
        def sync(manager, ref, *args, **kwargs):
            try:
                return fn(manager, ref, *args, **kwargs)
            except Exception as exc:
                failure(manager, ref, kwargs.get("context"), exc,
                        approval_id=args[0] if args else kwargs.get("approval_id"))
                raise

        @functools.wraps(fn)
        async def asynchronous(manager, ref, *args, **kwargs):
            try:
                return await fn(manager, ref, *args, **kwargs)
            except (Exception, asyncio.CancelledError) as exc:
                await asyncio.to_thread(failure, manager, ref, kwargs.get("context"), exc, kwargs.get("kind"))
                raise
        return asynchronous if inspect.iscoroutinefunction(fn) else sync
    return decorate


def failure_target(db, session, action, approval_id):
    if action != "approval.decide":
        return None, "session"
    store = db.for_app(session.get("app_id") or "")
    approval = store.sessions.get_approval(approval_id) if approval_id else None
    if approval and approval["session_id"] == session["id"]:
        return approval["id"], "approval"
    # Do not persist unverified caller targets or correlate a sibling member's approval.
    return "", "approval"


class LoginStore:
    """Adapt #470's protocol to the private store; none of its rows enter account_audit."""
    def __init__(self, db, app_id, end_user, days: int | None = 30, backend=""):
        self.db, self.app_id, self.end_user = db, app_id, end_user
        self.days = min(30, days or 30)
        self.backend = backend

    def insert_audit(self, actor, target, action, outcome, *, context, target_kind, metadata):
        data = {"operation_id": metadata["operation_id"], "subject": self.end_user,
                "subject_trust": "caller_asserted"}
        if self.backend in {"claude", "codex"}:
            data["backend"] = self.backend
        self.db.for_app(self.app_id).sessions.insert_namespace_audit(
            self.app_id, "", context, target, "login", action, outcome, data, self.days)

    def finish(self, context, operation_id):
        def record_finish(attempt):
            try:
                operation_audit.append(self, context or audit_context.SYSTEM, attempt.attempt_id,
                                       "login.finish", "ok" if attempt.state == "completed" else "failure",
                                       {"operation_id": operation_id})
            except Exception:
                attempt.audit_incomplete = operation_id
                log.warning("login audit settlement unavailable: %s", operation_id)
        return record_finish


class ReceiptStore:
    """Only aggregate erasure evidence enters main. Fresh operation ids never identify erased work."""
    def __init__(self, db, category, reason, count):
        self.db, self.category, self.reason, self.count = db, category, reason, count

    def insert_audit(self, actor, target, action, outcome, *, context, target_kind, metadata):
        data = {"operation_id": metadata["operation_id"], "count": self.count, "reason": self.reason,
                "category": self.category}
        if isinstance(metadata.get("eraser"), str) and ERASER.fullmatch(metadata["eraser"]):
            data["eraser"] = metadata["eraser"]  # a container name of the daemon's own choosing, never user data
        self.db.main.accounts.insert_audit(actor, target, "namespace.erase", outcome, context=context,
                                           target_kind=self.category, metadata=data)


def login_operation(db, app_id, end_user, context, action, target="", backend=""):
    app = db.main.credentials.get_api_key(app_id) or {}
    return operation_audit.async_operation(LoginStore(db, app_id, end_user, app.get("retention_days"), backend),
                                           context or audit_context.SYSTEM, target, action)


@contextlib.asynccontextmanager
async def erase_operation(db, scope, context, category, reason, count):
    """The receipt of one erase. A cancelled one stays unresolved, as any interrupted operation does; if it was
    cancelled while its CLI history eraser ran, the eraser's name is recorded too (`pending_erasers`), so that a
    retry settles it once that container is confirmed gone."""
    if reason not in REASONS:
        raise ValueError("invalid erasure reason")
    store, context = ReceiptStore(db, category, reason, count), context or audit_context.SYSTEM
    async with operation_audit.async_operation(store, context, scope, "namespace.erase") as receipt:
        try:
            yield receipt
        except asyncio.CancelledError:
            if receipt.get("eraser"):
                try:
                    await finish_then_cancel(asyncio.to_thread(operation_audit.append, store, context, scope,
                                                               "namespace.erase", "unknown", receipt))
                except Exception:  # noqa: BLE001 - the cancel goes on; the erase stays unresolved without the name
                    log.warning("could not record the eraser of an interrupted erase: %s", receipt["operation_id"])
            raise


def _erase_rows(db, scope):
    before = None
    while True:
        page = db.main.accounts.audit_page(target_id=scope, action="namespace.erase", before_id=before, limit=500)
        yield from page["items"]
        before = page["next_before_id"]
        if before is None:
            return


def pending_erasers(db, scope) -> list[dict]:
    """The namespace's unresolved erases that recorded an eraser container which may still run (newest first)."""
    settled, pending = set(), {}
    for row in _erase_rows(db, scope):
        data = row["metadata"]
        op = data.get("operation_id")
        if row["outcome"] in ("ok", "failure"):
            settled.add(op)
        elif row["outcome"] == "unknown" and op not in settled and op not in pending \
                and ERASER.fullmatch(str(data.get("eraser") or "")):
            pending[op] = {"operation_id": op, "eraser": data["eraser"], "category": data.get("category"),
                           "reason": data.get("reason"), "count": data.get("count", 0)}
    return list(pending.values())


def settle_eraser(db, scope, pending: dict) -> None:
    """Settle an unresolved erase as a known failure once its eraser container is confirmed gone."""
    store = ReceiptStore(db, pending["category"], pending["reason"], pending["count"])
    operation_audit.append(store, audit_context.SYSTEM, scope, "namespace.erase", "failure",
                           {"operation_id": pending["operation_id"], "eraser": pending["eraser"]})


def refuse_unresolved_erase(db, scope):
    # Deliberately block at namespace granularity: retaining a private session id here would violate erasure.
    before = None
    settled = set()
    while True:
        page = db.main.accounts.audit_page(target_id=scope, action="namespace.erase", before_id=before, limit=500)
        for row in page["items"]:
            op = row["metadata"].get("operation_id")
            if row["outcome"] in ("ok", "failure"):  # failure: a known failure that kept the record
                settled.add(op)
            elif row["outcome"] == "started" and op not in settled:
                raise operation_audit._incomplete(op)
        before = page["next_before_id"]
        if before is None:
            return
