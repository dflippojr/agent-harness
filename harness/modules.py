"""Optional modules: the one registration point between the core and add-on packages (#334, docs/modules.md).

A module is a Python package whose ``MODULE`` attribute is a :class:`Module`. It contributes routes, agent tools,
settings keys, capability entries, CLI rows, doctor checks and lifecycle hooks through that one object; the core
asks this file for them and never imports a module package itself.

Discovery is a configured list: ``module_packages`` in harness.yaml (or profile.yaml). When the key is absent the
list is every package under the ``harness_modules`` namespace, so installing a module is putting its package there
and uninstalling it is taking it away. A module is *present* for a config when its package is discovered and its
first service-profile switch (#26) is installed (``cfg.installed``); an absent module contributes nothing at all.
A present module that is switched off at runtime (``images.enabled: false``) keeps its settings keys, so the owner
can turn it back on, and its routes answer "disabled" as before.

Modules import the core only through this file: the names in ``_PUBLIC`` resolve lazily to the core objects a
module may use. A module never imports another module.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import pkgutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("harness.modules")

NAMESPACE = "harness_modules"
# Where an add-on wheel carries the repository files its package reads (repo_file, scripts/packaging).
REPO_FILES = "_repo_files"

# The core's public interface for modules: name -> (core module, attribute). Resolved on first use, so importing
# harness.modules never drags in the API or the manager.
_PUBLIC = {
    "operation_audit": ("harness.operation_audit", None),
    "audit_context": ("harness.audit_context", None),
    "GpuGuardConfig": ("harness.config", "GpuGuardConfig"),
    "PLEX_TRANSCODES_ALLOWED_MAX": ("harness.config", "PLEX_TRANSCODES_ALLOWED_MAX"),
    "ACTIVE": ("harness.runner", "ACTIVE"),
    "doctor_run": ("harness.doctor", "run"),
    "local_owner": ("harness.local_owner", None),
    "EXPECTED_WAKE_SECONDS": ("harness.local_inference", "EXPECTED_WAKE_SECONDS"),
    "LOW_MEMORY": ("harness.local_inference", "LOW_MEMORY"),
    "UNREACHABLE": ("harness.local_inference", "UNREACHABLE"),
    "PAUSED": ("harness.local_inference", "PAUSED"),
    "WAKING": ("harness.local_inference", "WAKING"),
    "READY": ("harness.local_inference", "READY"),
    "database_reads": ("harness.db", "_reads"),
    "database_writes": ("harness.db", "_writes"),
    "AsyncDatabase": ("harness.db", "AsyncDatabase"),
    "raise_pending_cancel": ("harness.db", "raise_pending_cancel"),  # a loop's check for a cancel an error replaced
    "ModuleStore": ("harness.db", "ModuleStore"),  # a module's own queries on the shared database (#992)
    "sha256_hex": ("harness.digests", "sha256_hex"),
    "GpuExclusive": ("harness.scheduler", "GpuExclusive"),
    "QueueFull": ("harness.scheduler", "QueueFull"),
    "SLEEPING": ("harness.local_inference", "SLEEPING"),
    "UNLOADED": ("harness.local_inference", "UNLOADED"),
    "RemoteControlConfig": ("harness.config", "RemoteControlConfig"),
    "PROJECT_NAME": ("harness.config", "PROJECT_NAME"),
    "Envelope": ("harness.managed_config", "Envelope"),
    "ManagedConfigError": ("harness.managed_config", "ManagedConfigError"),
    "parse_envelope": ("harness.managed_config", "parse_envelope"),
    'RunnerConfig': ('harness.config', 'RunnerConfig'),
    'without_login': ('harness.projects', 'without_login'),
    'ToolOutputConfig': ('harness.config', 'ToolOutputConfig'),
    'runner_compatibility': ('harness.compat', 'runner_compatibility'),
    'PROTOCOLS': ('harness.compat', 'PROTOCOLS'),
    'BUILD_ID': ('harness.compat', 'BUILD_ID'),
    'CLIENT_PROTOCOLS': ('harness.compat', 'CLIENT_PROTOCOLS'),
    'MAC_CLIENT_VERSION': ('harness.compat', 'MAC_CLIENT_VERSION'),
    'compat': ('harness.compat', None),
    'API_VERSION': ('harness.apps', 'API_VERSION'),
    'require_admin': ('harness.admin', 'require_admin'),
    'log_safe': ('harness.api', '_log_safe'),
    'FILE_TOOLS': ('harness.fileops', 'FILE_TOOLS'),
    'MAX_PUT_BYTES': ('harness.fileops', 'MAX_PUT_BYTES'),
    'shell_result': ('harness.tools', 'shell_result'),
    'tool_schemas': ('harness.tools', 'tool_schemas'),
    'ToolOutput': ('harness.verify', 'ToolOutput'),
    'over_harness_limit': ('harness.verify', 'over_harness_limit'),
    'run_verify': ('harness.verify', 'run_verify'),
    'RunnerError': ('harness.runner_contract', 'RunnerError'),
    'RunnerOffline': ('harness.runner_contract', 'RunnerOffline'),
    'RemoteWorkspaceContract': ('harness.runner_contract', 'RemoteWorkspace'),
    "MemoryLibraryConfig": ("harness.config", "MemoryLibraryConfig"),
    "first_part": ("harness.fileops", "first_part"),
    "truncate_middle": ("harness.fileops", "truncate_middle"),
    "card_diff": ("harness.fileops", "card_diff"),
    "MAX_CARD_DIFF_CHARS": ("harness.fileops", "MAX_CARD_DIFF_CHARS"),
    "file_state": ("harness.fileops", "file_state"),
    "split_file_lines": ("harness.fileops", "split_file_lines"),
    "file_diff": ("harness.fileops", "file_diff"),
    "replace_file_spans": ("harness.fileops", "replace_file_spans"),
    "FileOps": ("harness.fileops", "FileOps"),
    "normalize_path": ("harness.fileops", "normalize_path"),
    "refuse_nul": ("harness.fileops", "refuse_nul"),
    "with_png_ending": ("harness.fileops", "with_png_ending"),
    "write_text_within": ("harness.fileops", "write_text_within"),
    "write_bound_within": ("harness.fileops", "write_bound_within"),
    "require_bound_writes": ("harness.fileops", "require_bound_writes"),
    "HomelabConfig": ("harness.config", "HomelabConfig"),
    "app_allows": ("harness.settings", "app_allows"),
    "SkillsConfig": ('harness.config', 'SkillsConfig'),
    "ModelConfig": ('harness.config', 'ModelConfig'),
    "resolve_path": ('harness.fileops', 'resolve_path'),
    "contained": ('harness.storage', 'contained'),
    "is_reparse_point": ('harness.storage', 'is_reparse_point'),
    "default_chat": ('harness.llm', 'chat'),
    "Completion": ('harness.llm', 'Completion'),

    "Config": ("harness.config", "Config"),
    "validate_mcp_servers": ("harness.mcp_config", "validate_servers"),
    "ImagesConfig": ("harness.config", "ImagesConfig"),
    "DEFAULT_IMAGES_MODELS_DIR": ("harness.config", "DEFAULT_IMAGES_MODELS_DIR"),
    "load_config": ("harness.config", "load"),
    "module_effective": ("harness.config", "module_effective"),
    "resolve_images_models_dir": ("harness.config", "resolve_images_models_dir"),
    "check_member_key_dir": ("harness.config", "check_member_key_dir"),
    "Database": ("harness.db", "Database"),
    "SEARCH_TOOLS": ("harness.search_index", "SEARCH_TOOLS"),
    "restrict_app_id": ("harness.search_index", "restrict_app_id"),
    "session_calling_app": ("harness.search_index", "calling_app"),
    "caller_user_id": ("harness.search_index", "caller_user_id"),
    "readable_session_ids": ("harness.search_index", "readable_session_ids"),
    "untrusted_banner": ("harness.taint", "banner"),
    "scoped_store": ("harness.app_stores", "scoped"),
    "TOOLS_ONLY": ("harness.policy", "TOOLS_ONLY"),
    "misread": ("harness.backends.card_text", "misread"),  # a character that passes for a card's mark or for nothing
    "beside_call": ("harness.backends.cards", "beside_call"),  # what a hosted CLI's approval card says beside the call
    "harness_tool_names": ("harness.policy", "harness_tool_names"),
    "frozen_app_defaults": ("harness.settings", "frozen_app_defaults"),
    "use_live_app_settings": ("harness.settings", "use_live_app_settings"),
    "ToolError": ("harness.fileops", "ToolError"),
    "read_body_limited": ("harness.request_body", "read_limited"),  # a request body up to a size, never past it
    "BodyTooLarge": ("harness.request_body", "BodyTooLarge"),
    "loads_body": ("harness.request_body", "loads_body"),  # a request body's JSON; a lone surrogate is a ValueError
    "whole_number": ("harness.input_values", "whole_number"),  # a number written as text: plain digits, not too many
    "unusable": ("harness.input_values", "unusable"),  # why a decoded JSON value can't be kept and shown
    "BodyList": ("harness.body_fields", "BodyList"),  # a list in a request body, with a greatest length
    "ClosedBody": ("harness.body_fields", "ClosedBody"),  # a body model that refuses unknown keys
    "body_limit": ("harness.body_limit", "body_limit"),  # a route's request body limit, in place of the 1 MiB default
    "JSON_BODY_BYTES": ("harness.request_body", "JSON_BODY_BYTES"),  # a route's body limit unless it sets its own
    "UNAUTHENTICATED_BODY_BYTES": ("harness.request_body", "UNAUTHENTICATED_BODY_BYTES"),  # a no-token route's body
    "compile_pattern": ("harness.pattern_search", "compile_pattern"),  # a model-written pattern, time-limited
    "SearchBudget": ("harness.pattern_search", "Budget"),
    "find_passages": ("harness.pattern_search", "find_passages"),
    "matching_lines": ("harness.pattern_search", "matching_lines"),
    "run_cmd": ("harness.sandbox", "run_cmd"),
    "HarnessError": ("harness.manager", "HarnessError"),
    "normalize_origin": ("harness.origins", "normalize_origin"),  # canonical browser origin, as keys and pairing use it
    "RouteTable": ("harness.api", "RouteTable"),
    "WebSessionResponse": ("harness.api_models", "WebSessionResponse"),
    "documented": ("harness.response_docs", "documented"),  # a route's documentation-only reply model (#1015)
    "response_docs": ("harness.response_docs", None),
    "require_owner": ("harness.api", "require_owner"),
    "app_auth": ("harness.apps", "auth"),
    "calling_app": ("harness.apps", "calling_app"),
    "reaches_web": ("harness.apps", "reaches_web"),
    "SESSIONS_ALL": ("harness.apps", "SESSIONS_ALL"),
    "owner_id": ("harness.api", "owner_id"),
    "SettingSpec": ("harness.settings", "SettingSpec"),
    "Bounds": ("harness.settings", "Bounds"),
    "module_installed": ("harness.settings", "module_installed"),
    "setting_int": ("harness.settings_keys", "_int"),
    "setting_float": ("harness.settings_keys", "_float"),
    "setting_bool": ("harness.settings_keys", "_bool"),
    "setting_hidden": ("harness.settings_keys", "_hidden"),
    "cfg_field": ("harness.settings_keys", "cfg_field"),
    "job_summary": ("harness.job_results", "summary"),
    "parse_job_status": ("harness.job_results", "parse_status"),
    "require_url": ("harness.settings_keys", "_require_url"),
    "require_readable_file": ("harness.settings_keys", "_require_readable_file"),
    "migrations": ("harness.migrations", None),
    "credential_audit": ("harness.credential_audit", None),
    "refuse_hub_owner_key": ("harness.hub_claim", "refuse_owner_key"),
    "storage": ("harness.storage", None),
    "APP_STORE_FILE": ("harness.app_stores", "APP_STORE_FILE"),
    "WEB_APP_ID": ("harness.app_stores", "WEB_APP_ID"),
    "app_dir": ("harness.app_stores", "app_dir"),
    "remove_tree": ("harness.maintenance", "remove_tree"),
    "backup_sqlite": ("harness.sqlite_backup", "backup_sqlite"),
    "store_uri": ("harness.sqlite_backup", "store_uri"),
    "open_existing": ("harness.sqlite_backup", "open_existing"),
    "keep_wal": ("harness.sqlite_backup", "keep_wal"),
    "NoCopy": ("harness.sqlite_backup", "NoCopy"),  # there is no copy of a store, because of the store
    "StoreMoved": ("harness.db", "StoreMoved"),
    "StoreUnread": ("harness.app_stores", "StoreUnread"),
    "STORE_MOVED": ("harness.app_stores", "MOVED"),  # what the owner does about a store that isn't in its place
    "OWNER_USER_ID": ("harness.principal", "OWNER_USER_ID"),
    # No ROOT: an installed Server has no checkout. Modules reach repository files through repo_file below.
    "resolve_config_dir": ("harness.config", "resolve_config_dir"),
    "write_atomic": ("harness.atomic_io", "write_atomic"),
    "ManagedStore": ("harness.managed_config", "ManagedStore"),
}


def __getattr__(name: str) -> Any:
    # `Any`, not the inferred `ModuleType | Any`: pyright would otherwise flag every call through this facade.
    target = _PUBLIC.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # Not cached: patches to a public core attribute reach its consumers too.
    module = importlib.import_module(target[0])
    return module if target[1] is None else getattr(module, target[1])


def repo_file(package: str | None, relative: str) -> Path:
    """A repository file outside the module's package that the module reads (``docs/...``, ``macrunner/...``).

    From a source checkout it is the checkout's own file. A Server installed from wheels has no checkout, so the
    module's add-on wheel carries a copy in ``<package>/_repo_files/`` (the ``repo-files`` table in pyproject.toml,
    #334). The path comes back whether or not it exists; reading a missing one fails with its name."""
    from .config import CHECKOUT
    if not package:
        raise ValueError("repo_file takes the calling module's __package__")
    carried = Path(sys.modules[package].__file__ or "").parent / REPO_FILES / relative
    if carried.is_file() or CHECKOUT is None:
        return carried
    return CHECKOUT / relative


