"""Public status, notices, and billing decisions for hosted CLI backends."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import tool_profiles

EFFORTS = ("low", "medium", "high")
PREFS_KEY = "backend_prefs"
# Few currently popular CLI model ids per hosted backend. The PWA offers these plus a Custom field.
POPULAR_MODELS = {
    "claude": (
        ("claude-opus-5", "Opus 5"),
        ("claude-sonnet-5", "Sonnet 5"),
        ("claude-haiku-4-5", "Haiku 4.5"),
    ),
    "codex": (
        ("gpt-5.6-sol", "GPT-5.6 Sol"),
        ("gpt-5.6-terra", "GPT-5.6 Terra"),
        ("gpt-5.6-luna", "GPT-5.6 Luna"),
    ),
    "cursor": (
        ("cursor-grok-4.6-high", "Grok 4.6"),
        ("composer-2.5-fast", "Composer 2.5"),
        ("muse-spark-1.3-high", "Muse Spark 1.3"),
    ),
}


# Settings → Backends for a kind: cli backend (#168 Q8, Q5), unless its config gives a card_note.
CLI_CARD_NOTE = ("Runs without asking for approval inside its sandbox. Uses the local model, which is much weaker "
                 "than the hosted backends. Usage is not reported.")
CLI_LOGIN_NOTE = "No login needed (local model)"


def billing_warning(cfg, limits: dict | None = None, using_api_key: bool = False) -> str:
    limits = limits or {}
    status = str(limits.get("status") or "").lower()
    if using_api_key:
        return "This run is using an API key and may incur provider API charges."
    if cfg.billing == "credits" or limits.get("isUsingOverage") or "credit" in status or "overage" in status:
        return "Programmatic usage is drawing from separate credits or overage and may incur provider charges."
    return ""


def notice(name: str, cfg, limits: dict | None = None) -> str:
    base = (f"Runs the unmodified {name.title()} CLI programmatically on this user's machine. "
            "Use must follow the provider's terms; each user signs in and is responsible for usage. ")
    warning = billing_warning(cfg, limits)
    billing = warning or "Current configuration treats usage as part of the subscription; reported cost is an estimate."
    return base + billing + " An API key can be configured as the default or limit fallback."


def _volume_exists(volume: str) -> bool:
    try:
        result = subprocess.run(["docker", "volume", "inspect", volume], capture_output=True, timeout=30,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _probe_subscription(name: str, cfg, app_id: str = "", end_user: str = "") -> bool:
    from . import cli_domains
    commands = {
        "claude": ["claude", "auth", "status"],
        "codex": ["codex", "login", "status"],
        "cursor": ["agent", "status"],
    }
    if name not in commands:
        return False
    if not end_user and cli_domains.unnamed_disabled(cfg, [cli_domains.login_volume(name, cfg, app_id)]):
        return False  # a disabled backend with no volume (#893): Docker is not asked about the name it derives
    # An end user's own login (#365) and an App's (#371): don't create the volume just to find it empty.
    if end_user and not _volume_exists(cli_domains.end_user_volume(name, app_id, end_user)):
        return False
    if not end_user and app_id and cli_domains.needs_app_login(name) and not _volume_exists(cli_domains.login_volume(name, cfg, app_id)):
        return False
    from .sandbox import cli_network_problem
    if cli_network_problem(cfg.network, f"backends.{name}.network") is not None:   # no probe container on a network that is not isolated
        return False
    command = ["docker", "run", "--rm", "--network", cfg.network,
               "-e", f"HTTPS_PROXY={cfg.proxy}", "-e", "NODE_USE_ENV_PROXY=1",
               *cli_domains.probe_args(name, cfg, app_id, end_user), cfg.image, *commands[name]]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    if name == "claude":
        try:
            return bool(json.loads(result.stdout).get("loggedIn"))
        except (ValueError, AttributeError):
            return False
    return "not logged in" not in result.stdout.lower()


_AUTH_TTL = 45.0
_auth_cache: dict[tuple[str, str], tuple[float, bool]] = {}


def _subscription_status(name: str, cfg, app_id: str = "") -> bool:
    """Whether the login a session of this domain would use is signed in. Only Codex's login differs per App."""
    from . import cli_domains
    login_app = app_id if cli_domains.needs_app_login(name) else ""
    key = (str(getattr(cfg, "volume", "")), name, login_app)
    now = time.time()
    cached = _auth_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    ok = _probe_subscription(name, cfg, login_app) if login_app else _probe_subscription(name, cfg)
    _auth_cache[key] = (now + _AUTH_TTL, ok)
    return ok


