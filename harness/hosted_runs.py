"""The Runner's hosted half (#991): a hosted CLI session's run, from its admission to its end, and the one applier.

Every hosted backend is an adapter in `harness/backends/<vendor>.py`: a transport and a pure translator to the neutral
events in `harness/backends/events.py`. `HostedRuns` is what the Runner does with them, the same for every vendor:
admission under the member's or App's running cap, the backend slot and the credential, starting or resuming the CLI,
feeding its records through the translator to `_apply`, the approval path for its permission requests, rate-limit
stops and the API-key fallback, and the run's end. Nothing here reads a vendor's format. `Runner` mixes it in; the
state and helpers it shares with the native loop are declared below and defined in `harness/runner.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from . import claude_token, credential_sources, member_keys, projects, taint, telemetry, tool_profiles
from .backend_state import billing_warning
from .backends.card_text import shows, with_remark
from .backends.cards import about_call, in_former_form
from .backends.claude import ClaudeSession
from .backends.codex import CodexSession
from .backends.cursor import CursorSession
from .backends.events import (Assistant, Delta, Error, Event, PermissionRequest, RateLimits, Reconnected, Reconnecting,
                              Result, Session, ToolResult, obj, result_of)
from .backends.print_mode import PrintModeSession
from .cli_backends import CliBackendError, LeftOverCli, forwarder_url
from .config import BUILTIN_BACKENDS, ModelConfig
from .db import finish_then_cancel
from .mcp_server import MCP_BACKENDS, SPLIT_TOOLS
from .policy import ALLOW, ASK, DENY, TOOLS_ONLY, Decision, canonical_args, mcp_harness_tool, reusable_decision
from .policy_paths import unshown_change
from .principal import OWNER_USER_ID, session_user_id
from .tools import truncate_middle

if TYPE_CHECKING:
    from .bus import EventBus
    from .config import Config
    from .db import Database
    from .mcp_server import McpServer, McpTokens
    from .policy import AppToolsPolicy, ChatPolicy, Policy
    from .policy_checks import PolicyChecks
    from .scheduler import GpuScheduler, InferenceGate

log = logging.getLogger("harness.hosted_runs")

Transport = ClaudeSession | CodexSession | CursorSession | PrintModeSession

CLI_STOP_SECONDS = 60           # how long a run waits for its CLI to end before it goes on without that
CLI_STOP_RETRY_SECONDS = 15     # and how long until the next try to end a CLI whose login is kept
# How long a CLI may try to get back the connection to its provider before the run ends. With no network Codex tries for
# ever. Its bounded tries usually end sooner: 5 of them, each given up after 5 silent minutes.
RECONNECT_SECONDS = 1800
RECONNECT_REASON_MOST = 480     # characters of the reason


class ToolsOnlyUnsupported(CliBackendError):
    """This backend can't be limited to an App's tools, so an App-tools-only session refuses to run on it (#329)."""


# How long a session waits at a usage limit (`HostedRuns._limit_over`).
LIMIT_RETRY_SECONDS = 300               # when the CLI names no time to come, and between two starts at a limit that stays
LONGEST_LIMIT_SECONDS = 7 * 86400       # the most when the length of the full window, or of the wait, isn't known
LIMIT_LOOK_SECONDS = 60                 # how often the wait looks at the clock, which can be set meanwhile


class CliLimitError(Exception):
    """The CLI's usage limit is reached until `reset_at` (0 when it names no time). `window` is the length of the full
    window in seconds (0 when it isn't known)."""

    def __init__(self, reset_at: float = 0, window: float = 0):
        self.reset_at, self.window = reset_at, window


# On `run`: the ids of the approvals whose request the CLI has no answer to yet, for a restart (`_note_unanswered`).
UNANSWERED = "unanswered_approvals"
LEFT_OVER = "Nobody decided it in time and nothing waits for it, so the run goes on without it."
DEVICE_KEY = "device_key"  # `_backend_credential` source: a device key's session on a built-in backend (#786)


def hosted_refused(key: dict | None, backend_cfg) -> bool:
    """Is a session under `key` refused `backend_cfg`? A key that is no App (a device's) never reaches a built-in hosted
    backend (#786); a kind: cli backend runs on the local model and keeps its own grant rule. `key` is None for the
    owner's own sessions. `create`, `send`, the backend list and the run itself all ask this, so they agree."""
    return key is not None and key.get("kind") != "app" and backend_cfg is not None and not backend_cfg.is_cli


class _HeldSlot:
    """A hosted backend slot held for one run, which can give it up while the run waits on an approval (#524). `run`
    has it, and the lock on the run's login, whose key is `login` ("" for a login without a lock). `backend` is the
    name of the backend."""

    def __init__(self, sem: asyncio.Semaphore, run: contextlib.AsyncExitStack | None = None, login: str = "",
                 backend: str = ""):
        self.sem, self.held, self.run, self.login, self.backend = sem, False, run, login, backend

    async def give_up(self) -> None:
        """For good, and the login too: the run's CLI has ended."""
        if self.run is not None:
            await self.run.aclose()

    async def __aenter__(self):
        await self.sem.acquire()
        self.held = True
        return self

    async def __aexit__(self, *exc):
        if self.held:
            self.held = False
            self.sem.release()

    @contextlib.asynccontextmanager
    async def released(self, on_wait=None):
        """Release the slot for the body; take it back after, awaiting `on_wait()` first if it is taken. A body that
        raises leaves it released (and the exit above does not release it twice)."""
        if self.held:
            self.held = False
            self.sem.release()
        body_done = False
        try:
            yield
            body_done = True
        finally:
            if body_done:  # only after a body that returned: one that raised leaves the slot released
                if self.sem.locked() and on_wait is not None:
                    await on_wait()
                await self.sem.acquire()
                self.held = True


class _CliStop:
    """The stop of a session's CLI, until the CLI has ended. It goes by the container names, which the session's next CLI
    gets too. `trying` is the latest try; once `taken` is set by that next run (`_take_over_stops`), no other follows.
    `whose` has the session's `owner_id` and `app_id`, for when its row is gone; None if they weren't known."""

    def __init__(self, cli: Transport | LeftOverCli, trying: asyncio.Task, whose: dict | None):
        self.cli, self.trying, self.taken, self.whose = cli, trying, asyncio.Event(), whose
        self.later: asyncio.Task | None = None      # `_stop_cli_later`, when no lock on a login has it


class HostedRuns:
    """The hosted CLI half of `Runner` (harness/runner.py)."""

    if TYPE_CHECKING:  # the Runner's state and helpers this half uses, defined in harness/runner.py
        cfg: Config
        db: Database
        bus: EventBus
        scheduler: GpuScheduler
        gate: InferenceGate
        guard: Any
        warmer: Any
        modules: Any
        member_keys: Any
        generating: set[str]
        admitted: dict[str, str]
        approval_events: dict[str, asyncio.Event]
        mcp_tokens: McpTokens
        mcp_server: McpServer
        mcp_relay_factory: Callable
        cli_factory: Callable
        codex_factory: Callable
        cursor_factory: Callable
        print_mode_factory: Callable
        cli_route_ready: Callable
        gpu_poll_seconds: float
        _recovery_unanswered: dict[str, set[str]]
        _recovery_past: set[str]
        _read_clis: dict[str, Any]
        _lost_connections: dict[str, tuple[float, str]]
        _cli_sessions: dict[str, Transport]
        _left_over_clis: dict[str, LeftOverCli]
        _cli_stops: dict[str, list[_CliStop]]
        _unswept_runs: set[str]
        _backend_slots: dict[str, asyncio.Semaphore]
        _held_slots: dict[str, _HeldSlot]
        _cli_turns: dict
        _mcp_grants: dict[str, list[dict]]
        _locks: credential_sources.KeyedLocks
        _app_waits: dict[str, int]
        app_tools: Any      # apps.AppToolBroker
        policy_checks: PolicyChecks

        async def aset_status(self, sid: str, status: str, **fields) -> None: ...
        def _status_writer(self, sid: str, status: str, fields: dict) -> Callable[[], None]: ...
        def _flag_end_pending(self, sid: str, status: str) -> None: ...
        async def _end_run(self, sid: str) -> None: ...
        async def _prepare_repo(self, s: dict) -> None: ...
        async def _memory_gate(self, sid: str, what: str, *, load: bool = False) -> None: ...
        def note_gpu_pause(self, sid: str) -> None: ...
        @staticmethod
        async def _model_reachable(model: ModelConfig) -> bool: ...
        def split_mode(self, s: dict) -> bool: ...
        def split_workspace(self, s: dict) -> Any: ...
        def mcp_tool_schemas(self, sid: str) -> list[dict]: ...
        def _grant_mcp(self, sid: str, name: str, args: dict, call_id: str, approval_call_id: str = "",
                       approval_id: str | None = None) -> None: ...
        def policy(self, s: dict) -> Policy | ChatPolicy | AppToolsPolicy: ...
        def _taint_layer(self, s: dict, name: str, args: dict, decision) -> Any: ...
        def _add_taint(self, sid: str, kind: str, origin: str) -> None: ...
        def _context_banner(self, s: dict, name: str, tainted: bool = False) -> str: ...
        async def _ask_card(self, s: dict, name: str, args: dict, ws: Any,
                            reason: str) -> tuple[str, str, str | None, dict]: ...
        async def _review_ask(self, s: dict, name: str, args: dict, decision) -> dict: ...
        def _persist_ask(self, sid: str, existing: dict, extra: dict) -> dict: ...
        async def _await_approval_status(self, sid: str) -> None: ...
        async def _wait_approval(self, aid: str) -> dict: ...

    def _live(self, sid: str) -> dict:
        """Session `sid` while its hosted run is live: its row exists until the run ends (a missing one fails the
        run, as reading it would)."""
        s = self.db.sessions.get_session(sid)
        if s is None:
            raise TypeError(f"session {sid} is gone")
        return s

    async def _run_cli(self, sid: str, recovered: bool = False) -> None:
        s = self._live(sid)
        backend_name = s["backend"]
        backend = self.cfg.backends.get(backend_name)
        if backend is None or not (backend.is_cli or backend_name in BUILTIN_BACKENDS):
            raise CliBackendError(f"backend {backend_name!r} is not implemented")
        if recovered:
            await self.bus.aemit(sid, "resumed", {"status": s["status"]})
        await self._prepare_repo(s)
        slot = self._backend_slots[backend_name]
        limited = False     # whether this server started the CLI of this run again, after a usage limit
        while True:
            if recovered and sid not in self._recovery_unanswered:
                self._note_unanswered(sid)  # a CLI restarted within this daemon, or a run resumed without the Manager
            s = self._live(sid)
            if s["status"] == "waiting_limit":
                await self._wait_for_limit(float(s["run"].get("limit_resets_at") or 0),
                                           float(s["run"].get("limit_wait_seconds") or LONGEST_LIMIT_SECONDS))
                await self.aset_status(sid, "queued")  # still holding its place (HOLDS_PLACE)
            backend_session_id = str(s["run"].get("backend_session_id") or "")
            credential, use_api_key, api_key = self._cli_credentials(sid, s, backend_name)
            await self._memory_gate(sid, f"{backend_name} worker container")
            try:
                async with contextlib.AsyncExitStack() as stack:
                    held = _HeldSlot(slot, stack, self._login_key(s), backend_name)
                    await self._admit_hosted(sid, s, stack)
                    await stack.enter_async_context(held)
                    # However the run ends, its CLI ends before the stack gives back the slot and the login.
                    stack.push_async_callback(self._stop_cli_first, sid)
                    if self.admitted.get(sid) and self._live(sid)["status"] == "queued":
                        await self.aset_status(sid, "running")
                    self._unreserve(sid)  # holds its place from here on
                    self._held_slots[sid] = held
                    with telemetry.span("hosted_cli_turn", {"harness.backend": backend_name,
                                                            "gen_ai.request.model": backend.model}):
                        if limited:     # no restart of the server cut this CLI off, so no approval from before one holds
                            self._recovery_past.add(sid)
                        cli = await self._start_cli(sid, backend_name, backend, credential, use_api_key, api_key,
                                                    backend_session_id, recovered)
                        await self._pump_cli(sid, cli, credential, use_api_key, recovered)
                    return
            except CliLimitError as limit:
                await self._cli_limit_reached(sid, backend_name, limit, use_api_key)
                recovered = limited = True
            finally:
                self._recovery_unanswered.pop(sid, None)
                self._recovery_past.discard(sid)
                self._held_slots.pop(sid, None)
                self._unreserve(sid)
                await self._release_cli_turn(sid)  # a local-model CLI turn's leases on the model (#168)

    async def _admit_hosted(self, sid: str, s: dict, stack: contextlib.AsyncExitStack) -> None:
        """Take the session's credential lock (onto `stack`) once its member or App is under its running cap (#524),
        and reserve its place under that cap: it counts against the cap while it waits for a backend slot, until its
        `running` status counts instead. The check and the reservation happen with no await between them, so two
        sessions of one member or App can't both pass the check while neither counts yet. Nothing is held while
        waiting on the cap, so a parked session that holds it can still come back; and a session waiting for the
        credential (another of the same end user's runs) holds no place under the cap."""
        from .runner import admission_key  # runner.py imports this module
        key = admission_key(self.db, s)
        while True:
            if key:
                await self.scheduler.wait_eligible(sid)
            attempt = contextlib.AsyncExitStack()
            await attempt.enter_async_context(self._credential_lock(s))
            if not key or self.scheduler.eligible(sid):
                if key:
                    self.admitted[sid] = key
                await stack.enter_async_context(attempt)
                return
            await attempt.aclose()  # the cap filled while it waited for the credential

    def _unreserve(self, sid: str) -> None:
        """Drop `sid`'s reservation under its cap; a session that could not run while it held one may now."""
        if self.admitted.pop(sid, None) is not None:
            self.scheduler.recheck()

    @staticmethod
    def _login_key(s: dict) -> str:
        """The key of the lock on the session's credential; "" when two sessions may use it at once."""
        end_user = s.get("end_user") or ""
        source = credential_sources.select(s.get("app_id") or "", end_user) if end_user else None
        return source.lock_key(s["backend"], s.get("app_id") or "", end_user) if source else ""

    @contextlib.asynccontextmanager
    async def _credential_lock(self, s: dict):
        """Held for a CLI attempt on a credential that two sessions must not use at once (#365 decision 5: one end
        user's sessions share one refresh token, so the next session queues until the running one's CLI has ended).
        Taken before the backend's slot, so a queued session holds none. Refused while a CLI that could not be stopped
        may still use the credential (`_stop_cli`)."""
        async with contextlib.AsyncExitStack() as stack:
            if key := self._login_key(s):
                try:
                    await stack.enter_async_context(self._locks.hold(key))
                except credential_sources.CredentialRefused as e:
                    raise CliBackendError(str(e), e.code) from e
            yield

    def _cli_credentials(self, sid: str, s: dict, backend_name: str) -> tuple[dict, bool, str]:
        """The credential for this attempt, whether it is an API key, and the key itself."""
        credential = self._backend_credential(s)
        if credential["policy"] == "denied" and credential["source"] == "member_api_key":
            raise CliBackendError(f"add your API key in your settings to use {backend_name.title()}",
                                  member_keys.REQUIRED)
        if credential["policy"] == "denied" and credential["source"] == DEVICE_KEY:
            raise CliBackendError(f"device tokens cannot use {backend_name}; they run on the local model")
        if credential["policy"] == "denied":
            raise CliBackendError(f"{backend_name} credential policy was revoked for this app")
        use_api_key = credential["policy"] == "api_key" or s["run"].get("backend_auth") == "api_key"
        api_key = credential["key"] if use_api_key else ""
        if use_api_key and not api_key:
            self.bus.emit(sid, "backend_auth_required", {"backend": backend_name, "auth": "api_key"})
            raise CliBackendError(f"{backend_name} API-key credential is configured but no key is available")
        return credential, use_api_key, api_key

    async def _start_cli(self, sid: str, backend_name: str, backend, credential: dict, use_api_key: bool,
                         api_key: str, backend_session_id: str, recovered: bool):
        """Start (or resume) the hosted CLI for this attempt and record its billing mode."""
        s = self._live(sid)
        status = self._hosted_status(sid)       # after a restart a card may still be open, or be answered by now
        if status != "waiting_approval" or s["status"] != status:
            await self.aset_status(sid, status)
        source = (credential["source"] if use_api_key or credential["source"] == "end_user_login"
                  else "subscription")
        run = self.db.sessions.patch_run(sid, billing_mode="api_key" if use_api_key else backend.billing,
                                credential_source=source, credential_assignment=credential["assignment_id"]) or {}
        warning = billing_warning(backend, run.get("rate_limits"), using_api_key=use_api_key)
        if warning and not run.get("billing_warned"):
            self.db.sessions.patch_run(sid, billing_warned=True)
            await self.bus.aemit(sid, "billing_warning", {"backend": backend_name, "message": warning})
        end_user = s.get("end_user") or ""
        if backend_name == "claude" and not end_user and claude_token.uses_token(backend, s.get("app_id") or "", api_key):
            note = claude_token.reminder(backend.oauth_token_file)
            if note and not run.get("token_expiry_warned"):
                self.db.sessions.patch_run(sid, token_expiry_warned=True)
                await self.bus.aemit(sid, "billing_warning", {"backend": backend_name, "message": note})
        frozen = replace(backend, model=s["model"], effort=s.get("effort") or backend.effort)
        if backend.is_cli:
            factory, extra = self.print_mode_factory, await self._print_mode_extra(sid, s, backend_name, frozen)
        else:
            factory, extra = {"claude": self.cli_factory, "codex": self.codex_factory,
                              "cursor": self.cursor_factory}[backend_name], {}
        if not backend.is_cli and backend_name in MCP_BACKENDS and backend.mcp and self.mcp_tool_schemas(sid):
            extra = {"mcp": self.mcp_relay_factory(session_id=sid, backend=frozen, server=self.mcp_server),
                     "mcp_token": self.mcp_tokens.mint(sid)}
        if self.split_mode(s):
            # Never fall back to the CLI's own shell next to its token: without the MCP server the run refuses.
            if not extra:
                raise CliBackendError(f"{backend_name} split mode needs the harness MCP server, which is off for this "
                                      "session", "split_unavailable")
            extra["split"] = True
        if s.get("tool_profile", tool_profiles.DEFAULT) != tool_profiles.DEFAULT:
            # Checked at creation; checked again here because the backend's config can change while a session waits.
            # Never run the CLI with its full tools in place of the profile it was started with.
            reason = tool_profiles.refusal(backend_name, backend, s["tool_profile"], s.get("kind", "agent"))
            if reason or (backend_name == "codex" and not self.split_mode(s)):
                raise CliBackendError(reason or f"tool_profile {s['tool_profile']} needs Codex in split mode",
                                      tool_profiles.UNSUPPORTED)
            extra["tool_profile"] = s["tool_profile"]
        if s.get("kind") == TOOLS_ONLY:
            # Never run a hosted CLI with its built-in tools here: Claude Code gets --tools "", Codex no environment
            # and every other built-in tool off, and only the App's tools over MCP (the approval path still denies
            # anything else); a CLI without both refuses (#329, #373).
            if backend_name not in MCP_BACKENDS or not extra:
                raise ToolsOnlyUnsupported(f"{backend_name} can't reach App tools without its built-in tools")
            extra["tools_only"] = True
            Path(s["workspace"]).mkdir(parents=True, exist_ok=True)  # emptied at the end of every run
        cli = factory(session_id=sid, workspace=Path(s["workspace"]), backend=frozen,
                      sandbox=self.cfg.sandbox, system_prompt=s["context"][0]["content"],
                      model=s["model"], backend_session_id=backend_session_id, api_key=api_key,
                      app_id=s.get("app_id") or "", **({"end_user": end_user} if end_user else {}), **extra)
        self._cli_sessions[sid] = cli
        self._unswept_runs.discard(sid)     # it removes what an earlier process left before it starts, or as it stops
        await self._take_over_stops(sid)
        if self.app_tools is not None:
            self.app_tools.forget_handed(sid)
        await cli.start()
        prompt = ("The harness restarted; continue the task." if recovered else
                  next((m["content"] for m in reversed(s["context"][1:])
                        if m.get("role") == "user" and isinstance(m.get("content"), str)), ""))
        await cli.initialize(prompt)
        if cli.backend_session_id and cli.backend_session_id != backend_session_id:
            self.db.sessions.patch_run(sid, backend_session_id=cli.backend_session_id)
        return cli

    async def _print_mode_extra(self, sid: str, s: dict, name: str, backend) -> dict:
        """What a kind: cli session needs besides the common arguments: its local model, the forwarder's URL, where
        its generated config goes, and the per-turn admission. Refuses when the route to llama-server is missing."""
        model = self.cfg.models.get(s["model"])
        if model is None:
            raise CliBackendError(f"{name} runs on the local model; {s['model']!r} is not in models",
                                  "model_unavailable")
        if s.get("end_user"):
            raise CliBackendError(f"{name} has no per-person login")
        if not await asyncio.to_thread(self.cli_route_ready, backend):
            raise CliBackendError(f"{name} can't reach the local model: the {backend.network} network or its "
                                  "llama-server forwarder is missing (ops/cli-llm/compose.yaml)", "backend_unavailable")
        return {"name": name, "model_config": model, "base_url": forwarder_url(backend, model.base_url),
                "config_dir": self.cfg.data_dir / "cli-config" / name,
                "admit": lambda: self._admit_local_cli_turn(sid, model)}

    async def _admit_local_cli_turn(self, sid: str, model: ModelConfig) -> None:
        """Before each turn of a CLI that runs on the local model (#168 Q7, Q10): the GPU hold, RAM and model load a
        queued native turn waits on, through the local-model module. Without that module, the server must answer."""
        await self._release_cli_turn(sid)  # between turns it holds no lease, so a hold isn't kept waiting on it
        admit = self.modules.local_turn_admission() if self.modules is not None else None
        while True:
            if admit is None:
                if not await self._model_reachable(model):
                    raise CliBackendError(f"the local model server at {model.base_url} isn't reachable",
                                          "model_unavailable")
            else:
                refusal = await admit(sid, model)
                if refusal:
                    raise CliBackendError(*refusal)
            # The whole turn is one agent turn on the inference gate: an image job (exclusive) waits for it instead
            # of stopping llama-server under it. A hold or an unload while it waited for the gate: admit again.
            turn = await self.gate.agent_turn()
            if (self.guard is None or not self.guard.active) and not self.warmer.parked(model):
                break
            await turn.release()
            self.generating.discard(sid)
        self._cli_turns[sid] = turn
        if self._live(sid)["status"] == "queued":
            await self.aset_status(sid, "running")

    async def _release_cli_turn(self, sid: str) -> None:
        self.generating.discard(sid)
        turn = self._cli_turns.pop(sid, None)
        if turn is not None:
            await turn.release()

    async def wait_gpu_clear(self, sid: str) -> None:
        """Wait in `queued` while the GPU guard holds the GPU; the session hears gpu_paused and gpu_resumed."""
        if self.guard is None or not self.guard.active:
            return
        if self._live(sid)["status"] != "queued":
            await self.aset_status(sid, "queued")
        self.note_gpu_pause(sid)
        while self.guard is not None and self.guard.active:
            await asyncio.sleep(self.gpu_poll_seconds)

    def _check_cli_credential(self, credential: dict, use_api_key: bool) -> None:
        if not credential["assignment_id"]:
            return
        current = self.db.credentials.app_provider_credential_by_id(credential["assignment_id"])
        if current is None or current.get("revoked_at") is not None:
            raise CliBackendError("the app provider credential was revoked")
        if use_api_key and self._secret_marker(credential["path"]) != credential["marker"]:
            raise CliBackendError("the app provider credential file changed")

    async def _pump_cli(self, sid: str, cli, credential: dict, use_api_key: bool, recovered: bool) -> None:
        """Feed the CLI's records through its translator to the applier until the run is complete."""
        self._read_clis[sid] = cli
        try:
            while True:
                self._check_cli_credential(credential, use_api_key)
                self._check_connection(sid, cli)
                await self._send_cli_inbox(sid, cli)
                record = await cli.receive(timeout=0.05)
                if record is None:
                    continue
                for event in cli.translator.translate(record):
                    if await self._apply(sid, cli, event, recovered):
                        await self._end_run(sid)
                        return
        finally:
            self._read_clis.pop(sid, None)
            self._lost_connections.pop(sid, None)

    def _check_connection(self, sid: str, cli) -> None:
        """End a run whose CLI has been trying to get its provider back for RECONNECT_SECONDS, with the last reason. Not
        while something it said is unread: after a person took long for an approval, that can be that it is back."""
        since, reason = self._lost_connections.get(sid, (0.0, ""))
        if since and not cli.unread and time.monotonic() - since >= RECONNECT_SECONDS:
            raise CliBackendError(f"{self._live(sid)['backend']} lost the connection to its provider and did not get it "
                                  f"back within {RECONNECT_SECONDS / 60:g} minutes: {reason}", "provider_unavailable")

    def _reconnecting(self, sid: str, event: Reconnecting) -> None:
        """Show that the CLI is connecting again, as a model call's retry, and keep since when and the reason. Both
        texts hold the reason on one line, cut, and without a login of an address."""
        since, _ = self._lost_connections.get(sid, (time.monotonic(), ""))
        reason = projects.clean(event.message)[:RECONNECT_REASON_MOST]
        self._lost_connections[sid] = (since, reason)
        self.bus.emit(sid, "llm_retry", {"attempt": event.attempt, "discard_partial": event.discard_partial,
                                         "error": f"{self._live(sid)['backend']}: {reason}"})

    def _left_over(self, sid: str, aid: str) -> bool | None:
        """Whether nothing waits for this pending approval, as far as the Server can know; None when the next look will
        tell. A request waits for a card only while the CLI process that made it runs, so a card is left over when
        - it is from before a restart, and no request has taken it since (`_recovery_unanswered`);
        - the CLI works again and the Server reads it (`_pump_cli`): before that it had no chance to ask;
        - the Server has read all that the CLI has said, so no request for the card is on its way.
        In any other case the card counts as waited for. What is unread while the run waits on a person for another
        request (its slot is released then) stays unread, so that is such a case; otherwise it is read in a moment."""
        cli = self._read_clis.get(sid)
        if cli is None or aid not in self._recovery_unanswered.get(sid, set()):
            return False
        if not cli.unread:
            return True
        held = self._held_slots.get(sid)
        return False if held is not None and not held.held else None

    def _close_left_over(self, sid: str, approval: dict) -> None:
        """Close a left-over card (`_left_over`) at its deadline; a decision that landed first stands. The session no
        longer reads as waiting for it, so its time counts again. Nothing is allowed by this: if its call comes back, a
        person decides it (`_earlier_cards`). A blocking write: no request may take the card between look and close."""
        def close() -> None:
            if self._close_open(sid, [approval], LEFT_OVER):
                self._wait_no_longer(sid)
        self.db.for_session(sid).write(close)

    def card_decided(self, sid: str, aid: str) -> None:
        """Inside the write of a person's decision: a card of an earlier process that no request waits for changes the
        status itself, once the CLI has its slot. Before that `_start_cli` looks at the cards, and a request that waits
        for the card goes on by itself."""
        if sid in self._held_slots and aid not in self.approval_events:
            self._wait_no_longer(sid)

    def _wait_no_longer(self, sid: str) -> None:
        """Inside a write that closed a card: the session reads as waiting only while another one is open."""
        status = self._hosted_status(sid)
        if self._live(sid)["status"] == "waiting_approval" and status != "waiting_approval":
            self._status_writer(sid, status, {})()

    async def _cli_limit_reached(self, sid: str, backend_name: str, limit: CliLimitError,
                                 use_api_key: bool) -> None:
        s = self._live(sid)
        credential = self._backend_credential(s)
        if credential["policy"] == "subscription_then_api_key" and credential["key"] and not use_api_key:
            def fall_back() -> None:  # queued for a slot again: that wait is not its running time (#524)
                self.db.sessions.patch_run(sid, backend_auth="api_key")
                self._status_writer(sid, "queued", {})()
                self.bus.emit(sid, "backend_fallback", {"backend": backend_name, "auth": "api_key"})
            await self.db.for_session(sid).awrite(fall_back)
            return
        reset = self._limit_over(limit, float(s["run"].get("limit_resets_at") or 0))

        def wait_for_limit() -> None:  # one commit, so nobody sees waiting_limit without when it resets
            self.db.sessions.patch_run(sid, limit_resets_at=reset, limit_wait_seconds=reset - time.time())
            self._status_writer(sid, "waiting_limit", {})()
            self.bus.emit(sid, "limit_waiting", {"backend": backend_name, "resets_at": reset})
        await self.db.for_session(sid).awrite(wait_for_limit)

    @staticmethod
    def _limit_over(limit: CliLimitError, earlier: float) -> float:
        """When a session goes on after a usage limit. That is when the CLI says the limit ends, with three exceptions:

        - a window ends at most its own length from now, so a later time (a clock that is off) is cut to that;
        - a time that has passed, or none, is LIMIT_RETRY_SECONDS from now;
        - `earlier` is when this run's last wait at a limit ended (0 if there was none). If the limit is still there
          then, the CLI starts again LIMIT_RETRY_SECONDS after that at the soonest, whatever time it names.

        So two waits of a run end at least LIMIT_RETRY_SECONDS apart: at most 13 starts in any hour."""
        now = time.time()
        over = min(limit.reset_at, now + (limit.window or LONGEST_LIMIT_SECONDS))
        if over <= now:
            over = now + LIMIT_RETRY_SECONDS
        return max(over, min(earlier, now) + LIMIT_RETRY_SECONDS) if earlier else over

    @staticmethod
    async def _wait_for_limit(until: float, longest: float) -> None:
        """Wait until the clock says `until`, and at most `longest` seconds: as far away as it was at the limit, by the
        clock of then. So a clock that is set meanwhile, or over a restart, doesn't make the wait longer."""
        end = time.monotonic() + longest
        while (left := min(until - time.time(), end - time.monotonic())) > 0:
            await asyncio.sleep(min(left, LIMIT_LOOK_SECONDS))

    @staticmethod
    def _secret_marker(path: str) -> tuple[int, int] | None:
        try:
            stat = Path(path).stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    @staticmethod
    def _read_secret(path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8").strip() if path else ""
        except OSError:
            return ""

    def _backend_credential(self, s: dict) -> dict:
        backend = self.cfg.backends[s["backend"]]
        app_id = s.get("app_id") or ""
        assignment = self.db.credentials.app_provider_credential(app_id, s["backend"]) if app_id else None
        member = member_keys.member_of(s.get("end_user") or "") if not app_id else ""
        if app_id and hosted_refused(self.db.credentials.get_api_key(app_id), backend):
            # A device key's session never runs on a built-in hosted backend (#786), not even one it started before
            # `create` refused that, when it is resumed.
            return {"policy": "denied", "key": "", "source": DEVICE_KEY, "assignment_id": "", "path": "",
                    "marker": None}
        if member:
            # A household member's own API key (#393), whatever the owner has configured: never the owner's login,
            # token or key. Without a key the credential is denied and the session refused.
            try:
                key = self.member_keys.open(member, s["backend"]) if self.member_keys is not None else ""
            except member_keys.MemberKeyError as e:     # it can't be read now, which is not "no key"
                raise CliBackendError(str(e), e.code) from e
            return {"policy": "api_key" if key else "denied", "key": key, "source": "member_api_key",
                    "assignment_id": "", "path": "", "marker": None}
        if s.get("end_user"):
            # The person's own subscription login, whatever the App or the owner has configured (#365): never a key,
            # a fallback to a key or the owner's token. An App the owner has not granted this backend is still denied.
            granted = not (assignment is None and self.db.credentials.app_provider_managed(app_id)) and (
                assignment is None or assignment["policy"] != "denied")
            return {"policy": "subscription" if granted else "denied", "key": "", "source": "end_user_login",
                    "assignment_id": assignment["id"] if assignment else "", "path": "", "marker": None}
        if assignment is not None:
            path = self.cfg.provider_secret_files.get(assignment["secret_ref"], "")
            return {"policy": assignment["policy"], "key": self._read_secret(path),
                    "source": "app_file" if assignment["secret_ref"] else "subscription",
                    "assignment_id": assignment["id"], "path": path, "marker": self._secret_marker(path)}
        if app_id and (backend.is_cli or self.db.credentials.app_provider_managed(app_id)):  # kind: cli needs a grant (#168)
            return {"policy": "denied", "key": "", "source": "app_file", "assignment_id": "",
                    "path": "", "marker": None}
        path = backend.api_key_file
        return {"policy": backend.auth, "key": self._read_secret(path), "source": "user_file",
                "assignment_id": "", "path": path, "marker": self._secret_marker(path)}

    async def _send_cli_inbox(self, sid: str, cli: Transport) -> None:
        """Forward messages received during a CLI run without racing a newer inbox append."""
        queued = list(self._live(sid)["inbox"])
        if not queued:
            return
        for content in queued:
            await cli.send(cli.user_message(content))

        def drain_inbox() -> None:
            current = self._live(sid)["inbox"]
            remaining = current[len(queued):] if current[:len(queued)] == queued else current
            self.db.sessions.update_session(sid, inbox=remaining)
        await self.db.for_session(sid).awrite(drain_inbox)

    def _bind_backend_session(self, sid: str, cli, backend_session_id: str) -> None:
        self.db.sessions.patch_run(sid, backend_session_id=backend_session_id)
        cli.backend_session_id = backend_session_id

    async def _apply(self, sid: str, cli, event: Event, recovered: bool = False) -> bool:
        """Apply one neutral event from a hosted CLI's translator (#991): the one place that records what a CLI did,
        asks the approval policy and stops on a limit, whatever the vendor. Returns true when the run is complete."""
        match event:
            case Delta():
                self.bus.ephemeral(sid, "delta", {"kind": event.kind, "text": event.text})
            case Assistant():
                self._emit_assistant(sid, event.content,
                                     [self._tool_call_entry(c.id, c.name, c.args) for c in event.tool_calls])
            case ToolResult():
                self._record_cli_tool_result(sid, event.id, event.name, event.ok, event.output, event.seconds)
            case Session():
                if event.id and event.id != cli.backend_session_id:
                    self._bind_backend_session(sid, cli, event.id)
            case PermissionRequest():
                await self._permission_request(sid, cli, event, recovered)
            case RateLimits():
                self._rate_limits(sid, event)
            case Result():
                return await self._cli_result(sid, cli, event)
            case Error():
                raise CliBackendError(event.message)
            case Reconnecting():
                self._reconnecting(sid, event)
            case Reconnected():
                self._lost_connections.pop(sid, None)
        return False

    async def _permission_request(self, sid: str, cli, event: PermissionRequest, recovered: bool) -> None:
        if not event.decidable:  # nothing a person could decide on a card (see `PermissionRequest`)
            if recovered:
                self._recovery_past.add(sid)
            if event.tool:  # recorded as a policy deny is (`_ask_cli_policy`)
                await self.bus.aemit(sid, "tool_call", {"id": event.call_id or self._unnamed_call(), "name": event.tool,
                                                        "args": event.args, "decision": DENY,
                                                        "reason": event.description})
            await cli.respond_permission(event.request_id, "deny", {}, event.description)
            if event.tool and mcp_harness_tool(event.tool) is None:
                # An open card in the former form is about nothing any more. One in today's form can still answer a
                # later request, and a denial still has a request to answer.
                about = self._cards_about(sid, event.call_id, event.tool, event.args)
                await self._close_refused(sid, about)
            return
        request = {"tool_name": event.tool, "input": event.args, "tool_use_id": event.call_id,
                   "description": event.description, "target": event.target, "shown": event.shown,
                   "always_asks": event.always_asks, "remark": event.remark}
        await self._authorize_cli(sid, cli, event.request_id, request, recovered=recovered)

    def _rate_limits(self, sid: str, event: RateLimits) -> None:
        """Keep the provider's latest windows on the run and the backend, and stop the run at its limit, or at the
        backend's `stop_at_utilization`, until the window resets."""
        s = self._live(sid)
        backend = self.cfg.backends[s["backend"]]
        self.db.sessions.patch_run(sid, rate_limits=event.info)
        self.db.usage.set_backend_usage(s["backend"], event.info)
        self.bus.emit(sid, "rate_limit", event.info)
        if event.billing:
            warning = billing_warning(backend, event.info, using_api_key=s["run"].get("billing_mode") == "api_key")
            if warning:
                self.bus.emit(sid, "billing_warning", {"backend": s["backend"], "message": warning})
        stop = float(backend.stop_at_utilization or 0)
        if event.limit_reached or (stop and float(event.info.get("utilization") or 0) >= stop):
            raise CliLimitError(event.resets_at, event.window)

    async def _cli_result(self, sid: str, cli, result: Result) -> bool:
        """The CLI's turn ended: wait out a usage limit, run the messages queued meanwhile as the next turn (the
        turn-based CLIs), or finish the run."""
        if result.limit_reached:
            raise CliLimitError(result.resets_at, result.window)
        if getattr(cli, "has_followups", False):
            await cli.continue_followups()
            return False
        if result.show_answer and result.answer:
            self._emit_assistant(sid, result.answer)
        self._finish_cli_result(sid, result)
        return True

    def _emit_assistant(self, sid: str, content: str = "", tool_calls: list | None = None) -> None:
        self.bus.emit(sid, "assistant", {"content": content, "reasoning": "", "tool_calls": tool_calls or [],
                                           "finish_reason": "", "prompt_tokens": 0, "completion_tokens": 0,
                                           "prompt_tps": 0, "gen_tps": 0})

    @staticmethod
    def _tool_call_entry(call_id: str, name: str, args: dict) -> dict:
        return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    def _record_cli_tool_result(self, sid: str, call_id: str, name: str, ok: bool, output: str,
                                seconds: float = 0) -> None:
        bare = mcp_harness_tool(name)
        if ok and bare:  # mcp_call's banner is for the model only: the event keeps the plain result (#653)
            # `tainted`: a session_search result's banner, when it has one (#798); its text never opens with it
            output = output.removeprefix(self._context_banner(self._live(sid), bare, tainted=True))

        def record_cli_tool_result() -> None:  # the counters are read and bumped in one transaction
            run = self._live(sid)["run"]
            counts = {"tool_calls": run.get("tool_calls", 0) + 1}
            if not ok:
                counts["tool_errors"] = run.get("tool_errors", 0) + 1
            self.db.sessions.patch_run(sid, **counts)
            if bare and self.app_tools is not None:
                self.app_tools.reported(sid, call_id)
            self.bus.emit(sid, "tool_result", {"id": call_id, "name": name, "ok": ok, "seconds": seconds,
                                               "output_chars": len(output),
                                               "output": truncate_middle(output, 20000)})
        self.db.for_session(sid).write(record_cli_tool_result)

    @staticmethod
    def _unnamed_call() -> str:
        """An id for a request that has none of its own to be recorded under."""
        return f"unnamed-{uuid.uuid4().hex}"

    async def _authorize_cli(self, sid: str, cli: ClaudeSession | CodexSession, request_id, request: dict,
                              recovered: bool = False) -> None:
        name = str(request.get("tool_name") or "")
        args = obj(request, "input")
        # A harness tool's card can be the tool's own preview (`_ask_cli_policy`), so there is none to compare.
        shown = request.get("shown") and mcp_harness_tool(name) is None
        card = str(request.get("description") or "") if shown else None
        # A request that names no tool call gets an id of its own: a CLI's request ids can start again with each
        # process, and an approval found by one would decide another run's call.
        call_id = str(request.get("tool_use_id") or "") or self._unnamed_call()
        s = self._live(sid)
        existing = (self.db.sessions.approval_for_exact_call(sid, call_id, name, args)
                    if reusable_decision(name, args) else None)
        if existing is not None and (existing["used_at"] is not None or existing["status"] == "cancelled"
                                     or not self._reads(existing, card)):
            existing = None  # it let this call run, closed undecided, or showed something else: this one is another
        answers = existing is not None and existing["id"] in self._recovery_unanswered.get(sid, set())
        if existing is None and recovered:
            existing = self._recovery_approval(sid, name, args, card)
            if existing is not None and existing["status"] == "cancelled":
                # Closed at its deadline: it decides nothing, but `_earlier_cards` still has to find it.
                self._recovery_unanswered[sid].add(existing["id"])
                existing = None
            answers = existing is not None
        if recovered and not answers:       # no left-over card answers it: from here on no earlier approval holds
            self._recovery_past.add(sid)
        if existing is None:
            earlier = self._earlier_cards(sid, call_id, name, args, card)
            existing = (self._still_denied(earlier, call_id, name, args)
                        or await self._ask_cli_policy(s, cli, request_id, request, name, args, call_id, earlier))
            if existing is None:
                return
        if existing["status"] == "pending":
            self._recovery_unanswered.get(sid, set()).discard(existing["id"])  # before any await: it is waited for now
            await self._await_approval_status(sid)
            self._keep_unanswered(sid, existing["id"])
            held = self._held_slots.get(sid)
            # Another session gets the backend slot while this one waits on a person (#524).
            # Decided while the slot is taken: it waits for one as `queued`, still holding its place (HOLDS_PLACE).
            async with (held.released(lambda: self.aset_status(sid, "queued")) if held is not None
                        else contextlib.nullcontext()):
                existing = await self._wait_approval(existing["id"])
        await self.aset_status(sid, self._hosted_status(sid))
        if existing["status"] == "approved":
            # Used from here on, before the CLI hears of it: after a restart in between, it is asked again.
            if not await self.db.for_session(sid).awrite(self.db.sessions.use_approval, sid, existing["id"]):
                # Another request for this call waited on the same card and took it: this one needs its own.
                await self._authorize_cli(sid, cli, request_id, request, recovered)
                return
            self._forget_unanswered(sid, existing["id"])
            await self._allow_cli(sid, cli, request_id, name, args, call_id, existing.get("tool_call_id") or "",
                                  existing["id"])
            return
        note = f" User note: {existing['note']}" if existing.get("note") else ""
        await cli.respond_permission(request_id, "deny", args, f"The user denied this {name} call.{note}")
        self._forget_unanswered(sid, existing["id"])  # only now: a denial that the CLI never heard holds after a restart

    def _note_unanswered(self, sid: str) -> None:
        """Before a recovered run's CLI starts: the approvals still pending are the ones the restart left unanswered.
        So are those kept from before (UNANSWERED) that were denied or closed, when the CLI has not heard of it. An
        approval is not kept: its call is asked again."""
        ids = {approval["id"] for approval in self.db.sessions.pending_approvals(sid)}
        s = self.db.sessions.get_session(sid)
        kept = (s["run"] or {}).get(UNANSWERED) or [] if s is not None else []
        if kept:
            ids |= {approval["id"] for approval in self.db.sessions.approvals(sid)
                    if approval["id"] in kept and approval["status"] in ("denied", "cancelled")}
        self._recovery_unanswered[sid] = ids
        self._recovery_past.discard(sid)
        if sorted(ids) != sorted(kept):
            self.db.sessions.patch_run(sid, **{UNANSWERED: sorted(ids)})

    def _keep_unanswered(self, sid: str, aid: str) -> None:
        """A request waits on this approval: if it is denied and the server stops before the CLI hears of it (the run may
        wait long for its backend slot), the denial still holds for the call."""
        kept = (self._live(sid)["run"] or {}).get(UNANSWERED) or []
        if aid not in kept:
            self.db.sessions.patch_run(sid, **{UNANSWERED: sorted([*kept, aid])})

    def _forget_unanswered(self, sid: str, aid: str) -> None:
        """The CLI has the answer that this approval gave, or a new card took its place: no later restart keeps it."""
        s = self.db.sessions.get_session(sid)
        kept = (s["run"] or {}).get(UNANSWERED) or [] if s is not None else []
        if aid in kept:
            self.db.sessions.patch_run(sid, **{UNANSWERED: [other for other in kept if other != aid]})

    @staticmethod
    def _reads(approval: dict, card: str | None) -> bool:
        """Whether an approval showed this `card`, whatever the model said about it. None: the request does not say
        what its card shows (`PermissionRequest.shown`)."""
        return card is None or shows(approval["detail"], card)

    def _recovery_approval(self, sid: str, name: str, args: dict | None, card: str | None = None) -> dict | None:
        """The approval a regenerated CLI request binds to after a restart, or None to ask anew. Claude regenerates
        the interrupted tool request with a new tool_use_id after --resume; it binds to the one durable approval with
        identical semantics so the user sees and decides it once. Only an approval the restart left unanswered, that
        no live request waits on, can bind; it keeps a decision made since (the owner may answer the card before the
        request comes back) and binds once, within the run that asked it. An approval does so only until the CLI asks for
        something that no such card answers, or comes to a usage limit (`_recovery_past`): the CLI is past the call that the
        restart cut off then, and the same call later is a new one. A denial, and a card still open, bind as before. The
        same command asked and decided before the restart is history (#925). `card`: only an approval that showed the same
        (`_reads`). A network request whose
        target is not fully known (reusable_decision) never takes a decision already made: it binds only to a still
        pending approval that names its host, so the owner decides this live request from the card it would get anyway.
        So does every network request here: each has an item id of its own, and only the same id is the same request."""
        unanswered = self._recovery_unanswered.get(sid, set())
        run_id = (self._live(sid)["run"] or {}).get("run_id") or ""
        matches = [approval for approval in self.db.sessions.approvals(sid)
                   if approval["id"] in unanswered and approval["id"] not in self.approval_events
                   and (approval.get("run_id") or "") == run_id
                   and approval["tool"] == name and canonical_args(approval["args"]) == canonical_args(args)
                   and self._reads(approval, card)
                   and not (approval["status"] == "approved" and sid in self._recovery_past)
                   and (not self._names_a_network(approval)
                        or (approval["status"] == "pending" and approval["args"].get("host") and card is not None))]
        if len(matches) != 1:
            return None
        unanswered.discard(matches[0]["id"])
        return matches[0]

    def _earlier_cards(self, sid: str, call_id: str, name: str, args: dict, card: str | None) -> list[dict]:
        """The run's approvals about this call that do not answer the request (`_cards_about`). A denial among them still
        holds (`_still_denied`), and beside any other only a person decides the request (`_ask_cli_policy`). One of them
        that is closed or in the former form is used up by this request."""
        found = self._cards_about(sid, call_id, name, args)
        if card is None:  # a harness tool: its card is its own and says nothing here, but how it ended does
            found = [approval for approval in found if approval["status"] in ("denied", "cancelled")]
        if used := self._still_denied(found, call_id, name, args) or self._used_up(found):
            # In memory only: a restart still needs it until the request has its answer or its new card.
            self._recovery_unanswered.get(sid, set()).discard(used["id"])
        return found

    @staticmethod
    def _used_up(earlier: Sequence[dict]) -> dict | None:
        """The card that one request about its call uses up: closed at its deadline, or in the former form."""
        return next((approval for approval in earlier if approval["status"] == "cancelled" or in_former_form(approval)),
                    None)

    def _cards_about(self, sid: str, call_id: str, name: str, args: dict) -> list[dict]:
        """The run's approvals about this call, whatever their cards showed: of the same call id, or left unanswered by a
        restart. None that let a call run already, or that a request waits on."""
        unanswered = self._recovery_unanswered.get(sid, set())
        run_id = (self._live(sid)["run"] or {}).get("run_id") or ""
        return [approval for approval in self.db.sessions.approvals(sid)
                if (approval["id"] in unanswered or (run_id and approval["tool_call_id"] == call_id))
                and approval["id"] not in self.approval_events and approval["used_at"] is None
                and (approval.get("run_id") or "") == run_id and about_call(approval, name, args)]

    @staticmethod
    def _names_a_network(approval: dict) -> bool:
        return approval["tool"] == "exec_command" and bool(approval["args"].get("network"))

    @staticmethod
    def _still_denied(earlier: Sequence[dict], call_id: str, name: str, args: dict) -> dict | None:
        """The approval among these that denies the call. A network request has an item id of its own, so a denial of
        another one, or of a target that is not fully known (reusable_decision), does not answer it."""
        return next((approval for approval in earlier if approval["status"] == "denied"
                     and (not HostedRuns._names_a_network(approval)
                          or (approval["tool_call_id"] == call_id and reusable_decision(name, args)))), None)

    def _close_replaced(self, sid: str, earlier: Sequence[dict], note: str) -> bool:
        """Inside a write: close the open cards among these that no request can match any more. Whether there was one."""
        return self._close_open(sid, [approval for approval in earlier if in_former_form(approval)], note)

    def _close_open(self, sid: str, approvals: Sequence[dict], note: str) -> bool:
        """Inside a write: close those of these cards that nobody has decided. Whether there was one."""
        closed = [approval for approval in approvals
                  if self.db.sessions.decide_approval(approval["id"], "cancelled", note)]
        for approval in closed:
            self.bus.emit(sid, "approval_decided", {"id": approval["id"], "status": "cancelled", "note": note})
        return bool(closed)

    async def _close_refused(self, sid: str, earlier: Sequence[dict]) -> None:
        """After a request was refused with no card of its own: its call's open cards that no request can match."""
        if earlier and await self.db.for_session(sid).awrite(
                self._close_replaced, sid, earlier, "Asked again and refused, with no new card."):
            await self.aset_status(sid, self._hosted_status(sid))

    def _hosted_status(self, sid: str) -> str:
        """A hosted session's status while it runs: parked on an approval or an App's reply while any is pending (its
        clock stops), else `running`. Its MCP calls and permission requests can overlap (#524)."""
        if self.db.sessions.pending_approvals(sid):
            return "waiting_approval"
        return "waiting_app" if self._app_waits.get(sid) else "running"

    async def _ask_cli_policy(self, s: dict, cli, request_id, request: dict, name: str, args: dict,
                              call_id: str, earlier: Sequence[dict] = ()) -> dict | None:
        """Apply the policy to a new CLI tool request: answer it now (None) or persist an approval to wait on. With
        `earlier` cards for the call (`_earlier_cards`) a person decides it, on the new card that replaces them."""
        existing = await self._new_cli_approval(s, cli, request_id, request, name, args, call_id, earlier)
        if existing is None:
            await self._close_refused(s["id"], earlier)
            if used := self._used_up(earlier):
                self._forget_unanswered(s["id"], used["id"])
        return existing

    async def _new_cli_approval(self, s: dict, cli, request_id, request: dict, name: str, args: dict, call_id: str,
                                earlier: Sequence[dict]) -> dict | None:
        sid = s["id"]
        bare = mcp_harness_tool(name)  # a harness tool over MCP is taint-checked and previewed as the native tool
        policy = self.policy(s)
        # Rule patterns match model-chosen text: on the policy pool, and a rule that cannot be decided denies.
        rules = await self.policy_checks.decide(sid, lambda budget: policy.decide(name, args, budget), policy)
        decision = rules if rules.undecided else self._taint_layer(s, bare or name, args, rules)
        if bare is not None and bare not in {t["function"]["name"] for t in self.mcp_tool_schemas(sid)}:
            decision = Decision(DENY, f"{bare} is not a harness tool this session can use over MCP")
        if decision.action == ALLOW and request.get("always_asks"):
            decision = Decision(ASK, "asks for more than this one change")
        if decision.action == ALLOW and earlier:
            decision = Decision(ASK, "asked before the restart, on another card")
        await self.bus.aemit(sid, "tool_call", {"id": call_id, "name": name, "args": args,
                                         "decision": decision.action, "reason": decision.reason})
        if decision.action == ALLOW:
            await self._allow_cli(sid, cli, request_id, name, args, call_id, approval_id="")
            return None
        if decision.action != ASK:
            reason = decision.reason or "not allowed"
            await cli.respond_permission(request_id, "deny", args,
                                         f"Blocked by harness policy: {reason}. Don't retry this.")
            return None
        unshown = unshown_change(name, args)
        if unshown is not None:
            await cli.respond_permission(request_id, "deny", args, f"Error: {unshown}")
            return None
        detail = with_remark(str(request.get("description") or ""), str(request.get("remark") or ""))
        reason, binding = decision.reason, {}
        if bare is not None:
            # The memory library only applies a change whose approved detail carries its exact diff.
            # A split-mode file tool's card is its diff against the session's split workspace.
            ws = self.split_workspace(s) if bare in SPLIT_TOOLS and self.split_mode(s) else None
            preview, reason, error, binding = await self._ask_card(s, bare, args, ws, decision.reason)
            detail = preview or detail
            if error is not None:
                await cli.respond_permission(request_id, "deny", args, error)
                return None
        if request.get("target"):  # a notification shows the reason and the command only, and there may be no command
            reason = f"{reason or 'needs approval'}: {request['target']}"
        existing = {"id": "a-" + uuid.uuid4().hex[:8], "session_id": sid, "tool_call_id": call_id,
                    "tool": name, "args": args, "reason": reason, "detail": detail, "binding": binding}
        if not earlier:
            return self._persist_ask(sid, existing, await self._review_ask(s, name, args, decision))

        def replace() -> dict:
            """One write: a denial that landed meanwhile stands, or the new card takes the place of the open ones."""
            now = [approval for old in earlier if (approval := self.db.sessions.get_approval(old["id"])) is not None]
            denied = self._still_denied(now, call_id, name, args)
            if denied is not None:
                return denied
            new = self._persist_ask(sid, existing, {"status": "pending", "smart": {}})
            self._close_replaced(sid, now, "Asked again on a new card.")
            if used := self._used_up(now):
                self._forget_unanswered(sid, used["id"])
            return new
        return await self.db.for_session(sid).awrite(replace)

    async def _allow_cli(self, sid: str, cli, request_id, name: str, args: dict, call_id: str,
                         approval_call_id: str = "", approval_id: str | None = None) -> None:
        """Tell the CLI to go on with a call. `approval_id`: the approval it runs on, "" when the policy allowed it."""
        self._taint_allowed_cli_request(sid, name, args)
        self._grant_mcp(sid, name, args, call_id, approval_call_id, approval_id)
        await cli.respond_permission(request_id, "allow", args)

    def _taint_allowed_cli_request(self, sid: str, name: str, args: dict) -> None:
        """Taint for a hosted CLI web request at the moment it is allowed to run. The CLI's tool_result only carries
        the call id, not the URL, so unlike the daemon path (which taints on a successful result) this taints on
        allow; a denied request never ran and leaves the session untouched."""
        source = taint.source_for(name, args)
        if source is not None:
            self._add_taint(sid, *source)

    def _finish_cli_result(self, sid: str, result: Result | dict) -> None:
        """Commit the run's end from the CLI's result (a Result, or a result record in Claude Code's shape): its usage
        on the run, the session totals and the usage log, and its final status, in one transaction."""
        if isinstance(result, dict):
            result = result_of(result)
        usage = result.usage
        prompt_tokens = sum(int(usage.get(key) or 0) for key in
                            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        completion_tokens = int(usage.get("output_tokens") or 0)
        status, reason = ("failed", "provider_error") if result.is_error else ("done", "final_message")

        def finish_cli_result() -> None:
            s = self._live(sid)
            fields = {"turns": result.turns, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      "usage": usage, "total_cost_usd": result.cost, "executing": None}
            failure = None
            if result.is_error:
                failure = {"code": "provider_error", "provider": s["backend"],
                           "message": result.answer or result.subtype or "provider failed", "retryable": True}
                fields["failure"] = failure
            run = self.db.sessions.patch_run(sid, **fields) or {}
            # Until now the model could make any call again. The final status would close these too, and say nothing.
            self._close_open(sid, self.db.sessions.pending_approvals(sid),
                             "The turn is over, so nothing waits for this decision any more.")
            totals = dict(s["totals"])
            totals["turns"] = totals.get("turns", 0) + result.turns
            totals["prompt_tokens"] = totals.get("prompt_tokens", 0) + prompt_tokens
            totals["completion_tokens"] = totals.get("completion_tokens", 0) + completion_tokens
            totals["total_cost_usd"] = round(float(totals.get("total_cost_usd", 0)) + result.cost, 10)
            self.db.sessions.update_session(sid, totals=totals, status=status, stop_reason=reason, answer=result.answer)
            self._flag_end_pending(sid, status)
            self.db.usage.record_usage(
                s["backend"], sid, s.get("app_id", ""), prompt_tokens, completion_tokens, result.cost,
                str(run.get("billing_mode") or self.cfg.backends[s["backend"]].billing),
                str(run.get("credential_source") or "subscription"), s.get("end_user") or "",
                s.get("tool_profile") or tool_profiles.DEFAULT)
            if failure is not None:
                self.bus.emit(sid, "error", failure)
            self.bus.emit(sid, "status", {"status": status, "stop_reason": reason, "answer": result.answer})
        self.db.for_session(sid).write(finish_cli_result)

    async def _stop_cli(self, sid: str) -> None:
        """End the run's CLI, within CLI_STOP_SECONDS. This never fails the run's end: a CLI that may still be there by
        then is logged, and its login stays locked until it has ended (`_stop_cli_later`). The run's slot and its
        other shares don't wait for that. Without a lock on its login, the session's next run removes it before its own
        CLI starts; if an earlier process left it, or the session isn't the owner's own, it is tried again until then."""
        self.mcp_tokens.revoke(sid)
        self._mcp_grants.pop(sid, None)
        if self.app_tools is not None:
            self.app_tools.forget_handed(sid)
        left_over = self._left_over_clis.pop(sid, None)
        cli = self._cli_sessions.pop(sid, None) or left_over
        if cli is None:
            return
        whose = self._whose(sid)
        stop = _CliStop(cli, asyncio.create_task(cli.stop(), name=f"stop-cli-{sid}"), whose)
        self._cli_stops.setdefault(sid, []).append(stop)
        if await self._cli_ended(sid, stop.trying):
            self._stop_over(sid, stop)
            return
        # From here to `keep` nothing may fail or wait: the login would be free with the CLI still there.
        held = self._held_slots.get(sid)
        login, name = (held.login, held.backend) if held is not None else ("", "")
        if isinstance(cli, LeftOverCli):    # no slot is held for it
            login, name = cli.login, cli.backend
        if login:
            self._locks.keep(login, self._stop_cli_later(sid, stop), credential_sources.CredentialRefused(
                "provider_unavailable",
                f"{name.title()} of session {sid} could not be stopped yet, so this sign-in is still in use and the session did "
                "not start. The server keeps trying to stop it, and the sign-in is free once that worked; try again "
                "in a few minutes."))
        elif stop.taken.is_set():   # the next run waits for this try, and removes what it leaves
            return
        elif left_over is not None or self._access_can_end(whose):
            stop.later = asyncio.create_task(self._stop_cli_later(sid, stop), name=f"stop-cli-later-{sid}")
        else:       # the session's next run removes it, under the same container names
            if not stop.trying.done():
                await self._cut_short(stop.trying)
            self._stop_over(sid, stop)

    def _whose(self, sid: str) -> dict | None:
        """See `_CliStop`. Not knowing it must not fail the end of the run."""
        try:
            s = self.db.sessions.get_session(sid)
        except Exception:  # noqa: BLE001 - the stop matters more
            log.exception("session %s: could not look whose it is", sid)
            return None
        return None if s is None else {"owner_id": s.get("owner_id") or "", "app_id": s.get("app_id") or ""}

    @staticmethod
    def _access_can_end(whose: dict | None) -> bool:
        """Is the session a member's or an App's? Their access may end while its CLI is still there, and then no next run
        removes that. The same if nobody knows whose it is, or that it was erased: one try more does no harm."""
        return whose is None or bool(whose["app_id"]) or session_user_id(whose) != OWNER_USER_ID

    def _stop_over(self, sid: str, stop: _CliStop) -> None:
        stops = self._cli_stops.get(sid, [])
        if stop in stops:
            stops.remove(stop)
        if not stops:
            self._cli_stops.pop(sid, None)

    def clis_not_ended(self) -> set[str]:
        """The sessions with a CLI that works, or whose stop has not succeeded yet."""
        return {*self._cli_sessions, *self._left_over_clis, *self._cli_stops}

    async def _take_over_stops(self, sid: str) -> None:
        """Before the session's next CLI starts, which gets the container names of the one before: no new try to remove
        that one begins, and one under way comes to its end first (each Docker call has a time limit). What it leaves is
        removed as the new CLI starts, or else as this run ends."""
        stops = list(self._cli_stops.get(sid, []))
        if not stops:
            return
        # Before the wait: if this run is cancelled meanwhile, its end goes on with the tries.
        self._left_over_clis[sid] = LeftOverCli(sid, self._live(sid)["backend"], "")
        for stop in stops:
            stop.taken.set()
            stop.trying.add_done_callback(lambda _task, stop=stop: self._stop_over(sid, stop))
        ended = True
        for stop in stops:
            if not await self._cli_ended(sid, stop.trying):
                ended = False
                if not stop.trying.done():
                    await self._cut_short(stop.trying)
        if ended:
            self._left_over_clis.pop(sid, None)

    async def _stop_cli_first(self, sid: str) -> None:
        """`_stop_cli`, to its end even if the run is cancelled (again) meanwhile."""
        await finish_then_cancel(self._stop_cli(sid))

    @staticmethod
    async def _cli_ended(sid: str, stopping: asyncio.Task) -> bool:
        """Wait up to CLI_STOP_SECONDS for `stopping`, a CLI's `stop`: whether it made sure that the CLI has ended. One
        that takes longer goes on."""
        done, _ = await asyncio.wait({stopping}, timeout=CLI_STOP_SECONDS)
        if not done:
            log.warning("session %s: its CLI did not stop within %s s", sid, CLI_STOP_SECONDS)
            stopping.add_done_callback(lambda task: task.cancelled() or task.exception())   # retrieved
            return False
        if stopping.cancelled() or (error := stopping.exception()) is not None:
            log.warning("session %s: its CLI may still run: %s", sid,
                        "its stop was cancelled" if stopping.cancelled() else f"{type(error).__name__}: {error}")
            return False
        return True

    @staticmethod
    async def _cut_short(stopping: asyncio.Task) -> None:
        """Cancel a CLI's `stop` and wait until it does nothing more."""
        stopping.cancel()
        await asyncio.wait({stopping})

    async def _stop_cli_later(self, sid: str, stop: _CliStop) -> None:
        """Try to end the CLI until it has ended: here, or by hand (`docker rm -f` of its container). Whatever goes wrong
        in one try, the next one follows: the login is free only once this returns. The session's next run may take
        it over; one with a lock on its login doesn't come that far."""
        while True:
            try:
                if not stop.trying.done():  # it had its time in `_stop_cli`, or a try below, and gets as much again
                    if await self._cli_ended(sid, stop.trying):
                        break
                    await self._cut_short(stop.trying)
                if await self._taken_within(stop, CLI_STOP_RETRY_SECONDS):
                    return
                stop.trying = asyncio.create_task(stop.cli.stop(), name=f"stop-cli-{sid}")
                if await self._cli_ended(sid, stop.trying):
                    break
            except Exception:
                log.exception("session %s: a try to stop its CLI failed", sid)
                if await self._taken_within(stop, CLI_STOP_RETRY_SECONDS):
                    return
        self._stop_over(sid, stop)
        log.info("session %s: its CLI has ended and its login is free", sid)

    @staticmethod
    async def _taken_within(stop: _CliStop, seconds: float) -> bool:
        """Wait that long. True, and at once, when the session's next run has taken `stop` over."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.taken.wait(), seconds)
        return stop.taken.is_set()