def lazy(path: str, attr: str, *, call: bool = False) -> Callable[..., Any]:
    """A Module hook that imports ``path`` (relative to the calling package) only when the core calls it.

    It returns ``attr`` from that module, or with ``call`` calls it with the hook's arguments. A module package's
    ``__init__`` builds its hooks with this so importing the package (the CLI does, to list commands) imports none
    of its runtime code. Resolved on every call, like ``_PUBLIC``, so a patched attribute is the one reached.
    """
    package = sys._getframe(1).f_globals["__package__"]

    def hook(*args, **kwargs):
        target = getattr(importlib.import_module(path, package), attr)
        return target(*args, **kwargs) if call else target
    hook.__qualname__ = hook.__name__ = f"lazy({path!r}, {attr!r})"
    return hook


def enabled_flag(section: str) -> Callable[[Any, str], bool]:
    """A ``runtime_enabled`` hook that answers ``cfg.<section>.enabled`` for every switch."""
    def runtime_enabled(cfg, switch: str) -> bool:
        return bool(getattr(cfg, section).enabled)
    return runtime_enabled


@dataclass(frozen=True)
class ToolGate:
    """When the core offers a module's toolkit to a session, and how it calls it."""
    project_flag: str             # Project attribute that enables the toolkit for a project (``images``)
    capability: str               # app.capabilities value that can narrow it away for an App's sessions
    members: bool = False         # offered to member sessions
    mcp: bool = True              # served to hosted Claude Code sessions over MCP
    workspace: bool = False       # the handler writes into the session workspace (workspace_root / put_bytes)
    mutating: tuple[str, ...] = ()  # tool names that change workspace files (checkpoints, review)
    span: str = ""                # telemetry span name for a call (default: the core's sandbox span)
    prompt: str = ""              # system-prompt section for a session that gets the toolkit
    eligible: Callable[[Any, dict], bool] | None = None  # toolkit/session eligibility instead of project/app flags
    per_session: bool = False    # runtime.session_toolkit(session), after async prepare_session(session)