def app_login_ready(name: str, cfg, app_id: str) -> bool:
    """For starting an App session on a CLI whose login is per App: a cached login stands, but a cached "not logged
    in" is probed again, so a session right after the owner's `login.ps1 -App` isn't refused for the cache's TTL."""
    key = (str(getattr(cfg, "volume", "")), name, app_id)
    now = time.time()
    cached = _auth_cache.get(key)
    if cached and cached[0] > now and cached[1]:
        return True
    ok = _probe_subscription(name, cfg, app_id)
    _auth_cache[key] = (now + _AUTH_TTL, ok)
    return ok


_eu_cache: dict[tuple[str, str, str], float] = {}  # (backend, app, end user) -> until when "signed in" stands


def end_user_login_ready(name: str, cfg, app_id: str, end_user: str) -> bool:
    """Whether the end user's own login on `name` is signed in (#365). A recent "yes" stands for the TTL; a "no" is
    always probed again, so a session right after the person finishes signing in isn't refused."""
    key = (name, app_id, end_user)
    if _eu_cache.get(key, 0) > time.time():
        return True
    ok = _probe_subscription(name, cfg, app_id, end_user)
    if ok:
        _eu_cache[key] = time.time() + _AUTH_TTL
    else:
        _eu_cache.pop(key, None)
    return ok


def forget_end_user_login(name: str, app_id: str, end_user: str) -> None:
    _eu_cache.pop((name, app_id, end_user), None)


def token_login(name: str, cfg, app_id: str = "") -> bool | None:
    """Claude's subscription login when the owner's token is configured (#390), else None. Sessions then authenticate
    with the token and mount no login volume, so the volume probe says nothing: Web and the Apps in oauth_token_apps
    are logged in while the token is present and its `.expires` date is readable, valid and not past; any other App
    is refused the subscription. Fails closed: a token file whose expiry is missing, unreadable or malformed is no
    login, so an expired token can't look signed in once its sidecar goes away."""
    from . import claude_token
    path = getattr(cfg, "oauth_token_file", "") if name == "claude" else ""
    if not path:
        return None
    if not claude_token.uses_token(cfg, app_id, ""):
        return False
    left = claude_token.days_left(path)
    return left is not None and left >= 0 and bool(claude_token.read_token(path))


def subscription_status(name: str, cfg, app_id: str = "") -> bool:
    token = token_login(name, cfg, app_id)
    if token is not None:
        return token
    from . import cli_domains
    login_app = app_id if cli_domains.needs_app_login(name) else ""
    return _subscription_status(name, cfg, login_app) if login_app else _subscription_status(name, cfg)


def local_view(manager) -> dict:
    available = bool(manager.cfg.modules.local_model and manager.cfg.models)
    return {
        "name": "local", "available": available, "logged_in": available, "auth": "local", "billing": "local",
        "model": manager.cfg.default_model, "effort": "",
        "limits": {}, "today": {}, "week": {}, "notice": "Runs the local model on this server.",
        "billing_warning": "", "api_key_available": False, "app_tools_only": tools_only_supported(manager, "local"),
        "tool_profiles": [tool_profiles.DEFAULT],
    }


def tools_only_supported(manager, name: str) -> bool:
    """Whether this backend can run an App-tools-only session (#329): the local loop, or Claude Code or Codex with
    its MCP server on. The rest refuse with app_tools_only_unsupported."""
    from .policy import TOOLS_ONLY_BACKENDS
    if name == "local":
        return bool(manager.cfg.modules.local_model and manager.cfg.models)
    backend = manager.cfg.backends.get(name)
    return name in TOOLS_ONLY_BACKENDS and backend is not None and bool(backend.mcp)


