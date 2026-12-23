"""Apply, validate, persist, restart, and roll back registered configuration."""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import Config
from .managed_config import Envelope, ManagedConfigError, ManagedStore, OverlayCrash, UNSET
from .overlay import (
    OverlayRequest, OverlayState, apply_changes, effective_candidate, is_confirmed,
    next_overlay, overlay_commit_args,
)
from .settings import (
    RESET, SCHEMA_VERSION, SettingSpec, copy_cfg, frozen_app_defaults, inherited_source,
    looks_hidden, parse_value, redact_value, schema_entry, spec_available, supervised_restart_supported,
    use_live_app_settings,
)
from .settings_keys import (
    APP_SPECS, KEY_APP_CAPABILITIES, KEY_APP_DEFAULT_BACKEND, KEY_APP_DEFAULT_MODEL, KEY_APP_MAX_COMPLETION_TOKENS,
    KEY_APP_MAX_TURNS, build_registry,
)

log = logging.getLogger("harness.settings")

INVALID_CONFIG = "configuration is invalid"
# What a refused change is answered and audited with, whatever names and values it holds.
KEY_ERRORS = 100  # settings named in one refusal; more than there are settings
NAME_CHARS = 100
MESSAGE_CHARS = 500
AUDIT_LINE_BYTES = 64 * 1024
ADMIN_VIEW_KEYS = ("revision", "pending_revision", "confirmed", "supervised_restart", "restart_required",
                   "recovery", "etag", "warning")
YAML_NAMES = ("harness.yaml", "harness.local.yaml", "profile.yaml")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "... (cut)"


def _unknown_setting(name: str) -> dict:
    return {"code": "unknown_key", "message": f"unknown setting {_cut(name, NAME_CHARS)!r}"}


def _shown_error(error: dict) -> dict:
    return {**error, "message": _cut(error["message"], MESSAGE_CHARS)}