@dataclass(frozen=True)
class Module:
    """Everything one optional module contributes. Every field but ``name`` and ``switches`` is optional."""
    name: str
    switches: tuple[str, ...]     # service-profile switches it answers to; ``switches[0]`` decides presence
    title: str = ""
    docs: tuple[str, ...] = ()
    # The runtime switch behind each profile switch (``cfg.images.enabled``): installed AND this = effective.
    runtime_enabled: Callable[[Any, str], bool] | None = None
    # Lifecycle: a ModuleRuntime subclass, built with the Manager (see ModuleRuntime).
    runtime: Callable[[Any, "Module"], "ModuleRuntime"] | None = None
    # Routes. Each callable returns a harness.api.RouteTable; the core installs it on the matching surface.
    owner_routes: Callable[[], Any] | None = None   # daemon routes (/images …) behind the owner/guest/member guard
    admin_paths: frozenset[str] = frozenset()       # owner routes also served under /api/admin/v1
    member_forbidden: tuple[tuple[tuple[str, ...], str], ...] = ()  # path prefixes and refusal detail
    app_routes: Callable[[], Any] | None = None     # App API (/api/v1/…); handlers call app_auth for their scope
    public_routes: Callable[[], Any] | None = None  # public bootstrap routes (downloads, code redemption)
    app_scopes: dict[str, str] = field(default_factory=dict)        # App token scopes it adds (``images``)
    app_capabilities: dict[str, str] = field(default_factory=dict)  # app.capabilities value -> the scope it needs
    # Agent tools: the runtime's ``toolkit()`` supplies schemas and handlers; this says when it is offered.
    tools: ToolGate | None = None
    tool_names: tuple[str, ...] = ()                # reserved: App tools may not take these names
    # Settings: SettingSpecs (with defaults, bounds and enable checks) the module owns in the registry.
    settings: Callable[[], list] | None = None
    register_admin: Callable | None = None  # owner-only admin registration (app, mgr, require_admin)
    settings_validators: tuple[Callable, ...] = ()
    settings_change_validators: tuple[Callable, ...] = ()
    settings_schema: dict[str, Any] = field(default_factory=dict)
    # CLI: rows in the harness.cli OPERATIONS format, and group help for their first word.
    cli: tuple[tuple, ...] = ()
    cli_groups: dict[str, str] = field(default_factory=dict)
    local_cli: Callable[[Any], None] | None = None  # offline parsers with a local_handler(args) default
    # /me and /api/v1/me capabilities: (owner, scopes) -> {name: bool}.
    principal_capabilities: Callable[[bool, frozenset], dict] | None = None
    # `python -m harness.doctor`: (report, cfg) -> None, reporting through report.ok / warn / fail.
    doctor: Callable[[Any, Any], None] | None = None