def _credential_state(cfg, provider_policy: dict | None, check_auth: bool) -> tuple[bool, str, bool]:
    """(allowed, effective auth mode, api key ready) for a backend under an optional app provider policy."""
    if provider_policy and (provider_policy["managed"] or not provider_policy["allowed"]):
        allowed = provider_policy["allowed"]
        effective_auth = provider_policy["policy"] if allowed else "denied"
        key_ready = provider_policy["available"] if provider_policy["credential_source"] == "app_file" else False
        return allowed, effective_auth, key_ready
    # An unauthenticated discovery response must not reveal whether the owner has a key file.
    key_ready = bool(check_auth and cfg.api_key_file and Path(cfg.api_key_file).is_file())
    return True, cfg.auth, key_ready


_route_cache: dict[str, tuple[float, bool]] = {}


def cli_route_status(cfg) -> bool:
    """Whether a kind: cli backend's network and forwarder are up (Q9), cached like a login probe."""
    from .cli_backends import cli_route_ready
    now = time.time()
    cached = _route_cache.get(cfg.network)
    if cached and cached[0] > now:
        return cached[1]
    ok = cli_route_ready(cfg)
    _route_cache[cfg.network] = (now + _AUTH_TTL, ok)
    return ok


def cli_view(manager, name: str, check_auth: bool = True, app_id: str | None = None) -> dict:
    """A kind: cli backend (#168): keyless, on the local model, no login and no usage. Invisible to an App until the
    owner grants it; unavailable while its route to llama-server is missing (Q9) or the local model is off."""
    cfg = manager.cfg.backends[name]
    provider_policy = manager.app_provider_status(app_id, name) if app_id is not None else None
    allowed = provider_policy is None or provider_policy["allowed"]
    ready = bool(manager.cfg.models) and (cli_route_status(cfg) if check_auth else True)
    return {
        "name": name, "kind": "cli", "available": cfg.enabled and allowed and ready, "logged_in": True,
        "auth": "none", "billing": "local", "model": cfg.model, "effort": "",
        "limits": {}, "limits_updated_at": None, "today": {}, "week": {}, "usage_by_source": {},
        "usage_by_profile": {}, "tool_profiles": list(tool_profiles.supported(name, cfg)),
        "provider_policy": provider_policy, "notice": cfg.card_note or CLI_CARD_NOTE, "login_note": CLI_LOGIN_NOTE,
        "billing_warning": "", "api_key_available": False, "app_tools_only": False,
        "popular_models": [{"id": model, "label": model} for model in manager.cfg.models],
    }


def view(manager, name: str, check_auth: bool = True, app_id: str | None = None,
         include_usage: bool = True) -> dict:
    cfg = manager.cfg.backends[name]
    if cfg.is_cli:
        return cli_view(manager, name, check_auth, app_id)
    state = manager.db.usage.get_backend_usage(name)
    now = time.time()
    local_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week = now - 7 * 86400
    provider_policy = manager.app_provider_status(app_id, name) if app_id is not None else None
    allowed, effective_auth, key_ready = _credential_state(cfg, provider_policy, check_auth)
    subscription = (subscription_status(name, cfg, app_id or "")
                    if check_auth and effective_auth not in ("api_key", "denied") else False)
    logged_in = key_ready if effective_auth == "api_key" else subscription
    if effective_auth == "subscription_then_api_key":
        logged_in = subscription or key_ready
    # A CLI whose login can't be shared stays unavailable to an App until the owner logs it in for that App (#371).
    from . import cli_domains
    if app_id and check_auth and cli_domains.needs_app_login(name) and not logged_in:
        allowed = False
    # Machine-wide provider limits may describe another app's isolated key. Managed apps get their own
    # rate-limit events on their sessions instead of this shared cache; public discovery gets no limit data.
    hide_shared_limits = not include_usage or bool(provider_policy and provider_policy["managed"])
    limits = {} if hide_shared_limits else state["data"]
    today = manager.db.usage.usage_tally(name, local_midnight, app_id) if include_usage else {}
    week_tally = manager.db.usage.usage_tally(name, week, app_id) if include_usage else {}
    sources = manager.db.usage.usage_by_source(name, week, app_id) if include_usage else {}
    profiles = manager.db.usage.usage_by_profile(name, week, app_id) if include_usage else {}
    return {
        "name": name, "available": cfg.enabled and allowed, "logged_in": logged_in, "auth": cfg.auth,
        "billing": cfg.billing, "model": cfg.model, "effort": cfg.effort,
        "limits": limits, "limits_updated_at": None if hide_shared_limits else state["updated_at"],
        "today": today, "week": week_tally, "usage_by_source": sources,
        "usage_by_profile": profiles, "tool_profiles": list(tool_profiles.supported(name, cfg)),
        "provider_policy": provider_policy,
        "notice": notice(name, cfg, limits),
        "billing_warning": billing_warning(cfg, limits, effective_auth == "api_key"),
        "api_key_available": key_ready, "app_tools_only": tools_only_supported(manager, name),
        "popular_models": [{"id": model_id, "label": label} for model_id, label in POPULAR_MODELS.get(name, ())],
    }