class SettingsError(Exception):
    """A refusal. `keys` holds the errors by setting: the first KEY_ERRORS of them, with long names and messages cut.
    `details["keys_not_shown"]` counts the rest."""

    def __init__(self, status: int, message: str, code: str, keys: dict | None = None,
                 details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.keys: dict[str, dict] = {}
        for name, error in (keys or {}).items():
            if len(self.keys) == KEY_ERRORS:
                break
            self.keys[_cut(name, NAME_CHARS)] = _shown_error(error)
        self.details = dict(details or {})
        if len(self.keys) < len(keys or {}):
            self.details["keys_not_shown"] = len(keys or {}) - len(self.keys)


@dataclass
class Change:
    key: str
    before: Any
    after: Any
    apply: str
    action: str  # set | reset
    source: str = "managed"


@dataclass
class Plan:
    revision: int
    target_revision: int
    changes: list[Change] = field(default_factory=list)
    restart_required: bool = False
    live: list[Change] = field(default_factory=list)
    pending: list[Change] = field(default_factory=list)
    errors: dict[str, dict] = field(default_factory=dict)

    def as_dict(self, registry) -> dict[str, Any]:
        def row(change: Change) -> dict[str, Any]:
            spec = registry.specs.get(change.key)
            return {
                "key": change.key,
                "from": redact_value(change.key, spec, change.before),
                "to": None if change.action == "reset" else redact_value(change.key, spec, change.after),
                "apply": change.apply,
                "action": change.action,
            }
        return {
            "revision": self.revision,
            "target_revision": self.target_revision,
            "restart_required": self.restart_required,
            "changes": [row(change) for change in self.changes],
            "errors": self.errors,
        }


@dataclass
class AppEnvelope:
    schema_version: int = SCHEMA_VERSION
    revision: int = 0
    values: dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0


class SettingsService:
    def __init__(self, cfg: Config, db=None, manager=None):
        self.cfg = cfg
        self.db = db
        self.manager = manager
        self.store = ManagedStore(cfg.data_dir)
        self.registry = build_registry(cfg)
        self.yaml_files = _load_yaml_files(getattr(cfg, "config_dir", None))
        self.inherited: dict[str, Any] = {}
        self.sources: dict[str, str] = {}
        self.audit_path = cfg.data_dir / "config-audit.jsonl"
        self._restarting = False
        self._lock = threading.RLock()
        self._capture_inherited()

    def _capture_inherited(self) -> None:
        preset = getattr(self.cfg, "_inherited", None)
        for spec in self.registry.writable_admin():
            if preset is not None and spec.key in preset:
                self.inherited[spec.key] = _clone(preset[spec.key])
            else:
                try:
                    self.inherited[spec.key] = _clone(spec.getter(self.cfg))
                except Exception:
                    self.inherited[spec.key] = spec.default
            self.sources[spec.key] = inherited_source(spec, self.yaml_files)

    def _apply_mode(self, key: str) -> str:
        spec = self.registry.specs.get(key)
        return spec.apply_mode if spec is not None else "live"

    def _overlay_state(self) -> OverlayState:
        lkg = None
        try:
            lkg = self.store.read_lkg()
        except ManagedConfigError:
            lkg = None
        return OverlayState(active=self._active(), pending=self._pending(), lkg=lkg)

    def _commit_overlay(self, old: OverlayState, new: OverlayState, *, boot_tried=UNSET,
                        quarantine_reason: str | None = None, active_first: bool = False) -> None:
        args = overlay_commit_args(old, new, boot_tried=boot_tried)
        if quarantine_reason is not None:
            args["quarantine_envelope"] = old.active
            args["quarantine_reason"] = quarantine_reason
            args["quarantine_raw"] = old.active is None
        args["active_first"] = active_first
        self.store.commit(**args)

    # --- load / recovery -------------------------------------------------
    def apply_overlay(self) -> dict[str, Any]:
        """Apply the active managed overlay. Must not raise for overlay contents.

        Unconfirmed or invalid active restores LKG when that generation applies.
        If LKG is also unusable, both files are timestamp-quarantined and the
        process continues on YAML defaults.
        """
        status: dict[str, Any] = {"recovery": None}
        with self.store.lock():
            active, finished = self._load_active_overlay(status)
            if finished:
                return status
            self._finish_confirmed_cleanup(active)
            if active.unconfirmed or not active.confirmed:
                active = self._resolve_unconfirmed(active, status)
                if active is None:
                    return status
            try:
                # Boot applies active only. Pending is never the apply map.
                self._apply_values(self.cfg, active.values)
            except Exception as e:
                status.update(self._recover_failed_overlay(active, e))
            if status.get("recovery") != "overlay_quarantined":
                self._migrate_backend_prefs()
        return status

    def _load_active_overlay(self, status: dict[str, Any]) -> tuple[Envelope | None, bool]:
        """Read the active overlay, restoring LKG on a read error. Returns (active, finished)."""
        try:
            active = self.store.read_active()
        except ManagedConfigError as e:
            restored = self.store.restore_lkg(str(e))
            self._audit("system", "lkg_recovery", [], "failure", extra={"reason": str(e)})
            if restored is None:
                status["recovery"] = self.store.read_status().get("recovery") or "overlay_quarantined"
                self._migrate_backend_prefs()
                return None, True
            active = restored
            status["recovery"] = self.store.read_status().get("recovery")
        if active is None:
            self._migrate_backend_prefs()
            return None, True
        return active, False

    def _finish_confirmed_cleanup(self, active: Envelope) -> None:
        if not is_confirmed(active):
            return
        pending = self._pending()
        pending_matches = bool(
            pending is not None
            and pending.revision == active.revision
            and pending.values == active.values
        )
        if pending_matches or self.store.boot_tried():
            # confirm_startup publishes confirmed active first. Finish any
            # cleanup left by a crash after that commit point.
            self.store.commit(
                pending=None if pending_matches else UNSET,
                boot_tried=False,
            )

    def _resolve_unconfirmed(self, active: Envelope, status: dict[str, Any]) -> Envelope | None:
        # boot-tried is a cross-process crash flag. load() then Manager.__init__ both
        # call apply_overlay on the same cfg; the in-process marker keeps the first
        # start from quarantining its own candidate.
        tried_here = getattr(self.cfg, "_managed_boot_attempt", False)
        if not self.store.boot_tried() or tried_here:
            self.store.mark_boot_tried()
            self.cfg._managed_boot_attempt = True
            return active
        old = self._overlay_state()
        new = next_overlay(old, OverlayRequest(action="restore_lkg"), self._apply_mode)
        self._commit_overlay(old, new, boot_tried=False,
                             quarantine_reason="unconfirmed managed generation did not finish startup")
        self._audit("system", "lkg_recovery", list((active.values or {}).keys()), "ok",
                    extra={"reason": "unconfirmed", "revision": active.revision})
        status["recovery"] = "lkg_restore"
        return new.active

    def _recover_failed_overlay(self, failed: Envelope, error: BaseException) -> dict[str, Any]:
        """If active cannot apply, try LKG. If LKG also fails, boot on YAML defaults.

        Boot must never fail because of the managed overlay. ``_apply_values``
        mutates a copy first, so a failed apply leaves ``cfg`` on YAML defaults.
        """
        lkg = None
        try:
            lkg = self.store.read_lkg()
        except ManagedConfigError:
            lkg = None
        if lkg is not None:
            try:
                self._apply_values(self.cfg, lkg.values)
            except Exception as lkg_error:
                return self._quarantine_unusable_overlay(failed, error, lkg_error)
            old = OverlayState(active=failed, pending=self._pending(), lkg=lkg)
            new = next_overlay(old, OverlayRequest(action="restore_lkg"), self._apply_mode)
            self._commit_overlay(old, new, boot_tried=False, quarantine_reason=str(error))
            self._audit("system", "lkg_recovery", list(failed.values), "failure", extra={"reason": str(error)})
            return {"recovery": "lkg_restore"}
        return self._quarantine_unusable_overlay(failed, error, None)

    def _quarantine_unusable_overlay(self, failed: Envelope, active_error: BaseException,
                                     lkg_error: BaseException | None) -> dict[str, Any]:
        warning = (
            "Managed overlay could not be applied and last-known-good was also unusable; "
            "booting on YAML defaults. Quarantined overlay files were kept for the owner."
        )
        reason = str(lkg_error or active_error)
        kept = self.store.quarantine_managed_files(reason=reason, warning=warning)
        self._audit(
            "system", "overlay_quarantined", list(failed.values or {}), "failure",
            extra={"reason": reason, "quarantined": [path.name for path in kept]},
        )
        log.warning("%s (%s)", warning, reason)
        return {"recovery": "overlay_quarantined", "warning": warning}

    def confirm_startup(self) -> None:
        with self.store.lock():
            old = self._overlay_state()
            if old.active is None or is_confirmed(old.active):
                return
            new = next_overlay(old, OverlayRequest(action="confirm_startup", now=time.time()), self._apply_mode)
            self._commit_overlay(old, new, boot_tried=False, active_first=True)
            self._audit("system", "confirm", list(new.active.values), "ok", revision=new.active.revision)

    def _mark_prefs_migrated(self, active: Envelope | None) -> None:
        if active is not None:
            active.migrated_backend_prefs = True
            self.store.write_active(active)

    def _legacy_backend_prefs(self) -> dict:
        raw = self.db.get_meta("backend_prefs")
        if not raw:
            return {}
        try:
            prefs = json.loads(raw)
        except ValueError:
            return {}
        return prefs if isinstance(prefs, dict) else {}

    def _merge_backend_prefs(self, values: dict[str, Any], prefs: dict) -> None:
        local = prefs.get("local")
        if isinstance(local, dict) and local.get("model"):
            key = "backends.local.model"
            if key in self.registry.specs and key not in values:
                values[key] = local["model"]
        for name, spec in prefs.items():
            if name == "local" or not isinstance(spec, dict):
                continue
            for field_name in ("model", "effort"):
                key = f"backends.{name}.{field_name}"
                if spec.get(field_name) and key in self.registry.specs:
                    values.setdefault(key, spec[field_name])

    def _migrate_backend_prefs(self) -> None:
        if self.db is None:
            return
        active = self.store.read_active()
        if active and active.migrated_backend_prefs:
            return
        prefs = self._legacy_backend_prefs()
        if not prefs:
            self._mark_prefs_migrated(active)
            return
        values = dict(active.values if active else {})
        self._merge_backend_prefs(values, prefs)
        envelope = active or Envelope(revision=1, confirmed=True, migrated_backend_prefs=True)
        envelope.values = values
        envelope.migrated_backend_prefs = True
        envelope.revision = max(envelope.revision, 1)
        self.store.write_active(envelope)
        try:
            self._apply_values(self.cfg, envelope.values)
        except SettingsError:
            log.exception("backend_prefs migration produced invalid values")
        self._audit("system", "migrate_backend_prefs", list(values), "ok", revision=envelope.revision)

    # --- views -----------------------------------------------------------
    def admin_schema(self) -> dict[str, Any]:
        from .modules import present
        return {
            "schema_version": SCHEMA_VERSION,
            "supervised_restart": supervised_restart_supported(),
            "settings": [schema_entry(spec, self.cfg) for spec in self.registry.admin()],
            **{k: v for module in present(self.cfg) for k, v in module.settings_schema.items()},
        }

    def app_schema(self, key: dict) -> dict[str, Any]:
        scopes = set((key.get("scopes") or "").split()) | set(key.get("scope_set") or [])
        settings = []
        for spec in APP_SPECS:
            entry = schema_entry(spec, self.cfg)
            entry["writable"] = entry["writable"] and all(cap in scopes or cap == "sessions" and "sessions" in scopes
                                                          for cap in spec.capabilities)
            settings.append(entry)
        return {"schema_version": SCHEMA_VERSION, "settings": settings}

    def admin_view(self) -> dict[str, Any]:
        active = self._active()
        pending = self._pending()
        recovery = self.store.read_status()
        settings = []
        for spec in self.registry.admin():
            settings.append(self._setting_view(spec, active, pending))
        revision = active.revision if active else 0
        return {
            "revision": revision,
            "pending_revision": pending.revision if pending else None,
            "confirmed": True if active is None else bool(active.confirmed and not active.unconfirmed),
            "supervised_restart": supervised_restart_supported(),
            "restart_required": self._restart_required(active, pending),
            "recovery": recovery or None,
            "warning": (recovery or {}).get("warning") or None,
            "etag": str(revision),
            "settings": settings,
        }

    def _restart_required(self, active: Envelope | None, pending: Envelope | None) -> bool:
        """True when a pending file exists or confirmed restart keys differ from this process."""
        if pending is not None:
            return True
        for spec in self.registry.writable_admin():
            if spec.apply_mode != "daemon_restart":
                continue
            if active is not None and spec.key in active.values:
                target = active.values[spec.key]
            else:
                target = self.inherited.get(spec.key, spec.default)
            try:
                applied = spec.getter(self.cfg)
            except Exception:
                return True
            if applied != target:
                return True
        return False

    def app_view(self, app_id: str, key: dict) -> dict[str, Any]:
        envelope = self._app_envelope(app_id)
        settings = []
        for spec in APP_SPECS:
            settings.append(self._app_setting_view(spec, envelope, key))
        return {
            "revision": envelope.revision,
            "etag": str(envelope.revision),
            "settings": settings,
        }

    def _setting_view(self, spec: SettingSpec, active: Envelope | None, pending: Envelope | None) -> dict[str, Any]:
        inherited = self.inherited.get(spec.key, spec.default)
        configured = None
        source = self.sources.get(spec.key, "default")
        if spec.apply_mode == "installer_only":
            return {
                **schema_entry(spec, self.cfg),
                "configured": None,
                "effective": None,
                "inherited": None,
                "pending": None,
                "source": "file",
                "capped_by": None,
                "guidance": "managed in local configuration",
            }
        if active and spec.key in active.values:
            configured = active.values[spec.key]
            source = "managed"
        effective = spec.getter(self.cfg)
        pending_value = pending.values.get(spec.key) if pending else None
        if pending and spec.key in pending.values and pending.values[spec.key] != effective:
            # pending only differs for restart-required keys not yet in the process
            pass
        return {
            **schema_entry(spec, self.cfg),
            "configured": redact_value(spec.key, spec, configured),
            "effective": redact_value(spec.key, spec, effective),
            "inherited": redact_value(spec.key, spec, inherited),
            "pending": redact_value(spec.key, spec, pending_value) if pending and spec.key in pending.values
            and spec.apply_mode == "daemon_restart" else None,
            "source": source,
            "capped_by": None,
            "available": spec_available(self.cfg, spec),
        }

    def _app_setting_view(self, spec: SettingSpec, envelope: AppEnvelope, key: dict) -> dict[str, Any]:
        configured = envelope.values.get(spec.key, spec.default)
        effective, capped_by = self._effective_app_value(spec, configured, key)
        return {
            **schema_entry(spec, self.cfg),
            "configured": configured,
            "effective": effective,
            "inherited": spec.default,
            "pending": None,
            "source": "app" if spec.key in envelope.values else "default",
            "capped_by": capped_by,
        }

    def _effective_app_value(self, spec: SettingSpec, configured: Any, key: dict) -> tuple[Any, str | None]:
        if spec.key == KEY_APP_CAPABILITIES and configured is None:
            # Unset means everything the owner granted this token, never more than its scopes allow.
            return sorted(self._allowed_app_capabilities(key)), None
        if configured is None:
            return configured, None
        checks = {
            KEY_APP_MAX_TURNS: lambda: self._capped_value(configured, self.cfg.max_turns, "sessions.max_turns"),
            KEY_APP_MAX_COMPLETION_TOKENS: lambda: self._capped_value(
                configured, self.cfg.max_completion_tokens, "sessions.max_completion_tokens"),
            KEY_APP_CAPABILITIES: lambda: self._filtered_capabilities(configured, key),
            KEY_APP_DEFAULT_BACKEND: lambda: self._policy_checked_backend(configured, key),
            KEY_APP_DEFAULT_MODEL: lambda: self._policy_checked_model(configured, key),
        }
        check = checks.get(spec.key)
        result = check() if check is not None else None
        return result if result is not None else (configured, None)

    @staticmethod
    def _capped_value(configured: Any, cap: int, cap_name: str) -> tuple[Any, str] | None:
        if int(configured) > cap:
            return cap, cap_name
        return None

    def _filtered_capabilities(self, configured: Any, key: dict) -> tuple[Any, str] | None:
        allowed = self._allowed_app_capabilities(key)
        filtered = [item for item in configured if item in allowed]
        if filtered != list(configured):
            return filtered, "capabilities"
        return None

    def _policy_checked_backend(self, configured: Any, key: dict) -> tuple[Any, str] | None:
        if configured and not self._backend_allowed(key, configured):
            return "", "provider_policy"
        return None

    def _policy_checked_model(self, configured: Any, key: dict) -> tuple[Any, str | None] | None:
        if not configured:
            return None
        configured_backend = self._app_envelope(key["id"]).values.get(KEY_APP_DEFAULT_BACKEND)
        if configured_backend:
            backend, backend_cap = self._effective_app_value(
                self.registry.get(KEY_APP_DEFAULT_BACKEND), configured_backend, key,
            )
            if not backend:
                return "", backend_cap
        else:
            backend = "local" if self.cfg.modules.local_model else ""
        return self._model_allowed_for_backend(configured, key, backend)

    def _model_allowed_for_backend(self, configured: Any, key: dict, backend: str) -> tuple[Any, str] | None:
        if backend == "local" and configured not in self.cfg.models:
            return "", "models"
        if backend and backend != "local":
            cred = self.db.credentials.app_provider_credential(key["id"], backend) if self.db else None
            if cred and cred.get("models") and configured not in cred["models"]:
                return "", "provider_policy"
        return None

    def _allowed_app_capabilities(self, key: dict) -> set[str]:
        scopes = set((key.get("scopes") or "").split()) | set(key.get("scope_set") or [])
        allowed = set()
        mapping = {
            "web": ("sessions", "web"),
            "search": ("sessions", "search"),
            "remote_control": ("remote_control", "remote_control"),
        }
        from .modules import present
        for module in present(self.cfg):  # an add-on's capability needs its scope and its switch
            mapping.update({cap: (scope, module.switches[0]) for cap, scope in module.app_capabilities.items()})
        for cap, (scope, module) in mapping.items():
            if scope in scopes and module_installed_or_effective(self.cfg, module):
                allowed.add(cap)
        return allowed

    def _backend_allowed(self, key: dict, backend: str) -> bool:
        if backend == "local":
            return bool(self.cfg.modules.local_model and self.cfg.models)
        if backend not in self.cfg.backends or not self.cfg.backends[backend].enabled:
            return False
        # A kind: cli backend is invisible to every App until the owner grants it, managed or not (#168).
        needs_grant = self.cfg.backends[backend].is_cli
        if self.db is None:
            return not needs_grant
        if not needs_grant and not self.db.credentials.app_provider_managed(key["id"]):
            return True
        return self.db.credentials.app_provider_credential(key["id"], backend) is not None

    # --- mutate ----------------------------------------------------------
    def validate_admin(self, changes: dict[str, Any], revision: int | None, actor: dict | None = None) -> Plan:
        return self._plan_admin(changes, revision, persist=False, apply=False, actor=actor)

    def patch_admin(self, changes: dict[str, Any], revision: int | None, dry_run: bool = False,
                    actor: dict | None = None) -> dict[str, Any]:
        plan = self._plan_admin(changes, revision, persist=not dry_run, apply=not dry_run, actor=actor)
        body = plan.as_dict(self.registry)
        if dry_run:
            body["dry_run"] = True
            return body
        return self._with_admin_view(body)

    def _with_admin_view(self, body: dict[str, Any]) -> dict[str, Any]:
        view = self.admin_view()
        body.update({k: view[k] for k in ADMIN_VIEW_KEYS})
        body["settings"] = view["settings"]
        return body

    def rollback(self, revision: int | None, dry_run: bool = False, actor: dict | None = None) -> dict[str, Any]:
        with self.store.lock():
            old = self._overlay_state()
            if old.lkg is None:
                raise SettingsError(409, "no previous confirmed generation to restore", "nothing_to_rollback")
            if revision is not None and old.active and revision != old.active.revision:
                raise SettingsError(409, f"configuration revision {revision} is stale; current revision is {old.active.revision}",
                                    "revision_conflict",
                                    details={"expected_revision": revision, "current_revision": old.active.revision})
            candidate = effective_candidate(old.active, old.pending)
            changes: dict[str, Any] = {key: old.lkg.values.get(key) for key in set(candidate) | set(old.lkg.values)}
            if dry_run:
                plan = self._plan_admin(changes, old.active.revision if old.active else 0,
                                        persist=False, apply=False, actor=actor)
                return {**plan.as_dict(self.registry), "dry_run": True}
            current_revision = old.active.revision if old.active else 0
            new = next_overlay(
                old,
                OverlayRequest(action="rollback", next_revision=current_revision + 1, now=time.time()),
                self._apply_mode,
            )
            live_applied: list[tuple[SettingSpec, Any, Any]] = []
            committed = False
            try:
                self._commit_overlay(old, new)
                committed = True
                if new.active is not None:
                    self._apply_rollback_live(new, live_applied)
                self._audit(_actor_kind(actor), "rollback", list(changes), "ok",
                            revision=new.active.revision if new.active else current_revision, actor=actor)
                plan = Plan(revision=current_revision,
                            target_revision=new.active.revision if new.active else current_revision)
                return self._with_admin_view(plan.as_dict(self.registry))
            except OverlayCrash:
                raise
            except Exception as e:
                self._undo_failed_apply(live_applied, committed, old.active, old.pending,
                                        "failed to restore managed-config after rollback live-hook failure")
                self._audit(_actor_kind(actor), "live_hook_rollback", list(changes), "failure",
                            revision=current_revision, actor=actor, extra={"reason": str(e)})
                if isinstance(e, SettingsError):
                    raise
                raise SettingsError(500, f"failed to apply configuration: {e}", "apply_failed") from e

    def _undo_failed_apply(self, live_applied: list[tuple[SettingSpec, Any, Any]], committed: bool,
                           previous_active: Envelope | None, previous_pending: Envelope | None,
                           restore_failure: str) -> None:
        """Undo live hooks in reverse order, then put the previous managed files back if they were replaced."""
        for spec, old_val, new_val in reversed(live_applied):
            try:
                spec.setter(self.cfg, old_val)
                if spec.live_undo and self.manager is not None:
                    spec.live_undo(self.manager, new_val, old_val)
            except Exception:
                log.exception("failed to undo live hook for %s", spec.key)
        if not committed:
            return
        try:
            if previous_active is not None and (previous_active.revision or previous_active.values):
                self.store.write_active(previous_active)
            else:
                self.store._unlink(self.store.active_path)
            if previous_pending is not None:
                self.store.write_pending(previous_pending)
            else:
                self.store.clear_pending()
        except Exception:
            log.exception(restore_failure)

    def _apply_rollback_live(self, new: OverlayState,
                             live_applied: list[tuple[SettingSpec, Any, Any]]) -> None:
        new_values = new.active.values if new.active is not None else {}
        for spec in self.registry.writable_admin():
            if spec.apply_mode != "live":
                continue
            previous = spec.getter(self.cfg)
            target = new_values[spec.key] if spec.key in new_values else self.inherited.get(spec.key, spec.default)
            if previous == target:
                continue
            spec.setter(self.cfg, target)
            live_applied.append((spec, previous, target))
            if spec.live_apply and self.manager is not None:
                spec.live_apply(self.manager, previous, target)

    def request_restart(self, revision: int | None, actor: dict | None = None) -> dict[str, Any]:
        if not supervised_restart_supported():
            raise SettingsError(
                409,
                "this process is not supervised; stop it yourself and start it again with python -m harness "
                "or the installed supervisor",
                "restart_not_supervised",
                details={"manual": "Stop this process, then start the installed supervisor or run python -m harness."},
            )
        with self.store.lock():
            old = self._overlay_state()
            pending = old.pending
            active = old.active
            target = pending or active
            if target is None:
                raise SettingsError(409, "there is no managed configuration to restart into", "nothing_to_restart")
            if revision is not None and pending and revision not in (pending.revision, active.revision if active else None):
                raise SettingsError(409, f"configuration revision {revision} is stale; current revision is {active.revision if active else 0}",
                                    "revision_conflict",
                                    details={"expected_revision": revision,
                                             "current_revision": pending.revision})
            new = next_overlay(old, OverlayRequest(action="confirm_restart", now=time.time()), self._apply_mode)
            if pending is not None:
                self._commit_overlay(old, new, boot_tried=False)
            fallback_revision = active.revision if active else 0
            target_revision = new.active.revision if new.active else fallback_revision
            self._audit(_actor_kind(actor), "restart", [], "ok", revision=target_revision, actor=actor)
            self._restarting = True
        return {"accepted": True, "target_revision": target_revision, "status": "restarting"}

    def _plan_admin(self, changes: dict[str, Any], revision: int | None, persist: bool, apply: bool,
                    actor: dict | None) -> Plan:
        if not isinstance(changes, dict):
            raise SettingsError(400, "changes must be an object", "invalid_request")
        with self.store.lock():
            old = self._overlay_state()
            active_file = old.active
            pending = old.pending
            current_revision = active_file.revision if active_file is not None else 0
            if revision is not None and revision != current_revision:
                self._audit_refusal(_actor_kind(actor), "revision_conflict", changes, current_revision, actor)
                raise SettingsError(
                    409,
                    f"configuration revision {revision} is stale; current revision is {current_revision}",
                    "revision_conflict",
                    details={"expected_revision": revision, "current_revision": current_revision},
                )
            parsed, errors = self._parse_admin_changes(changes)
            plan = Plan(revision=current_revision, target_revision=current_revision + 1, errors=errors)
            if errors:
                self._audit_refusal(_actor_kind(actor), "validate", changes, current_revision, actor, errors)
                raise SettingsError(400, INVALID_CONFIG, "validation_error", keys=errors)

            self._classify_changes(plan, parsed)
            candidate_cfg = copy_cfg(self.cfg)
            apply_values = dict(apply_changes(effective_candidate(active_file, pending), parsed))
            for key, value in parsed.items():
                if value is RESET:
                    apply_values[key] = RESET
            try:
                self._apply_values(candidate_cfg, apply_values)
            except SettingsError as e:
                plan.errors = e.keys
                raise
            self._check_cross_field(candidate_cfg, plan)
            if not persist:
                return plan
            self._persist_plan(old, plan, parsed, apply, actor)
            return plan

    def _classify_changes(self, plan: Plan, parsed: dict[str, Any]) -> None:
        for key, value in parsed.items():
            spec = self.registry.get(key)
            before = spec.getter(self.cfg)
            if value is RESET:
                after = self.inherited.get(key, spec.default)
                action = "reset"
            else:
                after = value
                action = "set"
            change = Change(key=key, before=before, after=after, apply=spec.apply_mode, action=action)
            plan.changes.append(change)
            if spec.apply_mode == "daemon_restart":
                plan.pending.append(change)
                plan.restart_required = True
            else:
                plan.live.append(change)

    def _check_cross_field(self, candidate_cfg: Config, plan: Plan) -> None:
        # Include the inherited post-reset value so cross-field checks see the
        # generation that would actually run, not the pre-reset overlay left on cfg.
        proposed_applied = {change.key: change.after for change in plan.changes}
        cross = []
        for validator in self.registry.validators:
            cross.extend(validator(candidate_cfg, proposed_applied))
        for validator in self.registry.change_validators:
            cross.extend(validator(candidate_cfg, proposed_applied))
        if cross:
            keys = {item["key"]: {"code": item["code"], "message": item["message"]} for item in cross}
            raise SettingsError(400, INVALID_CONFIG, "validation_error", keys=keys)

    def _persist_plan(self, old: OverlayState, plan: Plan, parsed: dict[str, Any], apply: bool,
                      actor: dict | None) -> None:
        live_applied: list[tuple[SettingSpec, Any, Any]] = []
        committed = False
        try:
            new = next_overlay(
                old,
                OverlayRequest(
                    action="patch",
                    changes=parsed,
                    next_revision=plan.target_revision,
                    now=time.time(),
                    migrated_backend_prefs=True,
                ),
                self._apply_mode,
            )
            if new.pending is not None:
                plan.restart_required = True
            self._commit_overlay(old, new)
            committed = True
            if apply:
                self._apply_live_changes(plan, live_applied)
            self._audit(_actor_kind(actor), "patch", [c.key for c in plan.changes], "ok",
                        revision=plan.target_revision, actor=actor,
                        extra={"changes": plan.as_dict(self.registry)["changes"]})
        except OverlayCrash:
            raise
        except Exception as e:
            self._undo_failed_apply(live_applied, committed, old.active, old.pending,
                                    "failed to restore managed-config after live-hook failure")
            self._audit(_actor_kind(actor), "live_hook_rollback", [c.key for c in plan.changes], "failure",
                        revision=plan.revision, actor=actor, extra={"reason": str(e)})
            if isinstance(e, SettingsError):
                raise
            raise SettingsError(500, f"failed to apply configuration: {e}", "apply_failed") from e

    def _apply_live_changes(self, plan: Plan, live_applied: list[tuple[SettingSpec, Any, Any]]) -> None:
        for change in plan.live:
            spec = self.registry.get(change.key)
            previous = spec.getter(self.cfg)
            target = self.inherited.get(change.key, spec.default) if change.action == "reset" else change.after
            spec.setter(self.cfg, target)
            live_applied.append((spec, previous, target))
            if spec.live_apply and self.manager is not None:
                spec.live_apply(self.manager, previous, target)

    def _parse_admin_changes(self, changes: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict]]:
        parsed: dict[str, Any] = {}
        errors: dict[str, dict] = {}
        for key, value in changes.items():
            spec = self.registry.specs.get(key)
            if spec is None:
                errors[key] = _unknown_setting(key)
                continue
            if spec.scope != "admin":
                errors[key] = {"code": "forbidden_key", "message": "app settings cannot be written on the owner API"}
                continue
            if spec.apply_mode == "installer_only" or not spec.writable:
                errors[key] = {"code": "installer_only",
                               "message": "this setting is managed in local configuration"}
                continue
            if not spec_available(self.cfg, spec) and value not in (None, False, RESET):
                errors[key] = {"code": "dependency",
                               "message": "this setting is not available for the current profile or modules"}
                continue
            try:
                parsed[key] = parse_value(spec, value)
                if spec.normalize_change and parsed[key] is not RESET:
                    parsed[key] = spec.normalize_change(self.cfg, parsed[key])
            except ValueError as e:
                errors[key] = {"code": "invalid_value", "message": str(e)}
        return parsed, errors

    def _apply_values(self, cfg: Config, values: dict[str, Any]) -> None:
        # Apply onto a copy first. Setters mutate key-by-key; committing only after the
        # whole map validates keeps a failed overlay from leaving keys that LKG restore
        # (or unlink) does not mention.
        candidate = copy_cfg(cfg)
        errors: dict[str, dict] = {}
        parsed_map: dict[str, Any] = {}
        for key, value in values.items():
            error = self._apply_one_value(candidate, key, value, parsed_map)
            if error is not None:
                errors[key] = error
        proposed = {k: v for k, v in values.items() if v is not RESET}
        for validator in self.registry.validators:
            for item in validator(candidate, proposed):
                errors.setdefault(item["key"], {"code": item["code"], "message": item["message"]})
        if errors:
            raise SettingsError(400, INVALID_CONFIG, "validation_error", keys=errors)
        for key, parsed in parsed_map.items():
            self._set_parsed(cfg, key, parsed)

    def _set_parsed(self, cfg: Config, key: str, parsed: Any) -> None:
        spec = self.registry.get(key)
        spec.setter(cfg, self.inherited.get(key, spec.default) if parsed is RESET else parsed)

    def _apply_one_value(self, candidate: Config, key: str, value: Any, parsed_map: dict[str, Any]) -> dict | None:
        spec = self.registry.specs.get(key)
        if spec is None:
            if _dormant_key(self.cfg, key):
                return None  # an absent add-on module's key: kept in the overlay, applied when the module is back
            return _unknown_setting(key)
        if spec.apply_mode == "installer_only":
            return {"code": "installer_only", "message": "installer-only keys cannot be applied"}
        try:
            parsed = parse_value(spec, value)
            parsed_map[key] = parsed
            self._set_parsed(candidate, key, parsed)
        except ValueError as e:
            return {"code": "invalid_value", "message": str(e)}
        return None

    # --- app -------------------------------------------------------------
    def patch_app(self, app_id: str, key: dict, changes: dict[str, Any], revision: int | None,
                  dry_run: bool = False) -> dict[str, Any]:
        if key.get("kind") != "app":
            raise SettingsError(403, "only an app token can change app configuration", "forbidden")
        if key.get("id") != app_id:
            raise SettingsError(403, "an app cannot change another app's configuration", "forbidden")
        if not isinstance(changes, dict):
            raise SettingsError(400, "changes must be an object", "invalid_request")
        envelope = self._app_envelope(app_id)
        if revision is not None and revision != envelope.revision:
            self._audit_refusal("app", "revision_conflict", changes, envelope.revision, key)
            raise SettingsError(
                409,
                f"configuration revision {revision} is stale; current revision is {envelope.revision}",
                "revision_conflict",
                details={"expected_revision": revision, "current_revision": envelope.revision},
            )
        parsed, errors = self._parse_app_changes(key, changes)
        if errors:
            self._audit_refusal("app", "validate", changes, None, key, errors)
            raise SettingsError(400, INVALID_CONFIG, "validation_error", keys=errors)
        plan_changes = []
        new_values = dict(envelope.values)
        for name, value in parsed.items():
            spec = self.registry.get(name)
            before = envelope.values.get(name, spec.default)
            if value is RESET:
                new_values.pop(name, None)
                after = spec.default
                action = "reset"
            else:
                new_values[name] = value
                after = value
                action = "set"
            plan_changes.append({"key": name, "from": before, "to": after if action == "set" else None,
                                 "action": action, "apply": "live"})
        if dry_run:
            return {"revision": envelope.revision, "target_revision": envelope.revision + 1,
                    "dry_run": True, "changes": plan_changes, "restart_required": False}
        envelope.revision += 1
        envelope.values = new_values
        envelope.updated_at = time.time()
        self._save_app_envelope(app_id, envelope)
        self._audit("app", "patch", list(parsed), "ok", revision=envelope.revision, actor=key)
        view = self.app_view(app_id, key)
        view["changes"] = plan_changes
        return view

    def _parse_app_changes(self, key: dict, changes: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict]]:
        scopes = set((key.get("scopes") or "").split()) | set(key.get("scope_set") or [])
        parsed: dict[str, Any] = {}
        errors: dict[str, dict] = {}
        for name, value in changes.items():
            error = self._parse_app_change(key, scopes, name, value, parsed)
            if error is not None:
                errors[name] = error
        return parsed, errors

    def _parse_app_change(self, key: dict, scopes: set[str], name: str, value: Any,
                          parsed: dict[str, Any]) -> dict | None:
        spec = self.registry.specs.get(name)
        if spec is None or spec.scope != "app":
            return _unknown_setting(name)
        if any(cap not in scopes for cap in spec.capabilities):
            return {"code": "missing_capability", "message": f"this token lacks {', '.join(spec.capabilities)}"}
        try:
            parsed[name] = parse_value(spec, value)
        except ValueError as e:
            return {"code": "invalid_value", "message": str(e)}
        return self._app_policy_errors(spec, parsed[name], key)

    def _app_policy_errors(self, spec: SettingSpec, value: Any, key: dict) -> dict | None:
        if value is RESET or value in (None, "", []):
            return None
        if spec.key == KEY_APP_DEFAULT_BACKEND:
            if not self._backend_allowed(key, str(value)):
                return {"code": "dependency", "message": "this app cannot select that backend"}
        if spec.key == "app.default_effort" and value not in ("", *("low", "medium", "high")):
            return {"code": "invalid_value", "message": "effort must be inherit-empty, low, medium, or high"}
        if spec.key == KEY_APP_CAPABILITIES:
            allowed = self._allowed_app_capabilities(key)
            extra = [item for item in value if item not in allowed]
            if extra:
                return {"code": "dependency",
                        "message": f"capabilities {extra} are not granted, installed, and allowed"}
        if spec.key == "app.notify.completion" and value not in ("inherit", "never"):
            return {"code": "invalid_value", "message": "completion notifications must be inherit or never"}
        return None

    def delete_app(self, app_id: str) -> None:
        if self.db is None:
            return
        self.db.apps.delete_app_settings(app_id)

    def app_defaults(self, key: dict | None) -> dict[str, Any]:
        if not key or key.get("kind") != "app":
            return {}
        envelope = self._app_envelope(key["id"])
        out = {}
        for spec in APP_SPECS:
            configured = envelope.values.get(spec.key, spec.default)
            effective, _ = self._effective_app_value(spec, configured, key)
            out[spec.key] = effective
        return out

    def app_defaults_for_session(self, session: dict) -> dict[str, Any]:
        """Live app settings while the token is active; snapshot only after revoke/delete."""
        app_id = session.get("app_id") or ""
        if not app_id or self.db is None:
            return {}
        key = self.db.credentials.get_api_key(app_id)
        snapshot = session.get("app_defaults") if isinstance(session.get("app_defaults"), dict) else {}
        if use_live_app_settings(key):
            return self.app_defaults(key)
        return frozen_app_defaults(snapshot)

    def session_budgets(self, app_key: dict | None, session: dict | None = None) -> tuple[int, int]:
        turns = self.cfg.max_turns
        tokens = self.cfg.max_completion_tokens
        if session is not None:
            defaults = self.app_defaults_for_session(session)
        elif app_key and app_key.get("kind") == "app":
            defaults = self.app_defaults(app_key)
        else:
            defaults = {}
        if defaults.get(KEY_APP_MAX_TURNS) is not None:
            turns = int(defaults[KEY_APP_MAX_TURNS])
        if defaults.get(KEY_APP_MAX_COMPLETION_TOKENS) is not None:
            tokens = int(defaults[KEY_APP_MAX_COMPLETION_TOKENS])
        return turns, tokens

    # --- persistence helpers --------------------------------------------
    def _active(self) -> Envelope | None:
        try:
            return self.store.read_active()
        except ManagedConfigError:
            return None

    def _pending(self) -> Envelope | None:
        try:
            return self.store.read_pending()
        except ManagedConfigError:
            return None

    def _app_envelope(self, app_id: str) -> AppEnvelope:
        if self.db is None:
            return AppEnvelope()
        row = self.db.apps.get_app_settings(app_id)
        if not row:
            return AppEnvelope()
        return AppEnvelope(schema_version=row.get("schema_version", SCHEMA_VERSION),
                           revision=int(row.get("revision") or 0),
                           values=dict(row.get("values") or {}),
                           updated_at=float(row.get("updated_at") or 0))

    def _save_app_envelope(self, app_id: str, envelope: AppEnvelope) -> None:
        assert self.db is not None, "App settings are stored in the database"
        self.db.apps.set_app_settings(app_id, envelope.revision, envelope.values)

    def _audit_refusal(self, actor_kind: str, action: str, changes: dict[str, Any], revision: int | None,
                       actor: dict | None, errors: dict[str, dict] | None = None) -> None:
        """Audit a refused change with the settings it names. Its other names are only counted, and so are the owner's
        settings when an App names them."""
        specs = self.registry.specs
        known = [name for name in changes if name in specs and (actor_kind != "app" or specs[name].scope == "app")]
        extra = None
        if errors is not None:
            extra = {"keys": {name: _shown_error(errors[name]) for name in known if name in errors}}
        self._audit(actor_kind, action, known, "failure", revision=revision, actor=actor, extra=extra,
                    unknown_keys=len(changes) - len(known))

    def _audit(self, actor_kind: str, action: str, keys: list[str], result: str, revision: int | None = None,
               actor: dict | None = None, extra: dict | None = None, unknown_keys: int = 0) -> None:
        record = {
            "ts": time.time(),
            "actor_kind": actor_kind,
            "actor_id": (actor or {}).get("id") or "",
            "action": action,
            "keys": [key for key in keys if not looks_hidden(key, self.registry.specs.get(key))],
            "result": result,
            "revision": revision,
        }
        if unknown_keys:
            record["unknown_keys"] = unknown_keys
        if extra:
            safe = dict(extra)
            if "changes" in safe:
                safe["changes"] = [
                    {**row, "from": None if row['key'] == 'remote_control.discovery.roots' or looks_hidden(row["key"], self.registry.specs.get(row["key"])) else row.get("from"),
                     "to": None if row['key'] == 'remote_control.discovery.roots' or looks_hidden(row["key"], self.registry.specs.get(row["key"])) else row.get("to")}
                    for row in safe["changes"]
                ]
            record["extra"] = safe
        line = _audit_line(record)
        try:
            self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        except OSError:
            log.warning("could not write config audit log")