class ModuleRuntime:
    """One present module's live objects inside a Manager.

    Built in ``Manager.__init__`` before Maintenance (so ``backup`` can join the nightly backup); ``init`` runs
    after the managed settings overlay is applied, so runtime switches are final there. Every hook is optional.
    """

    def __init__(self, manager, module: Module):
        self.manager = manager
        self.module = module
        self.service: Any = None  # the module's main object, None while it is switched off (manager.<name>)
        self.backup: Any = None   # a backup participant for Maintenance (enabled/reconcile/health), or None

    @property
    def cfg(self):
        return self.manager.cfg

    def effective(self, switch: str | None = None) -> bool:
        from .config import module_effective
        return module_effective(self.cfg, switch or self.module.switches[0])

    # lifecycle
    def init(self) -> None:
        """Create services. Runs once, after the settings overlay."""

    def after_init(self) -> None:
        """Wire services after every module has initialized."""

    def model_control(self):
        """Optional supervised model control for exclusive GPU consumers."""
        return None

    def wire_resources(self, guard, warmer) -> None:
        """The resource guard is on: take its RAM check and lazy-load preference."""

    def local_turn_admission(self):
        """For a module that supervises the local model: an async ``admit(sid, model)`` that a CLI turn on that model
        awaits first (#168): the GPU hold, RAM admission and the model load a queued native turn waits on. It returns
        None when admitted, else ``(message, code)``. None here: this module doesn't supervise the model."""
        return None

    def start(self) -> None:
        """Daemon start, on the event loop."""

    async def stop(self) -> None:
        """Daemon shutdown."""

    # agent tools (see Module.tools): an object with tool_names, schemas() and call(name, args, ...)
    def toolkit(self) -> Any:
        return None

    def workspace_toolkit(self, project, defaults, member):
        """Optional host toolkit for a tower workspace; None when this session is ineligible."""
        return None

    def project_prompt(self, project, defaults) -> str:
        """Additional project guidance for a non-chat session."""
        return ""

    def session_prompt(self, project, defaults, app) -> str:
        """Project guidance with the calling App, so private context can be withheld from Apps."""
        return self.project_prompt(project, defaults)

    async def prepare_session(self, session: dict) -> None:
        """Prepare session-specific tools before the native loop's first tool listing."""

    def session_toolkit(self, session: dict) -> Any:
        return None

    def owns_toolkit(self, kit) -> bool:
        return self.toolkit() is kit

    async def end_session(self, sid: str) -> None:
        """Release session resources on completion, failure or cancellation."""

    # GPU and resources: a module that takes the whole GPU (and stops the language model) reports it here.
    @property
    def gpu_taken(self) -> bool:
        return False

    def busy(self) -> bool:
        """Work queued or running: background GPU work (skill review) waits for it."""
        return False

    def gpu_holders(self) -> tuple[str, ...]:
        """Names shown in machine diagnostics while this module owns the GPU."""
        return ()

    def gpu_hold(self) -> None:
        """The GPU guard paused: stop taking the GPU."""

    def gpu_resume(self, session_ids) -> None:
        """The hold ended: run after the sessions waiting at the time."""

    # capability discovery (cfg.capabilities()["modules"] lists each present module's switches by itself)
    def features(self) -> dict:
        """/api/v1 and /v1 ``features`` entries."""
        return {}

    async def app_root(self) -> dict:
        """Extra top-level /api/v1 keys."""
        return {}

    def status(self) -> dict | None:
        """Optional read-only, secret-free Hub scalars (up to 8 fields, strings <= 200 chars).

        May also be async; Hub probes concurrently with a six-second timeout. No detail by default.
        """
        return None

    def metrics(self, out, db) -> None:
        """Prometheus lines for /metrics (out.metric(name, type, help, rows))."""

    def key_request_counts(self, key_ids: list[str]) -> dict[str, int]:
        """{key id: requests logged with it} for the `/keys` listing, from a module that logs requests; none here."""
        return {}

    # scheduled jobs (harness/job_results.py is their shared result protocol)
    def scheduled_job(self, jid: str) -> dict | None:
        """Scheduled job `jid` (its `name` and `notify` mode among the rest) for a module that schedules jobs; None
        here: this module schedules none."""
        return None