def _prefs(manager) -> dict:
    raw = manager.db.get_meta(PREFS_KEY)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def apply_prefs(manager) -> None:
    """Overlay Settings → Backends model/effort choices onto the in-memory config."""
    for name, spec in _prefs(manager).items():
        if isinstance(spec, dict):
            _apply_pref(manager, name, spec)


def _apply_pref(manager, name: str, spec: dict) -> None:
    model = str(spec.get("model") or "").strip()[:80]
    effort = str(spec.get("effort") or "").strip()
    if name == "local":
        if model in manager.cfg.models:
            manager.cfg.default_model = model
    elif name in manager.cfg.backends:
        if model and (not manager.cfg.backends[name].is_cli or model in manager.cfg.models):
            manager.cfg.backends[name].model = model
        if effort in EFFORTS:
            manager.cfg.backends[name].effort = effort


def _save_prefs_via_settings(manager, settings, name: str, model: str | None, effort: str | None) -> dict:
    changes = {}
    if name == "local":
        if model is not None:
            changes["backends.local.model"] = model
    elif f"backends.{name}.model" in settings.registry.specs or name in manager.cfg.backends:
        if model is not None:
            changes[f"backends.{name}.model"] = model
        if effort is not None:
            changes[f"backends.{name}.effort"] = effort
    else:
        raise KeyError(name)
    if not changes:
        raise ValueError("set model or effort")
    try:
        settings.patch_admin(changes, settings.admin_view()["revision"])
    except Exception as e:
        from .settings_service import SettingsError
        if isinstance(e, SettingsError):
            raise ValueError(str(e)) from e
        raise
    if name == "local":
        return {"model": manager.cfg.default_model}
    backend = manager.cfg.backends[name]
    return {"model": backend.model, "effort": backend.effort}


def _update_local_pref(manager, spec: dict, model: str | None) -> None:
    if not manager.cfg.modules.local_model:
        raise ValueError("the local model is disabled by this service profile")
    if model is not None:
        model = model.strip()
        if model not in manager.cfg.models:
            raise ValueError(f"unknown model {model!r}; known: {', '.join(manager.cfg.models)}")
        spec["model"] = model
        spec.pop("effort", None)


def _update_hosted_pref(spec: dict, model: str | None, effort: str | None) -> None:
    if model is not None:
        model = model.strip()[:80]
        if not model:
            raise ValueError("model is empty")
        spec["model"] = model
    if effort is not None:
        if effort not in EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
        spec["effort"] = effort


def save_prefs(manager, name: str, model: str | None = None, effort: str | None = None) -> dict:
    """Persist a default model/effort for `name` (`local` or a hosted backend) and apply it now."""
    settings = getattr(manager, "settings", None)
    if settings is not None:
        return _save_prefs_via_settings(manager, settings, name, model, effort)
    prefs = _prefs(manager)
    spec = dict(prefs.get(name) or {})
    if name == "local":
        _update_local_pref(manager, spec, model)
    elif name in manager.cfg.backends:
        _update_hosted_pref(spec, model, effort)
    else:
        raise KeyError(name)
    prefs[name] = spec
    manager.db.set_meta(PREFS_KEY, json.dumps(prefs))
    apply_prefs(manager)
    return spec