def _audit_line(record: dict[str, Any]) -> str:
    """The record as one line of at most AUDIT_LINE_BYTES (ASCII, so characters are bytes). A longer one loses what the
    change held, and then the names if they alone are over."""
    not_shown = f"over {AUDIT_LINE_BYTES} bytes"
    for smaller in ({}, {"extra": {"not_shown": not_shown}}, {"keys": [], "extra": {"not_shown": not_shown}}):
        line = json.dumps({**record, **smaller}, sort_keys=True) + "\n"
        if len(line) <= AUDIT_LINE_BYTES:
            break
    return line


def _actor_kind(actor: dict | None) -> str:
    if not actor:
        return "owner"
    return str(actor.get("kind") or "owner")


def _clone(value: Any) -> Any:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    return value


def _load_yaml_files(config_dir: Path | None) -> dict[str, dict]:
    if config_dir is None:
        return {}
    config_dir = Path(config_dir)
    files = {}
    mapping = {"base": "harness.yaml", "local": "harness.local.yaml", "profile": "profile.yaml"}
    for name, filename in mapping.items():
        path = config_dir / filename
        if not path.is_file():
            files[name] = {}
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            data = {}
        files[name] = data if isinstance(data, dict) else {}
    return files


def _dormant_key(cfg: Config, key: str) -> bool:
    """A key under an add-on module's switch (``images.*``) while that module is absent: uninstalling a module or
    moving to the service profile must not quarantine an overlay that still carries its settings."""
    from .config import CORE_MODULE_NAMES, MODULE_NAMES
    from .modules import absent_switches
    addons = tuple(name for name in MODULE_NAMES if name not in CORE_MODULE_NAMES)
    return key.split(".", 1)[0] in absent_switches(cfg, addons)


def module_installed_or_effective(cfg: Config, name: str) -> bool:
    installed = getattr(cfg, "installed", None)
    if installed is not None and hasattr(installed, name):
        return bool(getattr(installed, name) or getattr(cfg.modules, name, False))
    return bool(getattr(cfg.modules, name, False))


def raise_as_harness(error: SettingsError):
    from .manager import HarnessError
    exc = HarnessError(error.status, str(error), error.code)
    exc.keys = error.keys
    exc.details = error.details
    return exc


def schedule_exit() -> None:
    """Ask this process to exit after the HTTP response is flushed. The supervisor restarts it."""
    def _die():
        time.sleep(0.4)
        os.kill(os.getpid(), getattr(signal, "SIGTERM", signal.SIGINT))
    threading.Thread(target=_die, name="supervised-restart", daemon=True).start()