# discovery
_discovered: dict[tuple[str, ...] | None, tuple[Module, ...]] = {}


def namespace_packages() -> tuple[str, ...]:
    """Every package under the harness_modules namespace, by name."""
    spec = importlib.util.find_spec(NAMESPACE)
    if spec is None or spec.submodule_search_locations is None:
        return ()
    return tuple(sorted(f"{NAMESPACE}.{info.name}" for info in pkgutil.iter_modules(spec.submodule_search_locations)
                        if info.ispkg))


def discover(packages=None) -> tuple[Module, ...]:
    """The modules in ``packages`` (None: the namespace), in order. A package that fails to import is logged and
    left out, so a broken add-on never stops the core."""
    key = tuple(packages) if packages is not None else None
    if key in _discovered:
        return _discovered[key]
    found: list[Module] = []
    for name in (key if key is not None else namespace_packages()):
        try:
            module = importlib.import_module(name).MODULE
        except Exception:
            log.exception("module package %s did not load; running without it", name)
            continue
        if not isinstance(module, Module):
            log.error("module package %s has no MODULE = harness.modules.Module(...); skipped", name)
            continue
        if any(module.name == other.name for other in found):
            log.error("module %s is listed twice; the second (%s) is skipped", module.name, name)
            continue
        found.append(module)
    _discovered[key] = tuple(found)
    return _discovered[key]


def discovered(cfg) -> tuple[Module, ...]:
    return discover(getattr(cfg, "module_packages", None))


def claims(cfg, switch: str) -> Module | None:
    """The discovered module that answers to a service-profile switch, if any."""
    return next((module for module in discovered(cfg) if switch in module.switches), None)


def is_present(cfg, module: Module) -> bool:
    from .settings import module_installed
    return module_installed(cfg, module.switches[0])


def present(cfg) -> tuple[Module, ...]:
    return tuple(module for module in discovered(cfg) if is_present(cfg, module))


def present_switches(cfg) -> tuple[str, ...]:
    return tuple(switch for module in present(cfg) for switch in module.switches)


def absent_switches(cfg, known: tuple[str, ...]) -> frozenset[str]:
    """Profile switches in ``known`` that no present module answers to."""
    return frozenset(known) - frozenset(present_switches(cfg))


def settings_specs(cfg) -> list:
    return [spec for module in present(cfg) if module.settings for spec in module.settings()]


def cli_rows(cfg=None) -> tuple[tuple, ...]:
    """CLI rows of the discovered modules (the CLI talks to a daemon whose config it may not have)."""
    modules = discovered(cfg) if cfg is not None else discover()
    return tuple(row for module in modules for row in module.cli)


def cli_groups(cfg=None) -> dict[str, str]:
    modules = discovered(cfg) if cfg is not None else discover()
    return {group: text for module in modules for group, text in module.cli_groups.items()}


def normalize_catalog_app_id(value) -> str:
    """The core key/pairing label contract, also used by local module catalogs."""
    from .catalog_ids import normalize
    return normalize(value)


def local_cli(groups) -> None:
    for module in discover():
        if module.local_cli is not None:
            module.local_cli(groups)


def app_scopes(cfg) -> dict[str, str]:
    return {scope: text for module in present(cfg) for scope, text in module.app_scopes.items()}


def app_capabilities(cfg) -> tuple[str, ...]:
    return tuple(name for module in present(cfg) for name in module.app_capabilities)


def principal_capabilities(cfg, owner: bool, scopes=()) -> dict:
    scopes = frozenset(scopes)
    return {name: value for module in present(cfg) if module.principal_capabilities
            for name, value in module.principal_capabilities(owner, scopes).items()}


def install_routes(app, cfg, surface: str) -> list[Module]:
    """Install the present modules' route tables for one surface (owner, app or public) on a FastAPI app."""
    installed = []
    for module in present(cfg):
        build = {"owner": module.owner_routes, "app": module.app_routes, "public": module.public_routes}[surface]
        if build is not None:
            build().install(app)
            installed.append(module)
    return installed


def admin_paths(cfg) -> frozenset[str]:
    return frozenset(path for module in present(cfg) for path in module.admin_paths)


def member_forbidden(cfg, path: str) -> str | None:
    """Present add-ons own their member access rules, including while switched off."""
    return next((detail for module in present(cfg) for prefixes, detail in module.member_forbidden
                 if any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)), None)


class ModuleHost:
    """The present modules' runtimes for one Manager, in discovery order."""

    def __init__(self, manager):
        self.manager = manager
        self.runtimes: dict[str, ModuleRuntime] = {}
        for module in present(manager.cfg):
            make = module.runtime or ModuleRuntime
            self.runtimes[module.name] = make(manager, module)

    def __contains__(self, name: str) -> bool:
        return name in self.runtimes

    def __iter__(self):
        return iter(self.runtimes.values())

    def get(self, name: str) -> ModuleRuntime | None:
        return self.runtimes.get(name)

    def model_control(self):
        return next((control for rt in self if (control := rt.model_control()) is not None), None)

    def local_turn_admission(self):
        return next((admit for rt in self if (admit := rt.local_turn_admission()) is not None), None)

    def backup_participant(self):
        """Maintenance takes one backup participant (the image archive today)."""
        return next((rt.backup for rt in self if rt.backup is not None), None)

    def init(self) -> None:
        for rt in self:
            rt.init()
        for rt in self:
            rt.after_init()

    def wire_resources(self, guard, warmer) -> None:
        for rt in self:
            rt.wire_resources(guard, warmer)

    def start(self) -> None:
        for rt in self:
            rt.start()

    async def stop(self) -> None:
        for rt in reversed(list(self)):
            try:
                await rt.stop()
            except Exception:
                log.exception("module %s did not stop cleanly", rt.module.name)

    async def prepare_session(self, session: dict) -> None:
        for rt in self:
            await rt.prepare_session(session)

    async def end_session(self, sid: str) -> None:
        for rt in reversed(list(self)):
            try:
                await rt.end_session(sid)
            except Exception:
                log.exception("module %s session cleanup failed", rt.module.name)

    def toolkits(self, session=None) -> list[tuple[ToolGate, Any]]:
        out = []
        for rt in self:
            gate = rt.module.tools
            kit = (rt.session_toolkit(session) if gate.per_session and session is not None
                   else rt.toolkit()) if gate is not None else None
            if kit is not None:
                out.append((rt.module.tools, kit))
        return out

    def gate_for(self, kit) -> ToolGate | None:
        return next((rt.module.tools for rt in self if rt.module.tools and rt.owns_toolkit(kit)), None)

    def mutating_tools(self, session=None) -> frozenset[str]:
        static = frozenset(name for rt in self if rt.module.tools for name in rt.module.tools.mutating)
        dynamic = frozenset(name for _, kit in self.toolkits(session)
                            for name in getattr(kit, "mutating_tools", ()))
        return static | dynamic

    @property
    def gpu_taken(self) -> bool:
        return any(rt.gpu_taken for rt in self)

    def busy(self) -> bool:
        return any(rt.gpu_taken or rt.busy() for rt in self)

    def gpu_holders(self) -> list[str]:
        return [name for rt in self for name in rt.gpu_holders()]

    def gpu_hold(self) -> None:
        for rt in self:
            rt.gpu_hold()

    def gpu_resume(self, session_ids) -> None:
        for rt in self:
            rt.gpu_resume(session_ids)

    def features(self) -> dict:
        return {name: value for rt in self for name, value in rt.features().items()}

    async def app_root(self) -> dict:
        out: dict = {}
        for rt in self:
            out.update(await rt.app_root())
        return out

    def metrics(self, out, db) -> None:
        for rt in self:
            rt.metrics(out, db)

    def key_request_counts(self, key_ids: list[str]) -> dict[str, int]:
        """Each key's logged requests, summed over the modules that log them; a key with none is left out."""
        out: dict[str, int] = {}
        for rt in self:
            for kid, n in rt.key_request_counts(key_ids).items():
                out[kid] = out.get(kid, 0) + n
        return out

    def scheduled_job(self, jid: str) -> dict | None:
        """Scheduled job `jid` from the module that schedules it; None when there is none, or no such module."""
        return next((job for rt in self if (job := rt.scheduled_job(jid)) is not None), None)


# route helpers for module handlers
def runtime(request, name: str) -> ModuleRuntime:
    """The named module's runtime on this daemon; 404 when it is absent (its routes are not installed then, so this
    only matters for a manager swapped under a running app in tests)."""
    host = getattr(request.app.state.manager, "modules", None)
    rt = host.get(name) if host is not None else None
    if rt is None:
        from .manager import HarnessError
        raise HarnessError(404, "Not Found")
    return rt


def manager(request):
    return request.app.state.manager
