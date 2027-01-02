"""The agent loop.

The loop is re-entrant: every step reads the session from SQLite and commits its result before the next step,
so after a daemon restart `run()` picks up wherever the session stopped (a model call, a tool call waiting for
approval, or a tool call that was interrupted mid-run).
"""

from __future__ import annotations

import asyncio
import re
import hashlib
import contextlib
import copy
import dataclasses
import functools
import json
import logging
import math
import subprocess
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from . import authorship
from . import audit_context, operation_audit, namespace_audit, compaction, credential_sources, delegate_edit, efficiency, grounding, llm, planning, projects, sandbox as sandbox_mod, state as agent_state, stuck, taint, telemetry, tool_profiles
from .backends.claude import ClaudeSession
from .backends.codex import CodexSession
from .backends.cursor import CursorSession
from .backends.print_mode import PrintModeSession
from .bus import EventBus
from .checkpointer import Checkpointer
from .checkpoints import MUTATING_TOOLS
from .cli_backends import CliBackendError, LeftOverCli, cli_route_ready
from .config import Config, ModelConfig, resolve_tool_output, clamp_tool_limit, module_effective, sandbox_for_project
from .hosted_runs import (CliLimitError, HostedRuns, ToolsOnlyUnsupported, _HeldSlot,  # noqa: F401 - the hosted half
                          hosted_refused)  # (#991); CliLimitError and hosted_refused are imported from here elsewhere
from .db import Database, finish_then_cancel
from .mcp_server import MCP_BACKENDS, SPLIT_TOOLS, McpRelay, McpServer, McpTokens
from .principal import OWNER_USER_ID, session_user_id
from .pattern_search import Budget, SearchTimeLimit
from .policy_checks import PolicyChecks
from .policy_paths import unshown_change
from .policy import (ALLOW, ASK, DENY, TOOLS_ONLY, TOOLS_ONLY_BACKENDS, TOOLS_ONLY_UNSUPPORTED, AppToolsPolicy,
                     ChatPolicy, Decision, Policy, canonical_args, mcp_harness_tool, harness_tool_names)
from .smart_approvals import SmartReviewer, persist_review, sanitized_record
from .runner_contract import RemoteWorkspace, RunnerError, RunnerOffline, NoRunnerHub
from .disk_watch import SIZE_RETRY_SECONDS, AccountLimit, DiskLimits
from .sandbox import NoDockerSandbox, Sandbox, SandboxUnavailable, install_identity
from .scheduler import GpuScheduler, InferenceGate
from .settings import app_allows
from .fileops import CAPTURE_CAPPED_NOTE, SizeUnknown, UntrustedToolError, card_diff, dir_size, first_part  # noqa: F401 - dir_size is re-exported for maintenance
from .tools import ToolError, Workspace, artifact_footer, bound_shell_text, truncate_middle, utf8_text, validate_args
from .verify import ToolOutput, bound_rendered, render_verify
from .local_inference import EXPECTED_WAKE_SECONDS, SLEEPING, UNLOADED, WAKING, NoWarmer

log = logging.getLogger("harness.runner")


class ApprovalExpired(Exception):
    """A pending approval passed `approval_timeout_seconds`: it was denied and the run ends (#524)."""


SYSTEM_PROMPT = """You are a software agent working in a project workspace on the user's home server.
You act only through the provided tools. File paths are relative to the workspace root (/workspace in the sandbox).
Shell commands run in a Linux container with Python 3.12, pytest, and git, and no network access. Commands that need the network (package installs, downloads) must set network: true; the user approves those, and may also be asked to approve pushes and deletions. If the user denies an action, don't retry it: find another way or explain what you need.

Work methodically: look around before editing, prefer `search` over reading large files in full, and verify changes by running the relevant command or tests. On long tasks older conversation may be condensed or reset, so keep structured progress in `update_state` (goal, plan, errors, next_step, notes) and call `reset_round` to start a fresh round from that state.
When the task is complete, reply with your final answer (or call `finish`). Don't answer until the work is done and verified. The user often reads answers on a phone, so lead with the result."""

REPO_PROMPT = """Project repository: `{repo_name}` is checked out at /workspace on branch `{branch}`, created from `{base_branch}`. Commit your work to this branch with clear messages. Don't switch branches and don't push: when the run ends the harness saves the branch (committing anything left uncommitted), and the user reviews and merges it. `origin/{base_branch}` is refreshed from the source at the start of every run; if the user asks you to catch up, merge it into your branch."""

MAC_SYSTEM_PROMPT = """You are a software agent working in a project workspace on the user's MacBook (macOS, Apple silicon). You run on the user's home server and act only through the provided tools, which run on the MacBook.
File paths are relative to the workspace root, which is {workspace} on the Mac; shell commands start there. They run natively with bash, using the Mac's own toolchains (git, Homebrew's python3, Swift, Java; use `which` before assuming anything else is installed). They run in a sandbox: writes are limited to the workspace, temp directories and build caches, personal folders and credentials are unreadable, and there is no network access. Commands that need the network (package installs, downloads) must set network: true; the user approves those, and may also be asked to approve pushes and deletions. If the user denies an action, don't retry it: find another way or explain what you need. The MacBook can go to sleep; if a tool call takes a while to start, it's waiting for the Mac to wake.

Work methodically: look around before editing, prefer `search` over reading large files in full, and verify changes by running the relevant command or tests. On long tasks older conversation may be condensed or reset, so keep structured progress in `update_state` (goal, plan, errors, next_step, notes) and call `reset_round` to start a fresh round from that state.
When the task is complete, reply with your final answer (or call `finish`). Don't answer until the work is done and verified. The user often reads answers on a phone, so lead with the result."""

MAC_REPO_PROMPT = """Project repository: `{repo_name}` is checked out in the workspace (a separate clone of the user's repository, so their own checkout is never touched) on branch `{branch}`, created from `{base_branch}`. Commit your work to this branch with clear messages. Don't switch branches, don't change git config, and don't push: when the run ends the harness saves the branch (committing anything left uncommitted), and the user reviews and merges it. `origin/{base_branch}` is refreshed from the source at the start of every run; if the user asks you to catch up, merge it into your branch."""

REPO_PARAGRAPH = re.compile(r"\n\nProject repository: `[^\n]*")  # as both prompts above begin; each is one line


def on_branch(system: str, branch: str) -> str:
    """The system prompt `system` of a session with a repository, for a fork of it on `branch`; without a branch the fork
    has no repository, and nothing is said of one. Only the harness's own paragraph changes: it is the first of its kind,
    as all that a project, an App or the workspace adds comes after it."""
    def own(paragraph: re.Match) -> str:
        return re.sub(r"on branch `[^`]*`", lambda _: f"on branch `{branch}`", paragraph[0], count=1) if branch else ""
    return REPO_PARAGRAPH.sub(own, system, count=1)


WAITING = ("waiting_approval", "waiting_target", "waiting_app", "waiting_limit")  # parked: count toward caps (#524)
ACTIVE = ("queued", "running", *WAITING)
# Set on `run` when the run first goes `running`: it holds a place under its member's or App's running cap until the
# run ends, parked or queued again meanwhile (and across a daemon restart). new_run() does not carry it (#524).
HOLDS_PLACE = "holds_place"
RUN_SECONDS = "run_seconds"  # on `run`: its time spent running so far, kept for a restart (#524)
# On a fork's `run`: digest -> the untrusted-content banner of a stored result it took over from its parent, whose log
# says where the result came from and can be gone by then (#1373).
INHERITED_BANNERS = "inherited_banners"
# `run` counters a model turn adds to: it writes back what it added, not the total its copy holds (#1189).
RUN_COUNTERS = frozenset({"turns", "prompt_tokens", "completion_tokens", "invalid_tool_calls"})
# How to make a file change too long for one approval card (card_diff) in smaller steps, by the tool that asks.
FILE_SPLIT_HINTS = {
    "write_file": "write part of the file first, then add the rest with edit_file, one section at a time",
    "edit_file": "replace a smaller old_text in each edit_file call",
    delegate_edit.APPLY: "delegate fewer edits at a time and apply each proposal on its own",
}
# Set on `run` in the write that commits a live run's final status, RUN_FINISHED once its run_finished commits, and
# cleared after its branch save and transcript: a daemon stopped in between leaves it set, and the next start finishes
# that run's end from where it stopped (Manager.start).
END_PENDING = "end_pending"
RUN_FINISHED = "run_finished"
# Set on `run` with the first clone of an App's session, whose base branch is the project's own since then. Messages and
# forks carry it. A session without it was cloned by an earlier version, or is a fork of such a one.
BASE_IS_THE_PROJECTS = "base_is_the_projects"
INTERRUPTED = ("Error: the daemon restarted while this tool call was running, so its effects are unknown. "
               "Check the workspace state before retrying.")
# The user-role messages the loop adds itself when a reply has no tool calls (fake_model.py skips them, #588).
CUT_OFF_NUDGE = "Your reply was cut off by the output limit. Continue, using the tools if needed."
CONTINUE_NUDGE = "Continue the task using the tools. When you are done, give your final answer."
WINDOW_FULL = ("The window is full, and the harness can't make more room. What you can do: start a new session, or rewind "
               "this one to an earlier checkpoint if it has one.")
MODEL_CALL_ATTEMPTS = 4   # a model turn's tries on a retryable LLMError (fake_model.py's error fixtures rely on it)
DELTA_FLUSH_SECONDS = 0.25  # streamed tokens are batched into one delta event at most this often
QUOTA_CHECK_SECONDS = 30
TARGET_CHECK_SECONDS = 5    # how often a wait for a runner's answer looks whether the runner is still online
# On `run`: the id and the op of a clone, fetch or save that the session's Mac was asked for, until its answer is recorded
# (`said`: the person was told that the save is owed).
# A Mac that fell asleep may still carry it out, so the next one who needs something of the Mac asks for the same request
# first (`_asked_once`). new_run() carries it, and it outlives the Server.
TARGET_REQUEST = "target_request"
ARTIFACT_PROBE = {"artifact_id": "0" * 64}  # the read_artifact call whose policy decision offers the tool
ARTIFACT_ANSWERS = 64
ARTIFACT_SESSION_ANSWERS = 256  # policy fingerprints whose read_artifact answer is kept
READ_ARTIFACT_SCHEMA = {"type": "function", "function": {
    "name": "read_artifact",
    "description": "Recover up to 20,000 characters from a previously masked tool result.",
    "parameters": {"type": "object", "properties": {
        "artifact_id": {"type": "string", "description": "SHA-256 hash from the receipt."},
        "start": {"type": "integer", "description": "Inclusive zero-based character offset; default 0."},
        "end": {"type": "integer", "description": "Exclusive zero-based character offset; default artifact end."},
    }, "required": ["artifact_id"]},
}}
PROGRESS_MIN_TOKENS = 4000   # show prompt-reading progress only when this much of the prompt isn't cached


# On `run`, the answer of a `finish` call whose run has not ended yet: written with the call's result, so that a server
# that stops before the end goes on to end the run with it.
FINISH_ANSWER = "finish_answer"
# On the `run` of every later run of a scheduled job's session: how the scheduled run ended (status, stop_reason and the
# start of its answer). Only the run without it sets the job's result and sends the job's notification.
SCHEDULED_RUN = "scheduled_run"


def new_run(carry: dict | None = None) -> dict:
    """Counters for one run, and its id. Notes and the token calibration belong to the session, so they carry
    over."""
    run = {"turns": 0, "tool_calls": 0, "invalid_tool_calls": 0, "tool_errors": 0, "prompt_tokens": 0,
           "completion_tokens": 0, "idle": 0, "executing": None, "started_at": time.time(),
           "run_id": uuid.uuid4().hex}  # the run its approvals belong to (approval_for_exact_call)
    for key in ("notes", "summary", "summary_notes", "chars_per_token", "backend_session_id", "rate_limits",
                "state", "trace", BASE_IS_THE_PROJECTS, TARGET_REQUEST, INHERITED_BANNERS,
                "workspace_context_applied", "repo_map_applied"):  # the prompt's workspace text waits for a reset
        if carry and key in carry:
            run[key] = carry[key]
    return run


def unresolved_calls(context: list[dict]) -> list[dict]:
    i = len(context) - 1
    while i >= 0 and context[i]["role"] == "tool":
        i -= 1
    if i < 0 or context[i]["role"] != "assistant" or not context[i].get("tool_calls"):
        return []
    done = Counter(m.get("tool_call_id") for m in context[i + 1:])  # a reply can repeat an id: a result answers one call
    left = []
    for c in context[i]["tool_calls"]:
        if done[c["id"]] > 0:
            done[c["id"]] -= 1
        else:
            left.append(c)
    return left


def holds_place(s: dict) -> bool:
    """Does active session `s` hold a place under its running cap (#524)?"""
    return s["status"] == "running" or (s["status"] in ACTIVE and bool((s.get("run") or {}).get(HOLDS_PLACE)))


def access_ended(db, s: dict) -> bool:
    """Whether session `s` belongs to a household member who is switched off, or to an App or device whose key is
    revoked. Then nothing of it may start or go on; whoever starts, resumes or queues work asks here."""
    user_id = session_user_id(s)
    if user_id != OWNER_USER_ID:
        account = db.accounts.account_by_id(user_id)
        return account is None or not account.get("enabled", 1)
    key = db.credentials.get_api_key(s["app_id"]) if s.get("app_id") else None
    return key is not None and key.get("revoked_at") is not None


def capped_app(db, app_id: str) -> bool:
    """Only third-party Apps have session caps and a run time budget; Stables and the owner's own tokens
    (device and owner keys) do not (#524)."""
    if not app_id:
        return False
    key = db.credentials.get_api_key(app_id)
    return key is not None and key.get("kind") == "app"


def admission_key(db, s: dict) -> str:
    """Whose caps a session counts against: its member's, its App's, or "" (the owner's, uncapped)."""
    user_id = session_user_id(s)
    if user_id != OWNER_USER_ID:
        return "member:" + user_id
    return "app:" + s["app_id"] if capped_app(db, s.get("app_id") or "") else ""


@dataclasses.dataclass
class RunClock:
    """A live run's time spent running (#524): `spent` seconds so far, and `since` (monotonic) while it runs."""
    spent: float = 0.0
    since: float | None = None

    def set_running(self, running: bool) -> None:
        """Bank the time since it last started running, and run on (or stop) from now."""
        now = time.monotonic()
        if self.since is not None:
            self.spent += now - self.since
        self.since = now if running else None

    def seconds(self) -> float:
        return self.spent + (time.monotonic() - self.since if self.since is not None else 0.0)


async def ride_out(task: asyncio.Future) -> None:
    """Wait for `task` to finish even if the waiter is cancelled meanwhile (repeatedly, too). A cancel is
    re-raised once the task is done; the task's own outcome is then dropped so the cancel wins."""
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # mark retrieved: the cancel wins over a setup failure
        raise


class _DeltaStream:
    """Batches streamed model tokens into a few ephemeral delta events and announces the end of a model wake-up."""

    def __init__(self, bus, sid: str, model_name: str) -> None:
        self.bus = bus
        self.sid = sid
        self.model_name = model_name
        self.buffer = {"content": "", "reasoning": ""}
        self.sent = False  # a delta of the current model call reached clients
        self.last_flush = time.monotonic()
        self.waking_since: float | None = None

    def flush(self) -> None:
        for kind, text in self.buffer.items():
            if text:
                self.bus.ephemeral(self.sid, "delta", {"kind": kind, "text": text})
                self.buffer[kind] = ""
                self.sent = True
        self.last_flush = time.monotonic()

    def discard(self) -> bool:
        """Drop a failed call's unsent text before it is retried (#1108). True if some of its text was already sent:
        the retry's `llm_retry` then tells clients to drop it (`discard_partial`)."""
        sent, self.sent = self.sent, False
        self.buffer = {"content": "", "reasoning": ""}
        self.last_flush = time.monotonic()
        return sent

    async def on_delta(self, kind: str, text: str) -> None:
        if self.waking_since is not None:
            await self.bus.aemit(self.sid, "model_ready", {"model": self.model_name,
                                                    "seconds": round(time.monotonic() - self.waking_since)})
            self.waking_since = None
        self.buffer[kind] += text
        if time.monotonic() - self.last_flush > DELTA_FLUSH_SECONDS:
            self.flush()


def _without_unstored_artifact(output: str, digest: str) -> str:
    """Strip a read_artifact pointer if the matching artifact was never stored."""
    if not digest or digest not in output:
        return output
    recover = f"recover with read_artifact(artifact_id={digest}, start=0, end=20000)"
    output = output.replace(recover, "recovery unavailable; raw output was not saved")
    return output.replace(digest, "")


def pull_request_branch(s: dict) -> str:
    """The branch that the Server's route for pull requests names for a session of the owner's own to start from, or ''."""
    if s.get("app_id") != "" or s.get("owner_id") != OWNER_USER_ID:
        return ""
    return _named_branch(s)


def _named_branch(s: dict) -> str:
    branch = (s.get("app_metadata") or {}).get("github_base_branch")
    return branch if isinstance(branch, str) else ""


def _app_base_only(s: dict, project) -> bool:
    """An App session on a local source, `file://` too, sees only the base branch, not the agent/* branches other
    sessions published there. Other URL sources keep the full clone, which push and cleanup's origin/<branch> check rely
    on."""
    return bool(s.get("app_id")) and project is not None and (
        not projects.is_url(project.repo) or project.repo.lower().startswith("file://"))


def base_unconfirmed(s: dict, project) -> bool:
    """Whether nothing tells that the base branch of an App's session is the project's own: an earlier version cloned it
    (`BASE_IS_THE_PROJECTS`), and the metadata names that branch, while the project doesn't. Such a session keeps the copy
    it has, and isn't merged."""
    base = s.get("base_branch") or ""
    return (_app_base_only(s, project) and not s["run"].get(BASE_IS_THE_PROJECTS)
            and base != "" and base == _named_branch(s) and base != project.base_branch)


def _borrows_nothing(db, s: dict, project) -> bool:
    """An App's session, or one that was cloned from another repository than its project names by now."""
    if project is None or _app_base_only(s, project):
        return project is not None
    cloned = db.sessions.cloned_from(s["id"])
    return cloned is not None and cloned != projects.without_login(project.repo, project.repo)


async def _when_there_is_room(waits, step, *args, **kwargs):
    """`projects.when_there_is_room`, with each try in a thread and the waits in none."""
    while True:
        try:
            return await asyncio.to_thread(step, *args, **kwargs)
        except projects.ObjectsLimit as e:
            wait = next(waits, None) if e.status == 503 else None
            if wait is None:
                raise
        await asyncio.sleep(wait)


async def when_repository_is_free(step, /, *args, wait: float | None, thread=asyncio.to_thread, **kwargs):
    """`step` in a thread, once nothing else in this process works in the project's repository. It is tried again and again
    for `wait` seconds (None: until it is free), and no thread waits meanwhile, nor does a cancel. `step` must do nothing
    that matters before it takes the repository (`projects.hold_repository`)."""
    until, pause = None if wait is None else time.monotonic() + wait, 0.05
    while True:
        try:
            return await thread(projects.without_waiting, step, *args, **kwargs)
        except projects.RepositoryBusy:
            if until is not None and time.monotonic() >= until:
                raise
        await asyncio.sleep(pause)
        pause = min(2 * pause, 1.0)


def _request_id(s: dict) -> dict:
    """For `RunnerHub.call`: the id that is kept for what is asked of the session's Mac (`_asked_once`), if any."""
    kept = (s.get("run") or {}).get(TARGET_REQUEST)
    return {"request_id": kept["id"]} if kept else {}


def remote_source(db, s: dict, project) -> dict:
    """What a runner needs to work out which repository a session's workspace borrows its objects from: none with
    `base_only`."""
    return {"repo": (project.repo if project is not None else "") or "",
            "base_only": _borrows_nothing(db, s, project)}


class Runner(HostedRuns):
    def __init__(self, cfg: Config, db: Database, bus: EventBus, scheduler: GpuScheduler, chat=llm.chat,
                 warmer=None, hub=None):
        self.cfg = cfg
        self.hub = hub if hub is not None else NoRunnerHub()
        self.github_auth = None  # MemberGitHub, set by the Manager (issue #63)
        # Maintenance._hand_back, set by it: gives files of the root sandbox back to the daemon user
        self.hand_back: Callable[[Path, Path, str], bool] | None = None
        self.member_keys = None  # MemberKeys, set by the Manager (issue #393)
        self.warmer = warmer or NoWarmer()
        self.db = db
        self.bus = bus
        self.scheduler = scheduler
        self.chat = chat
        self.approval_events: dict[str, asyncio.Event] = {}
        # Per recovered session: the approvals a restart left unanswered, the only ones a regenerated request binds to.
        self._recovery_unanswered: dict[str, set[str]] = {}
        # Of those, the sessions whose CLI has asked since for something that none of these approvals answers.
        self._recovery_past: set[str] = set()
        self._read_clis: dict[str, Any] = {}          # hosted session -> its CLI, while its records are read
        # hosted session -> since when its CLI tries to reach its provider again (monotonic), and the last reason
        self._lost_connections: dict[str, tuple[float, str]] = {}
        self.user_cancelled: set[str] = set()
        self._unended: set[str] = set()  # live runs whose _end_run has not started
        self._sandboxes: dict[str, Sandbox] = {}
        # Runs this process recovered (resumed or ended after a restart) until their end: their sandbox's run-end stop
        # looks for containers an earlier process left (#1118); any other run's makes no Docker call for that (#1122).
        self._recovered_runs: set[str] = set()
        # Of those, the ones for which nothing has stopped yet what an earlier process left (`_stop_earlier_run`).
        self._unswept_runs: set[str] = set()
        self._left_over_clis: dict[str, LeftOverCli] = {}   # for `_stop_cli`, by session
        self._cli_stops: dict[str, list] = {}       # the stops of hosted CLIs that aren't over (`_CliStop`), by session
        self._cli_sessions: dict[str, ClaudeSession | CodexSession | CursorSession | PrintModeSession] = {}
        self._backend_slots = {name: asyncio.Semaphore(max(1, backend.max_sessions))
                               for name, backend in cfg.backends.items()}
        self._held_slots: dict[str, _HeldSlot] = {}   # a hosted run's backend slot, released around approvals
        # Hosted sessions admitted under their member's or App's running cap before their first `running` (which marks
        # HOLDS_PLACE): waiting for a backend slot (#524). sid -> admission key; Manager._scheduler_eligible counts
        # them, and lets them run.
        self.admitted: dict[str, str] = {}
        self._clocks: dict[str, RunClock] = {}         # live run -> its time spent running
        self._deadline_hit: dict[str, str] = {}        # runs their deadline watch cancelled -> the stop reason
        self._app_waits: dict[str, int] = {}           # hosted session -> its MCP calls parked on the App's reply
        self._deadlines_changed = asyncio.Event()      # replaced (and the old one set) when a deadline setting changes
        self._locks = credential_sources.KeyedLocks()
        self.cli_factory = ClaudeSession
        self.codex_factory = CodexSession
        self.cursor_factory = CursorSession
        self.print_mode_factory = PrintModeSession   # every kind: cli backend (#168)
        self.cli_route_ready = cli_route_ready       # its network and llama-server forwarder exist (Q9)
        self.gpu_poll_seconds = 1.0                  # how often a local-model CLI turn re-checks a GPU hold
        self._cli_turns: dict = {}                   # a local-model CLI turn's agent lease on the inference gate
        self._quota_checked: dict[str, float] = {}
        self.checkpointer = Checkpointer(cfg, db, bus)
        self.policy_checks = PolicyChecks()  # rule matching off the event loop, bounded (harness/policy_checks.py)
        self._artifact_answers: OrderedDict[str, bool] = OrderedDict()  # policy fingerprint -> read_artifact offered
        # session id -> (policy fingerprint, offered) from its last refresh, for answers that read its workspace
        self._artifact_session_answers: OrderedDict[str, tuple[str, bool]] = OrderedDict()
        self._checkpoints: dict[str, tuple[asyncio.Task, dict]] = {}   # a session's background checkpoint and its stats, until joined
        self.guard = None                       # gpu_guard.GpuGuard, set by the manager when enabled
        self.ram = None                         # gpu_guard.MemoryWatch (the guard's RAM check), set with the guard
        self.generating: set[str] = set()       # sessions loading the model or calling it (the guard waits for them)
        self.gpu_paused_sessions: set[str] = set()
        self.web = None                         # web_tools.WebTools, set by the manager when enabled
        self.web_overrides: dict = {}           # session id -> WebTools (the canary replays a recorded web, #265)
        self.yields: dict[str, int] = {}        # low-priority session id -> times it stepped aside (guard or a real session)
        self.modules = None                     # modules.ModuleHost (add-on toolkits such as images), set by the manager
        self.app_tools = None                   # apps.AppToolBroker, set by the manager
        self.smart = SmartReviewer(cfg)
        self.settings = None                    # settings_service.SettingsService, set by the manager
        self.last_completion: dict = {}         # tok/s of the latest model turn, for /metrics
        self.gate = InferenceGate()             # shared with the inference endpoint (endpoint.py)
        # Harness tools for hosted Claude Code over MCP (#300): tokens in memory only, one-use grants per allowed call.
        self.mcp_tokens = McpTokens()
        self.mcp_server = McpServer(self.mcp_tokens, self.mcp_tool_schemas, self.mcp_call)
        self.mcp_relay_factory = McpRelay
        self._mcp_grants: dict[str, list[dict]] = {}

    # helpers
    def sandbox(self, s: dict):
        if s["target"] != "tower":
            return self.hub.sandbox(s["target"], s["id"])
        if s["id"] not in self._sandboxes:
            project = self.project_for(s)
            sb_cfg = sandbox_for_project(self.cfg.sandbox, project.sandbox if project else {})
            sid = s["id"]
            sandbox_class = NoDockerSandbox if self.cfg.fake_model is not None else Sandbox
            self._sandboxes[sid] = sandbox_class(
                sid, Path(s["workspace"]), sb_cfg, project=project.name if project else "",
                user_id=session_user_id(s),
                setup=project.setup if project else "", known=self.db.sessions.has_tool_result(sid),
                on_event=lambda type_, data: self._sandbox_event(sid, type_, data),
                disk_limits=lambda: self._disk_limits(sid), install=install_identity(self.cfg.data_dir))
        if s["id"] in self._recovered_runs:
            self._sandboxes[s["id"]].mark_recovered()
        return self._sandboxes[s["id"]]

    def _note_recovered(self, sid: str) -> None:
        """This process recovered the run of `sid`: its sandbox, built now or later, sweeps at the run end (`sandbox`)."""
        self._recovered_runs.add(sid)
        self._unswept_runs.add(sid)
        if sid in self._sandboxes:
            self._sandboxes[sid].mark_recovered()

    def _sandbox_event(self, sid: str, type_: str, data: dict) -> None:
        if type_ == "sandbox_disk_limit":    # internal: the model sees the tool error, the UI the run's stop
            self._quota_checked.pop(sid, None)  # the quota check after this call must not be throttled
        self.bus.emit(sid, type_, data)

    async def _disk_limits(self, sid: str):
        """The disk watchdog's limits for one sandbox command (#525): the workspace quota, a member's account quota,
        and the data drive's free-space floor. The account is re-measured while the command runs, so commands in
        several of a member's sessions at once share what is left rather than each getting all of it."""
        s = self.db.sessions.get_session(sid)
        user_id = session_user_id(s)
        limit = None
        if user_id != OWNER_USER_ID:
            from .storage import settled_usage_bytes
            account = await asyncio.to_thread(self.db.accounts.account_by_id, user_id)
            limit = AccountLimit(int(account["disk_quota_bytes"]) if account is not None else 0,
                                 functools.partial(settled_usage_bytes, self.cfg, user_id))
        return DiskLimits(quota_bytes=self.quota_mb(s) * 2**20,
                          min_free_bytes=int(self.cfg.cleanup.min_free_gb * 2**30), account=limit)

    async def _park_sandbox(self, sid: str) -> None:
        """The session is about to wait on the owner or the GPU guard: stop its idle container (#428). Best effort;
        the next command replaces it with a new one."""
        s = self.db.sessions.get_session(sid)
        if s is None or s.get("backend", "local") != "local":
            return
        sb = self.sandbox(s)
        if hasattr(sb, "stop_if_idle"):
            try:
                await sb.stop_if_idle()
            except Exception:
                log.warning("could not park the sandbox of %s", sid, exc_info=True)

    def session_workspace(self, path: Path) -> projects.SessionWorkspace | None:
        """The session whose workspace `path` is, or lies in (`projects.find_sessions_with`)."""
        data = Path(self.cfg.data_dir).resolve()    # all of this server's workspaces are in it
        if data not in path.parents:
            return None
        for folder in (path, *path.parents):
            if folder == data:
                break
            s = self.db.sessions.get_session(folder.name)      # a session's workspace is named for it
            if s is not None and s["target"] == "tower" and Path(s["workspace"]).resolve() == folder:
                return projects.SessionWorkspace(folder, functools.partial(self._borrows, s),
                                                 admission_key(self.db, s) or OWNER_USER_ID)
        return None

    def _borrows(self, s: dict) -> tuple[bytes, ...]:
        project = self.project_for(s)
        if project is None or s.get("parent_id"):       # a fork has all its objects itself
            return ()
        return projects.borrowed(project.repo, base_only=_borrows_nothing(self.db, s, project))

    def project_for(self, s: dict):
        from . import catalog
        return catalog.get_project(self.cfg, self.db, session_user_id(s), s.get("project") or "")

    def reads_local_sources(self, sid: str) -> bool:
        """Whether session `sid` may clone the repositories on this machine (`local:<name>`): only the owner's own.
        An App's session (a device's counts as one) and a member's may not, nor one whose row doesn't tell."""
        s = self.db.for_app("").sessions.get_session(sid)       # the owner's store: Apps' sessions are in others
        return s is not None and s.get("app_id") == "" and s.get("owner_id") == OWNER_USER_ID

    def workspace(self, s: dict) -> Workspace | RemoteWorkspace:
        model = self.cfg.models[s["model"]]
        project = self.project_for(s)
        limits = resolve_tool_output(self.cfg, project)
        checks = list(project.verify) if project else []
        if s["target"] != "tower":
            return self.hub.workspace(s["target"], s["id"], model.context_tokens,
                                   tool_output=limits, verify_checks=checks)
        defaults = self._app_defaults_for_session(s)
        from . import storage
        user_id = session_user_id(s)
        member = user_id != OWNER_USER_ID
        kits = [kit for rt in self.modules or ()
                if (kit := rt.workspace_toolkit(project, defaults, member)) is not None]
        repos = storage.repos_dir(self.cfg, user_id)
        budget = self._member_clone_budget(user_id) if member else None
        return Workspace(Path(s["workspace"]), self.sandbox(s), repos, model.context_tokens, host_toolkits=kits,
                         public_clone_only=member, clone_max_bytes=budget,
                         local_sources=lambda: self.reads_local_sources(s["id"]),   # asked at each call
                         tool_output=limits, verify_checks=checks)

    def daemon_toolkits(self, s: dict) -> list:
        """Tools that run in the daemon for every target (memory library, web, session search), as enabled for the
        project and narrowed by app.capabilities."""
        if s.get("kind") == "chat":  # Chat gets search/fetch only, never the agent toolkits
            return [self.web] if self.web is not None else []
        if s.get("kind") == TOOLS_ONLY:  # the App's own tools only (#329)
            return []
        project = self.project_for(s)
        defaults = self._app_defaults_for_session(s)
        member = session_user_id(s) != OWNER_USER_ID
        kits = []
        web = self.web_overrides.get(s["id"], self.web)
        if web is not None and self._kit_allowed(project, "web", defaults, "web"):
            kits.append(web)
        for gate, kit in self._module_toolkits(s):
            allowed = (gate.eligible(kit, s) if gate.eligible is not None
                       else self._kit_allowed(project, gate.project_flag, defaults, gate.capability))
            if (gate.members or not member) and allowed:
                kits.append(kit)
        return kits

    @staticmethod
    def _kit_allowed(project, flag: str, defaults: dict, capability: str) -> bool:
        """The project (when there is one) enables the toolkit and app.capabilities doesn't narrow it away."""
        return (project is None or getattr(project, flag, False)) and app_allows(defaults, capability)

    def _module_toolkits(self, session=None) -> list:
        """(ToolGate, toolkit) for each present, switched-on add-on module that offers tools (harness/modules.py)."""
        return self.modules.toolkits(session) if self.modules is not None else []

    def _module_gate(self, kit):
        return self.modules.gate_for(kit) if self.modules is not None and kit is not None else None

    def _module_mutating(self, session=None) -> frozenset:
        return self.modules.mutating_tools(session) if self.modules is not None else frozenset()

    def _app_defaults_for_session(self, s: dict) -> dict:
        if self.settings is None:
            return {}
        return self.settings.app_defaults_for_session(s)

    def artifact_tool_available(self, s: dict) -> bool:
        """Whether this session can call read_artifact. The one source of truth for offering the tool, running it,
        storing artifacts and masking results: a receipt may only point at a tool the model can actually use.

        Synchronous helpers (schemas, result formatting) ask it, so it never matches a rule pattern or reads the
        workspace here. refresh_artifact_availability decides off the event loop before each turn: an answer that
        depends only on the rules is kept by policy fingerprint; one that reads the workspace is this session's, from
        its last refresh. Until then a policy that needs neither is decided here, and any other offers nothing."""
        if s.get("kind", "agent") != "agent" or s.get("backend", "local") != "local":
            return False
        policy = self.policy(s)
        key = policy.fingerprint()
        if policy.depends_on_workspace("read_artifact"):
            held = self._artifact_session_answers.get(s["id"])
            return held is not None and held == (key, True)
        known = self._artifact_answers.get(key)
        if known is not None:
            return known
        try:
            answer = policy.decide("read_artifact", ARTIFACT_PROBE, Budget(0)).action != DENY
        except (SearchTimeLimit, re.error):  # a rule pattern decides it; refresh_artifact_availability will
            return False
        self._remember_artifact_answer(key, answer)
        return answer

    async def refresh_artifact_availability(self, s: dict) -> None:
        """Decide read_artifact's availability for the session's effective policy off the event loop. An answer that
        depends only on the rules is decided once per policy fingerprint (a changed policy has a new one); one that
        reads the workspace is decided at every refresh and kept for this session only. An undecided answer is not
        kept: it offers nothing now and is decided again next time."""
        if s.get("kind", "agent") != "agent" or s.get("backend", "local") != "local":
            return
        policy = self.policy(s)
        key = policy.fingerprint()
        if policy.depends_on_workspace("read_artifact"):
            decision = await self._policy_decide(s["id"], policy, "read_artifact", ARTIFACT_PROBE)
            answers = self._artifact_session_answers
            answers.pop(s["id"], None)
            if not decision.undecided:
                answers[s["id"]] = (key, decision.action != DENY)
                while len(answers) > ARTIFACT_SESSION_ANSWERS:
                    answers.popitem(last=False)
            return
        if key in self._artifact_answers:
            return
        decision = await self._policy_decide(s["id"], policy, "read_artifact", ARTIFACT_PROBE)
        if not decision.undecided:
            self._remember_artifact_answer(key, decision.action != DENY)

    def _remember_artifact_answer(self, key: str, answer: bool) -> None:
        self._artifact_answers[key] = answer
        self._artifact_answers.move_to_end(key)
        while len(self._artifact_answers) > ARTIFACT_ANSWERS:
            self._artifact_answers.popitem(last=False)

    async def _policy_decide(self, sid: str, policy, name: str, args: dict) -> Decision:
        """policy.decide on the policy pool; a rule that cannot be decided is an undecided DENY."""
        return await self.policy_checks.decide(sid, lambda budget: policy.decide(name, args, budget), policy)

    @staticmethod
    def delegate_edit_available(s: dict) -> bool:
        """Whether this session is offered, and may run, delegate_edit and apply_delegated_edit: harness-managed
        local-model agent sessions on the tower with a workspace (#157). Runner targets, hosted CLIs and chat never."""
        return (s.get("kind", "agent") == "agent" and s.get("backend", "local") == "local"
                and s.get("target") == "tower" and bool(s.get("workspace")) and not s.get("workspace_removed"))

    def tool_schemas(self, s: dict, ws) -> list[dict]:
        if s.get("kind") == "chat":
            return self.web.schemas() if self.web is not None else []
        if s.get("kind") == TOOLS_ONLY:
            return self.app_tools.schemas(s) if self.app_tools is not None else []
        schemas = ws.schemas()
        if self.artifact_tool_available(s):
            schemas = schemas + [READ_ARTIFACT_SCHEMA]
        if self.delegate_edit_available(s):
            schemas = schemas + [delegate_edit.PROPOSE_SCHEMA, delegate_edit.APPLY_SCHEMA]
        for kit in self.daemon_toolkits(s):
            schemas = schemas + kit.schemas()
        if self.app_tools is not None and s.get("app_tools") and session_user_id(s) == OWNER_USER_ID:
            schemas = schemas + self.app_tools.schemas(s)
        return schemas

    def split_mode(self, s: dict) -> bool:
        """Whether this hosted session runs in split mode (#427): the CLI keeps its token and has no workspace, and its
        shell and file tools are the harness MCP server's, running on the session sandbox."""
        backend = self.cfg.backends.get(s.get("backend", "local"))
        return (backend is not None and backend.tool_mode == "split" and s.get("backend") in MCP_BACKENDS
                and s.get("kind", "agent") == "agent" and bool(s.get("workspace")))

    def split_workspace(self, s: dict) -> Workspace:
        """The session's tools for split mode. A hosted CLI's model isn't one of the configured local models, so the
        file tools size their reads by the default model's context."""
        known = s["model"] in self.cfg.models
        return self.workspace(s if known else {**s, "model": self.cfg.default_model})

    @staticmethod
    def split_tool_names(s: dict) -> frozenset[str]:
        """The split-mode tools this session gets: all of SPLIT_TOOLS, or only run_shell under bash-only (#638)."""
        if s.get("tool_profile") == tool_profiles.BASH_ONLY:
            return tool_profiles.BASH_ONLY_SPLIT_TOOLS
        return frozenset(SPLIT_TOOLS)

    def split_schemas(self, s: dict) -> list[dict]:
        names = self.split_tool_names(s)
        return [t for t in self.split_workspace(s).schemas() if t["function"]["name"] in names]

    def mcp_tool_schemas(self, sid: str) -> list[dict]:
        """The daemon tools a hosted Claude Code or Codex session may call over MCP: web, session search, memory
        library and images as enabled for its project and app, plus app-registered tools. Never remote control or
        skills."""
        s = self.db.sessions.get_session(sid)
        if s is None or s.get("kind") == "chat" or s.get("backend") not in MCP_BACKENDS:
            return []
        served = [k for k in (self.web_overrides.get(sid, self.web),) if k is not None]
        served += [kit for gate, kit in self._module_toolkits() if gate.mcp]
        schemas = [schema for kit in self.daemon_toolkits(s) if kit in served for schema in kit.schemas()]
        if self.split_mode(s):
            schemas = self.split_schemas(s) + schemas
        if self.app_tools is not None and s.get("app_tools") and session_user_id(s) == OWNER_USER_ID:
            schemas = schemas + self.app_tools.schemas(s)
        return schemas

    def _grant_mcp(self, sid: str, name: str, args: dict, call_id: str, approval_call_id: str = "",
                   approval_id: str | None = None) -> None:
        """Record that the policy allowed this mcp__harness__ call, so the MCP endpoint runs it exactly once. A call
        Claude regenerated after --resume keeps the call id its approval was recorded under (the memory library
        looks the approval up by it). `approval_id`: the approval it runs on, as in `_write_approval`. It replaces an
        earlier grant of the same call that was never taken."""
        bare = mcp_harness_tool(name)
        if bare is not None:
            grant = {"tool": bare, "args": canonical_args(args), "call_id": call_id}
            kept = [g for g in self._mcp_grants.get(sid) or [] if {key: g[key] for key in grant} != grant]
            self._mcp_grants[sid] = [*kept, {**grant, "approval_call_id": approval_call_id or call_id,
                                             "approval_id": approval_id}]

    def _take_mcp_grant(self, sid: str, name: str, args: dict, tool_use_id: str) -> dict | None:
        grants = self._mcp_grants.get(sid) or []
        wanted = canonical_args(args)
        for grant in grants:
            if grant["tool"] == name and grant["args"] == wanted and (not tool_use_id
                                                                      or grant["call_id"] == tool_use_id):
                grants.remove(grant)
                return grant
        return None

    async def mcp_call(self, sid: str, name: str, args: dict, tool_use_id: str = "") -> tuple[str, bool]:
        """Run one MCP tools/call for a hosted session. Only a call the policy already allowed (or the user approved)
        through can_use_tool runs; Claude Code records the result in the transcript as an ordinary tool_result."""
        grant = self._take_mcp_grant(sid, name, args, tool_use_id)
        if grant is None:
            return ("Error: this call was not allowed through the harness approval policy. Call the tool normally "
                    "so the harness can decide it."), False
        s = self.db.sessions.get_session(sid)
        if s is None or name not in {t["function"]["name"] for t in self.mcp_tool_schemas(sid)}:
            return f"Error: unknown tool {name!r}", False
        try:
            with telemetry.span("mcp_tool_call", {"gen_ai.tool.name": name, "harness.backend": s["backend"]}):
                output = await self._dispatch_mcp(s, grant["approval_call_id"], name, args, grant["approval_id"],
                                                  grant["call_id"])
        except (ToolError, OSError, UnicodeError) as e:
            return self._error_result(s, name, args, e), False
        self._taint_from_result(s, name, args, output)  # MCP results are untrusted content like the native tools' (#262)
        # The hosted model gets the native loop's context-only banner (#653); _record_cli_tool_result drops it again.
        tainted = isinstance(output, ToolOutput) and bool(output.taint)
        return (self._context_banner(s, name, tainted=tainted)
                + (output.text if isinstance(output, ToolOutput) else str(output))), True

    def _shell_within_budget(self, s: dict, args: dict) -> dict:
        """`run_shell` args whose timeout does not outlast a member's or an App's run budget (#524)."""
        left = self._time_left(s)
        if left is None:
            return args
        try:
            asked = int(args.get("timeout") or 120)
        except (TypeError, ValueError):
            asked = 120
        return {**args, "timeout": max(1, min(asked, math.ceil(left)))}

    async def _split_call(self, s: dict, name: str, args: dict, call_id: str = "",
                          approval_id: str | None = None) -> str:
        """A split-mode shell or file call: the same Workspace tools and Sandbox.exec the native loop runs, with the
        same argument checks and output bound. `call_id`: the call its approval was recorded under; `approval_id`:
        that approval, as in `_write_approval`."""
        if name == "run_shell":
            args = self._shell_within_budget(s, args)
        ws = self.split_workspace(s)
        schema = next(t for t in ws.schemas() if t["function"]["name"] == name)
        binding = self._approved_binding(s["id"], {"id": call_id, "approval_id": approval_id}, name, args)
        try:
            checked = validate_args(schema, args)
            output = await (ws.call(name, checked) if binding is None else ws.write_bound(name, checked, binding))
        except TypeError as e:
            raise ToolError(f"bad arguments for {name}: {e}") from None
        if name == "run_shell":
            limits = resolve_tool_output(self.cfg, self.project_for(s))
            output = truncate_middle(output, clamp_tool_limit(args.get("max_chars"), limits.run_shell_chars,
                                                              limits.run_shell_chars_max))
        elif name in ("write_file", "edit_file") and args.get("path"):
            await self.db.for_session(s["id"]).awrite(self._touch, s["id"], str(args["path"]).replace("\\", "/"))
        return output

    def _touch(self, sid: str, *paths: str) -> None:
        """Add `paths` to the files the run touched. Run it in a writer job: the list is read and extended in one
        transaction."""
        touched = list(self.db.sessions.get_session(sid)["run"].get("files_touched") or [])
        added = [path for path in paths if path not in touched]
        if added:
            self.db.sessions.patch_run(sid, files_touched=(touched + added)[:agent_state.FILES_MODIFIED_MAX])

    async def _resume_from_app(self, sid: str) -> None:
        """A hosted session the App answered runs again once nothing else parks it (another call waiting on the App, a
        pending approval), unless it ended meanwhile (a cancel while it waited)."""
        self._drop_app_wait(sid)

        def resume() -> None:
            status = self._hosted_status(sid)
            if self.db.sessions.get_session(sid)["status"] == "waiting_app" and status != "waiting_app":
                self._status_writer(sid, status, {})()
        await self.db.for_session(sid).awrite(resume)

    def _drop_app_wait(self, sid: str) -> None:
        waits = self._app_waits.get(sid, 1) - 1
        if waits > 0:
            self._app_waits[sid] = waits
        else:
            self._app_waits.pop(sid, None)

    async def _dispatch_mcp(self, s: dict, call_id: str, name: str, args: dict, approval_id: str | None = None,
                            cli_call_id: str = ""):
        if name in SPLIT_TOOLS and self.split_mode(s):
            return await self._split_call(s, name, args, call_id, approval_id)
        if self.app_tools is not None and name in self.app_tools.names(s):
            sid = s["id"]
            parked = {"waiting": False}

            def wait() -> None:
                parked["waiting"] = True
                self._app_waits[sid] = self._app_waits.get(sid, 0) + 1

                def park() -> None:  # the look and the status are one write: no cancel comes between them (#1363)
                    if self.db.sessions.get_session(sid)["status"] == "running":
                        self._status_writer(sid, self._hosted_status(sid), {})()
                self.db.for_session(sid).write(park)

            async def resume() -> None:
                parked["waiting"] = False
                await self._resume_from_app(sid)
            # Parked on the App's reply: its time does not count toward the run's budget (#524).
            own = {"cli_call_id": cli_call_id} if cli_call_id not in ("", call_id) else {}
            try:
                return await self.app_tools.call(s, call_id, name, args, on_wait=wait, on_resume=resume, **own)
            finally:
                if parked["waiting"]:  # cancelled while it waited (a provider limit, a deadline): no reply to resume
                    self._drop_app_wait(sid)
        kit = next(k for k in self.daemon_toolkits(s) if name in k.tool_names)
        gate = self._module_gate(kit)
        if gate is not None and gate.workspace:
            return await self._call_workspace_kit(s["id"], s, None, kit, name, args)
        if getattr(kit, "wants_session", False):
            return await kit.call(name, args, session=s, call_id=call_id)
        return await kit.call(name, args)

    def policy(self, s: dict) -> Policy | ChatPolicy | AppToolsPolicy:
        if s.get("kind") == "chat":
            return ChatPolicy()
        if s.get("kind") == TOOLS_ONLY:
            return AppToolsPolicy(t["name"] for t in (s.get("app_tools") or []))
        project = self.project_for(s)
        servers = (project.mcp_servers if project and project.owner_id == OWNER_USER_ID
                   and session_user_id(s) == OWNER_USER_ID and s.get("backend", "local") == "local"
                   and s.get("target", "tower") == "tower" and module_effective(self.cfg, "mcp_client") else [])
        rules = (project.rules if project else []) + [r for server in servers for r in server.get("rules", [])]
        return Policy(rules, repo=bool(project and project.repo), mcp_servers=[server["name"] for server in servers],
                      workspace_root=Path(s["workspace"]) if s.get("workspace") else None,
                      remote=s.get("target", "tower") != "tower")

    def quota_mb(self, s: dict) -> int:
        project = self.project_for(s)
        default = (self.cfg.runners[s["target"]].workspace_quota_mb if s["target"] in self.cfg.runners
                   else self.cfg.cleanup.workspace_quota_mb)
        return (project.quota_mb if project and project.quota_mb else 0) or default

    async def _review_ask(self, s: dict, name: str, args: dict, decision) -> dict:
        """Consult the smart reviewer for a tagged ASK. Never auto-denies; failures stay pending."""
        extra = {"status": "pending", "smart": {}}
        if decision.action != ASK or self._taint_of(s):  # a tainted session is never auto-approved
            return extra
        project = self.cfg.projects.get(s["project"])
        repo = bool(project and project.repo)
        _eligibility, review = await self.smart.consider(self.db, self.policy(s), name, args, decision, repo=repo)
        if review is None:
            return extra
        auto = self.smart.should_auto_approve(review)
        record = sanitized_record(review, policy_fingerprint=self.policy(s).fingerprint(),
                                  mode=review.mode, outcome=self.smart.classify(review, auto), tool=name)
        extra["smart"] = {k: record[k] for k in ("recommendation", "confidence", "reason", "risk_flags",
                                                 "mode", "provider", "model", "outcome", "escalate_reason")}
        extra["_record"] = record
        extra["status"] = "approved" if auto else "pending"
        extra["note"] = "smart reviewer: deterministic gate and hosted model both allowed this call" if auto else ""
        return extra

    def _persist_ask(self, sid: str, existing: dict, extra: dict) -> dict:
        record = extra.pop("_record", None)
        existing["status"] = extra.get("status", "pending")
        existing["smart"] = extra.get("smart") or {}
        if extra.get("note"):
            existing["note"] = extra["note"]
        public = {k: existing[k] for k in ("id", "tool_call_id", "tool", "args", "reason", "detail") if k in existing}
        if existing.get("smart"):
            public["smart"] = existing["smart"]

        def persist_ask() -> None:
            self.db.sessions.insert_approval(existing)
            if record is not None:
                persist_review(self.db, sid, existing["id"], record)
                self.bus.emit(sid, "smart_review", record)
            if existing["status"] == "approved":
                self.bus.emit(sid, "approval_auto_approved", {"id": existing["id"], **(record or {})})
                namespace_audit.record(self.db, self.db.sessions.get_session(sid),
                                       audit_context.AuditContext("system", "system", "", "agent"),
                                       "approval.auto_decide", target=existing["id"], kind="approval",
                                       metadata={"decision": "approved"})
            else:
                # #1077: the session is waiting_approval before anyone hears of the request, in the same write, so
                # a reader acting on the notification (or the event) finds the approval in `pending_approvals`.
                self._status_writer(sid, "waiting_approval", {})()
                self.bus.emit(sid, "approval_requested", public)
        with operation_audit.operation(
                self.db, audit_context.AuditContext("system", "system", "", "agent"),
                existing["id"], "approval.auto_decide",
                {"session_id": sid, "decision": "approved", "reviewer_mode": (record or {}).get("mode")},
                enabled=existing["status"] == "approved" and operation_audit.owner_session(self.db.sessions.get_session(sid))):
            self.db.for_session(sid).write(persist_ask)
        return existing

    def _member_clone_budget(self, user_id: str, *, settled: bool = False) -> int | None:
        """Bytes a member clone may still write. None means uncapped (owner). 0 when the account can't be measured:
        this must not fail, since ending a run builds its workspace too, and `_over_quota` stops the run. `settled`
        tries twice, where no room would end the run; it blocks, so run that in a thread."""
        if user_id == OWNER_USER_ID:
            return None
        account = self.db.accounts.account_by_id(user_id)
        if account is None:
            return 0
        from .storage import AccountUsageError, account_usage_bytes, settled_usage_bytes
        measure = settled_usage_bytes if settled else account_usage_bytes
        try:
            return max(0, int(account["disk_quota_bytes"]) - measure(self.cfg, user_id))
        except AccountUsageError:
            return 0

    def _status_writer(self, sid: str, status: str, fields: dict):
        def set_status() -> None:
            clock = self._clocks.get(sid)
            if status != "cancelled" and self._is_cancelled(sid):
                return      # a late call of a hosted CLI, say. Only a message starts the session again, with a run of its own.
            self.db.sessions.update_session(sid, status=status, **fields)
            if "run" not in fields and (status == "running" or (clock is not None and clock.since is not None)):
                # Its first `running` marks its place; leaving `running` records the time it has spent (#524).
                self.db.sessions.patch_run(sid, **{HOLDS_PLACE: True, RUN_SECONDS: self._run_seconds(sid)})
            self._flag_end_pending(sid, status)
            self.bus.emit(sid, "status", {"status": status, **{k: v for k, v in fields.items()
                                                                 if k in ("stop_reason", "answer")}})
            # A status change can free room under a cap (a run ending, a session given its place) or change what
            # counts: let ineligible waiters try again.
            self.db.after_commit(lambda: self._tick_clock(sid))
            self.db.after_commit(self.scheduler.recheck)
        return set_status

    def _is_cancelled(self, sid: str) -> bool:
        brief = self.db.sessions.session_brief(sid, kind=None)
        return brief is not None and brief["status"] == "cancelled"

    def _tick_clock(self, sid: str) -> None:
        """Count the live run's time in `running` only: queue, approval, Mac and App waits are not its time (#524).
        Called after each status commit; it follows the status committed last, not the one that write set, since
        commits' callbacks can run out of order (an awaited write's after a later blocking one's)."""
        clock = self._clocks.get(sid)
        if clock is None:
            return
        s = self.db.sessions.get_session(sid)
        clock.set_running(s is not None and s["status"] == "running")

    def _run_seconds(self, sid: str) -> float:
        clock = self._clocks.get(sid)
        return clock.seconds() if clock is not None else 0.0

    def _time_left(self, s: dict) -> float | None:
        """Seconds a member's or an App's run has left (`max_run_seconds`); None for the owner's or without a cap."""
        limit = float(self.cfg.max_run_seconds or 0)
        if limit <= 0 or not admission_key(self.db, s):
            return None
        return limit - self._run_seconds(s["id"])

    def _flag_end_pending(self, sid: str, status: str) -> None:
        """Inside the write that sets `status`: mark a live run's final status as awaiting its _end_run."""
        if status in ACTIVE or sid not in self._unended:
            return
        self.db.sessions.patch_run(sid, **{END_PENDING: True})

    def set_status(self, sid: str, status: str, **fields) -> None:
        self.db.for_session(sid).write(self._status_writer(sid, status, fields))

    async def _await_approval_status(self, sid: str) -> None:
        """Park the session as `waiting_approval` for a pending approval. A new ask set it already, with the request
        (`_persist_ask`); an approval found pending again (a retried or recovered call) sets it here."""
        s = self.db.sessions.get_session(sid)
        if s is None or s["status"] != "waiting_approval":
            await self.aset_status(sid, "waiting_approval")

    async def aset_status(self, sid: str, status: str, **fields) -> None:
        """`set_status` for the event loop. A final status waits for the background checkpoint, so a session that
        reads as finished has its checkpoints."""
        if status not in ACTIVE:
            await self._join_checkpoint(sid)
        await self.db.for_session(sid).awrite(self._status_writer(sid, status, fields))

    async def _acquire(self, sid: str, front: bool = False) -> None:
        if self.scheduler.holder == sid:
            return
        s = self.db.sessions.get_session(sid)
        if s["status"] != "queued":
            await self.aset_status(sid, "queued")
        if self.guard is not None and self.guard.active:
            self.note_gpu_pause(sid)
        with telemetry.span("gpu_slot_wait", {"harness.queue_front": front}):
            await self.scheduler.acquire(sid, front=front)
        await self.aset_status(sid, "running")

    # GPU contention (gpu_guard.py)
    def note_gpu_pause(self, sid: str) -> None:
        """Tell a session (and the phone) that the GPU is paused. Once per pause."""
        if sid in self.gpu_paused_sessions or self.guard is None:
            return
        self.gpu_paused_sessions.add(sid)
        self.bus.emit(sid, "gpu_paused", {"reason": self.guard.describe(self.guard.reasons), "reasons": self.guard.reasons,
                                          "resume_after_seconds": self.guard.cfg.resume_after_seconds})

    def gpu_paused_waiting(self) -> bool:
        """A session the pause held is still active: it will want the model when the hold ends. Checked live, since
        the set is cleared only on resume and a held session may be cancelled, fail or be deleted meanwhile."""
        for sid in self.gpu_paused_sessions:
            s = self.db.sessions.get_session(sid)
            if s is not None and s["status"] in ACTIVE:
                return True
        return False

    def gpu_resumed(self, seconds: float) -> None:
        for sid in sorted(self.gpu_paused_sessions):
            self.bus.emit(sid, "gpu_resumed", {"seconds": round(seconds)})
        self.gpu_paused_sessions.clear()

    async def _gpu_gate(self, sid: str) -> None:
        """Before a model call: while the guard has the GPU paused, step aside and wait first in line."""
        low = sid in self.scheduler.low_priority
        while (self.guard is not None and self.guard.active) or (low and self.scheduler.real_waiting()):
            if low:
                self.yields[sid] = self.yields.get(sid, 0) + 1  # the canary restarts a task it was suspended in
            self.scheduler.release(sid)
            if self.guard is not None and self.guard.active:
                await self._park_sandbox(sid)
            await self._acquire(sid, front=not low)

    def memory_low(self) -> bool:
        return self.ram is not None and self.ram.low()

    def model_load_low(self) -> bool:
        """Would loading the model leave available RAM under the threshold?"""
        return self.ram is not None and self.ram.load_low()

    async def _memory_gate(self, sid: str, what: str, *, load: bool = False) -> None:
        """Before adding load (loading the model, starting a worker container): wait while available RAM is under
        the resource guard's threshold. The session and the phone hear about it once per wait."""
        low = self.model_load_low if load else self.memory_low
        if not low():
            return
        started = time.monotonic()
        status = self.ram.status()
        await self.bus.aemit(sid, "waiting_memory", {"reason": self.ram.describe(status), "waiting_for": what,
                                                     "available_bytes": status["available_bytes"],
                                                     "threshold_bytes": status["threshold_bytes"]})
        while low():
            await asyncio.sleep(self.ram.poll_seconds)
        await self.bus.aemit(sid, "memory_recovered", {"seconds": round(time.monotonic() - started)})

    async def _memory_wait(self, sid: str, model) -> None:
        """A parked or sleeping model waits for memory before it loads."""
        if self.model_load_low() and await self.warmer.state(model) in (SLEEPING, UNLOADED):
            await self._memory_gate(sid, "local model", load=True)

    async def _model_call(self, sid: str, *args, discard: Callable[[], bool] | None = None,
                          **kwargs) -> llm.Completion:
        """self.chat, gated on the GPU guard. A call cut off because the guard stopped the model server (a game
        started and the turn outlasted the drain timeout, or the server was parked under it) is retried instead of
        failing. The session is in `generating` (the guard's lease: it won't unload the model) from before a parked
        model is loaded until the call ends. `discard` drops the cut-off call's streamed text before the retry and
        says whether clients saw some of it (#1108)."""
        model = args[0] if args and isinstance(args[0], ModelConfig) else None
        while True:
            await self._gpu_gate(sid)
            if model is not None:
                await self._memory_wait(sid, model)
            self.generating.add(sid)
            turn = None
            try:
                if model is not None:
                    await self.warmer.ensure_loaded(model)
                    if self.guard is not None and self.guard.active:
                        continue  # a hold began while the model was loading
                turn = await self.gate.agent_turn()  # endpoint requests (an editor, a script) go first
                with telemetry.span("chat", {"gen_ai.operation.name": "chat",
                                             "gen_ai.request.model": getattr(args[0], "name", "") if args else ""}):
                    completion = await self.chat(*args, **kwargs)
                    telemetry.annotate(self._chat_attributes(completion))
                return completion
            except llm.LLMError as e:
                if self.guard is not None and self.guard.active:
                    reason = "model server paused for the GPU"
                elif model is not None and self.warmer.parked(model) and not self.warmer.blocked():
                    reason = "model server was unloaded"  # the next pass loads it again (it can: nothing blocks it)
                else:
                    raise
                await self.bus.aemit(sid, "llm_retry", {"attempt": 0, "error": f"{reason}: {e}"[:500],
                                                        "discard_partial": discard() if discard else False})
            finally:
                self.generating.discard(sid)
                if turn is not None:
                    await turn.release()

    @staticmethod
    def _chat_attributes(c: llm.Completion) -> dict:
        return {"gen_ai.usage.input_tokens": c.prompt_tokens, "gen_ai.usage.output_tokens": c.completion_tokens,
                "harness.cache_read_tokens": c.cache_tokens, "harness.prompt_ms": c.prompt_ms or None,
                "harness.decode_ms": c.decode_ms or None}

    # runner targets (the MacBook)
    async def _wait_for_target(self, sid: str) -> None:
        """Hold a session whose target is offline in `waiting_target`, without the GPU, until it's back."""
        s = self.db.sessions.get_session(sid)
        target = s["target"]
        if target == "tower" or self.hub.online(target):
            return
        grace = self.hub.startup_grace()
        if grace > 0:  # just after a daemon restart the runner hasn't had a chance to reconnect yet
            try:
                await asyncio.wait_for(self.hub.wait_online(target), timeout=grace)
                return
            except asyncio.TimeoutError:
                pass
        held = self.scheduler.holder == sid
        previous = s["status"]
        self.scheduler.release(sid)
        since = time.monotonic()

        def waiting() -> None:
            self._status_writer(sid, "waiting_target", {})()
            self.bus.emit(sid, "target_waiting", {"target": target})
        await self.db.for_session(sid).awrite(waiting)
        await self.hub.wait_online(target)
        status = "waiting_approval" if previous == "waiting_approval" else "queued"

        def online() -> None:
            self._status_writer(sid, status, {})()
            self.bus.emit(sid, "target_online", {"target": target, "seconds": round(time.monotonic() - since)})
        await self.db.for_session(sid).awrite(online)
        if held:
            await self._acquire(sid)

    async def _remote_call(self, sid: str, ws: RemoteWorkspace, name: str, args: dict) -> str:
        s = self.db.sessions.get_session(sid)
        policy = self.policy(s) if s is not None else None
        direct = {"direct": True} if isinstance(policy, Policy) and policy.needs_direct_path(name, args) else {}
        return await self._remote_await(sid, ws, name, ws.call(name, args, **direct))

    async def _remote_await(self, sid: str, ws: RemoteWorkspace, name: str, coro) -> Any:
        """A runner call that may outlive the runner's connection (the lid closed mid-command): once the runner
        is offline the session gives up the GPU and shows as waiting; the call itself keeps waiting for its result.
        `name` is the tool call that this interrupts, '' for none."""
        task = asyncio.ensure_future(coro)
        waiting_since, cancelled = None, False
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=TARGET_CHECK_SECONDS)
                if done:
                    return task.result()
                offline = not self.hub.online(ws.target)
                if offline and waiting_since is None:
                    waiting_since = time.monotonic()
                    self.scheduler.release(sid)

                    def wait_for_target() -> None:  # one commit, so nobody sees the status without its target
                        self._status_writer(sid, "waiting_target", {})()
                        self.bus.emit(sid, "target_waiting", {"target": ws.target, **({"during": name} if name else {})})
                    await self.db.for_session(sid).awrite(wait_for_target)
                elif not offline and waiting_since is not None:
                    await self.bus.aemit(sid, "target_online", {"target": ws.target,
                                                         "seconds": round(time.monotonic() - waiting_since)})
                    waiting_since = None
                    await self._acquire(sid)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if waiting_since is not None:
                await self.bus.aemit(sid, "target_online", {"target": ws.target,
                                                     "seconds": round(time.monotonic() - waiting_since)})
                if not cancelled:   # also when the answer came with the cancel, which must not wait for the GPU
                    await self._acquire(sid)

    async def _while_online(self, target: str, asked):
        """What `asked`, a request to `target`, answers. RunnerOffline once the target is offline: it is given up then, as
        by a cancel."""
        task = asyncio.ensure_future(asked)
        try:
            while not task.done():
                if not self.hub.online(target):
                    raise RunnerOffline(f"the {target} is offline or asleep")
                await asyncio.wait({task}, timeout=TARGET_CHECK_SECONDS)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _asked_once(self, s: dict, op: str, ask: Callable[[dict], Awaitable[Any]], anew: bool = True):
        """`ask` of the session as it is now: a request to its Mac that must not be carried out twice. Its id is kept
        (TARGET_REQUEST) from before it is sent until whoever records the answer removes it. When it was given up, because
        the Mac slept and the run was cancelled or the Server stopped, the next one to ask gets the answer to the same
        request. If that one failed, it is asked anew, unless `anew` is False. A clone that takes too long is still at
        work: another one would remove what it writes, so its id stays."""
        def over(e: RunnerError) -> bool:
            return op != "prepare" or e.kind != "timeout"
        sid = s["id"]
        s = self.db.sessions.get_session(sid) or s
        kept = (s.get("run") or {}).get(TARGET_REQUEST) or {}
        said = {"said": True} if kept.get("op") == op and kept.get("said") else {}
        if kept.get("op") == op:
            try:
                answer = await ask(s)
                if op != "refresh_origin":      # what a fetch brought can be hours old by now
                    return answer
            except RunnerError as e:            # so can what it failed of: a connection that the sleep cut, say
                if not anew and over(e):
                    self.db.sessions.unset_run(sid, TARGET_REQUEST)
                if not anew or not over(e):
                    raise
                log.info("session %s: the %s that its Mac was asked for before failed: %s", sid, op, e.kind)
        run = self.db.sessions.patch_run(sid, **{TARGET_REQUEST: {"id": uuid.uuid4().hex[:12], "op": op, **said}})
        try:
            return await ask({**s, "run": run or {}})
        except RunnerError as e:    # an answer too
            if over(e):
                self.db.sessions.unset_run(sid, TARGET_REQUEST)
            raise

    # main entry
    async def run(self, sid: str, recovered: bool = False) -> None:
        trace = self._session_trace(sid)
        if not trace:
            await self._run(sid, recovered)
            return
        s = self.db.sessions.get_session(sid)
        attrs = {"harness.session_id": sid, "harness.backend": s.get("backend", "local"),
                 "gen_ai.request.model": s["model"], "harness.recovered": recovered}
        if parent_id := (s or {}).get("parent_id"):  # a fork has a trace of its own; this links it to its parent (#1107)
            attrs["harness.parent_session_id"] = parent_id
        with telemetry.tracer().session_run(trace, float(trace.get("started_at") or s["created_at"]),
                                            trace.get("last_stop"), attrs) as root:
            try:
                await self._run(sid, recovered)
            finally:
                self._trace_run_stopped(sid, trace, root)

    def _trace_run_stopped(self, sid: str, trace: dict, root) -> None:
        """Record the run's end on the session so the next run's `idle` span starts there."""
        s = self.db.sessions.get_session(sid)
        if s is None:  # deleted while running
            return
        root.set({"harness.status": s["status"]})
        self.db.sessions.patch_run(sid, trace={**(s["run"].get("trace") or trace), "last_stop": time.time()})

    def _session_trace(self, sid: str) -> dict:
        """The session's persisted trace ids ({} when tracing is off), created on its first traced run."""
        if not telemetry.tracer().enabled:
            return {}
        s = self.db.sessions.get_session(sid)
        if s is None:
            return {}
        trace = s["run"].get("trace") or {}
        if not trace.get("trace_id"):
            trace = {**telemetry.tracer().new_trace(), "started_at": s["created_at"]}
            self.db.sessions.patch_run(sid, trace=trace)
        return trace

    async def _run(self, sid: str, recovered: bool = False) -> None:
        self._unended.add(sid)
        if recovered:
            self._note_recovered(sid)
        s = self.db.sessions.get_session(sid)
        # A recovered run goes on from the time it had spent running (a new run starts at 0: new_run() drops it).
        self._clocks[sid] = RunClock(spent=float(((s or {}).get("run") or {}).get(RUN_SECONDS) or 0))
        started_at = ((s or {}).get("run") or {}).get("started_at")  # tells this run from one a message queues next
        watch = None
        try:
            # Every run: both deadlines are live settings, so one turned on mid-run applies to it too.
            watch = asyncio.create_task(self._watch_deadlines(sid, asyncio.current_task(), started_at))
            if s is not None and s["status"] == "cancelled":    # after it was queued and before this run began
                await self._stop_earlier_run(s)     # a hosted CLI's container goes below, with `_stop_cli`
                self._recovered_runs.discard(sid)
                return
            if s is not None and access_ended(self.db, s):
                await finish_then_cancel(self._record_cancel_and_end(sid))
                return
            if s is not None and FINISH_ANSWER in s["run"] and await finish_then_cancel(self._finish_kept(sid, s)):
                return
            if s.get("kind") == TOOLS_ONLY and s.get("backend", "local") not in TOOLS_ONLY_BACKENDS:
                raise ToolsOnlyUnsupported(f"backend {s['backend']!r} can't run App-tools-only sessions")
            if s.get("backend", "local") != "local":
                await self._run_cli(sid, recovered=recovered)
                return
            if not self.cfg.modules.local_model:
                raise CliBackendError("the local model is disabled in this service profile")
            await self._run_local(sid, s, recovered)
        except asyncio.CancelledError:
            if sid in self._deadline_hit and sid not in self.user_cancelled:
                await finish_then_cancel(self._end_on_deadline(sid, self._deadline_hit[sid], started_at))
            else:
                await self._take_pending_cancel(sid, cancelled=True)
            raise
        except ApprovalExpired:
            if await self._take_pending_cancel(sid):
                return
            # One unit, as on the time budget: a daemon stop meanwhile must not leave the run active.
            await finish_then_cancel(self._end_on_deadline(sid, "approval_expired", started_at))
        except CliBackendError as e:
            if await self._take_pending_cancel(sid):
                return
            message = str(e)
            code = (TOOLS_ONLY_UNSUPPORTED if isinstance(e, ToolsOnlyUnsupported)
                    else e.code or self._cli_failure_code(self.db.sessions.get_session(sid), message))
            await self._fail_run(sid, code, message, code in ("model_unavailable", "provider_unavailable"),
                                 f"{code}: {message}")
        except SandboxUnavailable as e:
            await self._fail_run(sid, "backend_unavailable", str(e), True, f"sandbox_unavailable: {e}")
        except (projects.GitError, RunnerError) as e:
            said = projects.tell(f"the run of {sid} ended", e)
            await self._fail_run(sid, "workspace_error", said, False, f"workspace_error: {said}")
        except llm.LLMError as e:
            # The model call failed after its retries (#915): the model's failure, not a daemon bug, so no traceback.
            if await self._take_pending_cancel(sid):
                return
            log.warning("session %s model call failed: %s", sid, first_part(str(e), 200))
            await self._fail_run(sid, "model_error", str(e), e.retryable, f"model_error: {e}")
        except Exception as e:  # noqa: BLE001 - a crash must not leave the session looking active
            if await self._take_pending_cancel(sid):
                return
            log.exception("session %s crashed", sid)
            said = f"{type(e).__name__}: {projects.shown(e) if isinstance(e, subprocess.SubprocessError) else e}"
            await self._fail_run(sid, "internal_error", said, True, f"internal_error: {said}")
        finally:
            if watch is not None:
                watch.cancel()
            await asyncio.shield(self._keep_run_seconds(sid, started_at))
            self._deadline_hit.pop(sid, None)
            await asyncio.shield(self._stop_cli(sid))
            if self.modules is not None:
                await asyncio.shield(self.modules.end_session(sid))
            self.scheduler.release(sid)
            self.admitted.pop(sid, None)
            # Not every final status goes through set_status (a CLI's result, a final reply): a session its member's
            # or App's cap held back may run now.
            self.scheduler.recheck()
            self.user_cancelled.discard(sid)
            self._unended.discard(sid)
            self._clocks.pop(sid, None)
            self._app_waits.pop(sid, None)

    async def _watch_deadlines(self, sid: str, run: asyncio.Task, started_at) -> None:
        """Stop the run at a deadline wherever it is (#524), like a cancel but ending `done`:
        - a member's or an App's time running reaching `max_run_seconds` (a model call, compaction, a tool, a delegated
          call). The clock stops while the run is parked, so this follows the clock rather than a fixed deadline;
        - an approval past `approval_timeout_seconds` that the run is not waiting on itself (e.g. a recovered run
          held for its offline Mac first): it is denied as expired. One the run waits on, `_wait_approval` expires.
          One that nothing waits for (`_left_over`: a hosted run's, from before a restart) closes, and the run goes on.
        It watches its own run (`started_at`) only: once that has ended, a run a message queued next is not its."""
        while True:
            s = self.db.sessions.get_session(sid)
            if s is None or s["status"] not in ACTIVE or s["run"].get("started_at") != started_at:
                return
            waits = [30.0]  # a new approval or a resumed clock is noticed within this
            left = self._time_left(s)
            if left is not None:
                if left <= 0:
                    self._stop_on_deadline(sid, run, "budget_time")
                    return
                waits.append(left)
            for approval in self.db.sessions.pending_approvals(sid):
                approval_left = self._approval_time_left(approval)
                if approval_left is None or approval["id"] in self.approval_events:
                    continue
                if approval_left <= 0:
                    left_over = self._left_over(sid, approval["id"])
                    if left_over:
                        self._close_left_over(sid, approval)
                        continue
                    if left_over is None:
                        waits.append(0.1)
                        continue
                    if await self._decide_expired(approval):
                        self._stop_on_deadline(sid, run, "approval_expired")
                        return
                    continue
                waits.append(approval_left)
            changed = self._deadlines_changed
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(waits))
            except asyncio.TimeoutError:
                pass

    def deadlines_changed(self) -> None:
        """`max_run_seconds` or `approval_timeout_seconds` changed: every run's deadline watch looks again now."""
        changed, self._deadlines_changed = self._deadlines_changed, asyncio.Event()
        changed.set()

    async def _keep_run_seconds(self, sid: str, started_at) -> None:
        """A run left active (the daemon stopping) keeps the time it spent running for when it resumes; not on a new
        run a message queued meanwhile (its own `started_at`), which starts at 0."""
        if sid not in self._clocks:
            return
        seconds = self._run_seconds(sid)

        def keep() -> None:
            current = self.db.sessions.get_session(sid)
            if (current is not None and current["status"] in ACTIVE
                    and current["run"].get("started_at") == started_at):
                self.db.sessions.patch_run(sid, **{RUN_SECONDS: seconds})
        try:
            await self.db.for_session(sid).awrite(keep)
        except Exception:  # noqa: BLE001 - an erased session, a closing store: nothing to keep
            log.debug("could not keep run seconds for %s", sid, exc_info=True)

    async def mark_recovered_place(self, s: dict) -> None:
        """At daemon start, before any run resumes: a run recovered running, or parked on an approval, an App's reply
        or a provider limit, had run before (only a running run parks on those), so it holds its place under its cap;
        one saved before HOLDS_PLACE existed gets it now, before anything changes its status (an offline Mac, the GPU
        queue) and before another run's admission counts the cap."""
        sid = s["id"]
        if s.get("backend", "local") != "local":
            self._note_unanswered(sid)  # before the owner can answer a card the regenerated request should bind to
        ran = ("running", "waiting_approval", "waiting_app", "waiting_limit")
        if s["status"] not in ran or s["run"].get(HOLDS_PLACE):
            return

        def mark() -> None:
            current = self.db.sessions.get_session(sid)
            if current is not None and current["status"] in ran:
                self.db.sessions.patch_run(sid, **{HOLDS_PLACE: True})
        await self.db.for_session(sid).awrite(mark)

    def _stop_on_deadline(self, sid: str, run: asyncio.Task, reason: str) -> None:
        if sid not in self.user_cancelled:
            self._deadline_hit[sid] = reason
            run.cancel()

    async def _end_on_deadline(self, sid: str, reason: str, started_at) -> None:
        """End a run on its time budget (`budget_time`) or an expired approval (`approval_expired`): each tool call
        it leaves gets a result, as on a cancel. Only its own run (`started_at`), not one a message queued next."""
        s = self.db.sessions.get_session(sid)
        if s is not None and s["status"] in ACTIVE and s["run"].get("started_at") == started_at:
            if reason == "budget_time":
                await self._close_unresolved(sid, "Not run: the task reached its time budget.",
                                             "Stopped: the task reached its time budget while this ran.")
            else:
                await self._close_unresolved(sid, "Not run: nobody decided its approval in time.")
            await self.aset_status(sid, "done", stop_reason=reason)  # and cancels its pending approvals
        if sid in self._unended:
            await self._end_run(sid)

    async def _run_local(self, sid: str, s: dict, recovered: bool) -> None:
        if recovered:
            await self.bus.aemit(sid, "resumed", {"status": s["status"]})
            if (s["run"].get("executing") or {}).get("name") in compaction.COMMAND_TOOLS:
                await self.sandbox(s).restart()  # kill the orphaned command
            self._unswept_runs.discard(sid)
        with telemetry.span("run_setup"):
            await self._wait_for_target(sid)
            s = self.db.sessions.get_session(sid)
            await self._prepare_repo(s)
            self._snapshot_git_baseline(sid)
            self._workspace_context_at_start(sid)
            if self.modules is not None:
                await self.modules.prepare_session(s)
        if s["status"] != "waiting_approval":  # _resolve_calls waits without holding the GPU
            await self._acquire(sid)
        await self._loop(sid)

    @staticmethod
    def _cli_failure_code(s: dict, message: str) -> str:
        if s.get("backend", "local") == "local":
            return "model_unavailable"
        if any(marker in message.lower() for marker in ("auth", "login", "api key", "api-key", "credential")):
            return "provider_auth_required"
        return "provider_unavailable"

    async def _fail_run(self, sid: str, code: str, message: str, retryable: bool, stop_reason: str) -> None:
        """End a run that failed, as a cancel ends one (#924): each tool call it leaves gets a result, so the next run's
        context answers every call, and its pending approvals are cancelled (by its final status). One unit, so a
        daemon stop meanwhile can't leave the run active."""
        await finish_then_cancel(self._fail_run_inner(sid, code, message, retryable, stop_reason))

    async def _fail_run_inner(self, sid: str, code: str, message: str, retryable: bool, stop_reason: str) -> None:
        try:
            await self._close_unresolved(sid, "Not run: the run failed.",
                                         "Stopped: the run failed while this ran; its effects are unknown.")
        except Exception:  # noqa: BLE001 - whatever broke the run may break this too: it must still end failed
            log.exception("session %s: could not answer the failed run's open tool calls", sid)
        self._record_failure(sid, code, message, retryable, stop_reason)
        await self._end_run(sid)

    def _record_failure(self, sid: str, code: str, message: str, retryable: bool, stop_reason: str) -> None:
        s = self.db.sessions.get_session(sid)
        failure = {"code": code, "provider": s.get("backend", "local"), "message": message, "retryable": retryable}
        self.db.sessions.patch_run(sid, failure=failure)
        self.bus.emit(sid, "error", failure)
        self.set_status(sid, "failed", stop_reason=stop_reason)

    async def _loop(self, sid: str) -> None:
        # One `turn` span covers compaction, the model call, and the tool calls that reply asked for.
        tracer = telemetry.tracer()
        turn = telemetry.NOOP_SPAN
        try:
            while True:
                s = self.db.sessions.get_session(sid)
                assert s is not None  # a session is erased only after its run has ended
                if s["status"] not in ACTIVE:
                    return
                pending = unresolved_calls(s["context"])
                if pending:
                    if turn is telemetry.NOOP_SPAN:
                        # Calls left pending by an earlier run (daemon restart) resolve under their own turn.
                        turn = tracer.start("turn", {"harness.turn": int(s["run"].get("turns", 0)),
                                                     "harness.resumed": True})
                    with tracer.activate(turn):
                        done = await self._resolve_calls(s, pending)
                    self._emit_turn_metrics(sid)
                    if done:
                        turn = self._close_span(turn)
                        await self._end_run(sid)
                        return
                    continue

                if s["inbox"]:
                    await self.db.for_session(sid).awrite(self._drain_inbox, sid)
                    continue

                reason = self._budget_reason(s["run"], s)
                if reason:
                    turn = self._close_span(turn)
                    await self.aset_status(sid, "done", stop_reason=reason)
                    await self._end_run(sid)
                    return

                self._close_span(turn)
                turn = tracer.start("turn", {"harness.turn": int(s["run"].get("turns", 0)) + 1})
                with tracer.activate(turn):
                    s = await self._maybe_compact(s)
                    ended = await self._generate(s)
                if ended:
                    turn = self._close_span(turn)
                    await self._end_run(sid)
                    return
        except Exception as e:
            turn.fail(e)
            raise
        finally:
            turn.end()

    def _drain_inbox(self, sid: str) -> None:
        """Move session `sid`'s inbox into its context as user messages. Run it in a writer job: the inbox and the
        context are read in the transaction that clears the inbox, so a message `Manager.deliver` appends meanwhile
        lands in the context instead of being cleared unread (#1189)."""
        current = self.db.sessions.get_session(sid)
        if current is None or not current["inbox"]:
            return
        context = current["context"] + [{"role": "user", "content": m} for m in current["inbox"]]
        self.db.sessions.update_session(sid, context=context, inbox=[])

    def _goes_on_for_inbox(self, sid: str) -> bool:
        """Whether a run about to end with an answer goes on instead, for a message sent since its last look at the
        inbox (#1195): then the message is in the context. Call it in the writer job that would end the run, once the
        turn is written: a later message finds the run ended and starts a new one. A run out of budget has no turn to
        answer with, so it ends with its answer, and the message waits for the next run (`Manager.deliver`)."""
        current = self.db.sessions.get_session(sid)
        if current is None or not current["inbox"] or self._budget_reason(current["run"], current):
            return False
        self._drain_inbox(sid)
        return True

    @staticmethod
    def _close_span(span) -> telemetry.NoopSpan:
        span.end()
        return telemetry.NOOP_SPAN

    def _budget_reason(self, run: dict, s: dict | None = None) -> str:
        """Why the run is out of budget ("" while it has some left). A stuck cap (#643) counts as one."""
        reason = stuck.stop_reason(run)
        if reason:
            return reason
        max_turns = int(run.get("max_turns") or self.cfg.max_turns)
        max_tokens = int(run.get("max_completion_tokens") or self.cfg.max_completion_tokens)
        if run["turns"] >= max_turns:
            return "budget_turns"
        if run["completion_tokens"] >= max_tokens:
            return "budget_tokens"
        left = self._time_left(s) if s is not None else None
        if left is not None and left <= 0:
            return "budget_time"
        return ""

    # hosted CLI backends: the hosted half is HostedRuns (harness/hosted_runs.py), which Runner mixes in
    @staticmethod
    async def _model_reachable(model: ModelConfig) -> bool:
        """Whether a local model server answers /health: a kind: cli turn's check without the local-model module."""
        import httpx
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                return (await client.get(f"{model.base_url}/health")).status_code == 200
        except httpx.HTTPError:
            return False

    # model turn
    async def _generate(self, s: dict) -> bool:
        """One model call. Returns True when the run ended with a final answer."""
        sid = s["id"]
        model = self.cfg.models[s["model"]]
        ws = self.workspace(s)
        stream = _DeltaStream(self.bus, sid, model.name)
        # A sleeping model takes about a minute to reload; tell the user instead of looking stuck.
        if await self.warmer.state(model) in (SLEEPING, WAKING, UNLOADED):
            stream.waking_since = time.monotonic()
            await self.bus.aemit(sid, "model_waking", {"model": model.name, "expected_seconds": EXPECTED_WAKE_SECONDS})

        reading = self._progress_reporter(sid, "prompt_progress", {})
        cache_box = {"seen": False, "tokens": None}

        async def reading_with_cache(processed: int, total: int, cache: int = -1) -> None:
            if not cache_box["seen"]:
                cache_box["seen"] = True
                cache_box["tokens"] = None if cache < 0 else cache
            await reading(processed, total, cache)

        await self.refresh_artifact_availability(s)  # the turn's schemas and result formatting read its answer
        known, tried = None, set()
        while True:
            run = s["run"]
            before = copy.deepcopy(run)  # what the row held: the turn writes back only what it changed (#1189)
            tools = self.tool_schemas(s, ws)
            try:
                sent = self._outgoing(s)
                completion = await self._call_with_retries(sid, model, sent, tools, stream, reading_with_cache, run)
                break
            except llm.LLMError as e:
                if not llm.is_context_overflow(e):
                    raise
                known = self.log_senders(s) if known is None else known  # it reads the whole event log: once a turn
                shorter = await self._compact_on_overflow(s, llm.refused_tokens(e), known, tried)
                if shorter is None:
                    raise llm.LLMError(f"{e}. {WINDOW_FULL}", e.retryable) from e
                s = shorter
        with telemetry.span("completion_commit"):
            stream.flush()
            if completion.cache_tokens is None and cache_box["seen"]:
                completion.cache_tokens = cache_box["tokens"]

            run["turns"] += 1
            run["prompt_tokens"] += completion.prompt_tokens
            run["completion_tokens"] += completion.completion_tokens
            if completion.prompt_tokens > 2000:
                # prompt_tokens covers the whole prompt (cached or not), including the tool schemas.
                chars = sum(compaction.message_chars(m) for m in sent) + len(json.dumps(tools))
                run["chars_per_token"] = min(6.0, max(1.5, chars / completion.prompt_tokens))
                run["context_tokens"] = completion.prompt_tokens + completion.completion_tokens
            ended = await self._commit_completion(s, run, completion, model, tools, before=before)
            if ended or not completion.tool_calls:
                self._emit_turn_metrics(sid)
            return ended

    def _outgoing(self, s: dict) -> list[dict]:
        """The messages for the model: the stored context itself, or with `planning.reinject` on (#641) a copy whose
        last message ends with the saved plan. Only native agent sessions reach here with a saved state."""
        if not self.cfg.planning.reinject or s.get("kind", "agent") != "agent":
            return s["context"]
        return planning.with_plan(s["context"], (s.get("run") or {}).get("state"))

    async def _call_with_retries(self, sid: str, model, context: list, tools: list, stream: "_DeltaStream",
                                 reading, run: dict):
        for attempt in range(MODEL_CALL_ATTEMPTS):
            try:
                return await self._model_call(sid, model, context, tools, stream.on_delta, on_progress=reading,
                                              discard=stream.discard)
            except llm.LLMError as e:
                if not e.retryable or attempt == MODEL_CALL_ATTEMPTS - 1:
                    stream.flush()  # the run ends on this error: what the model said before it stays shown
                    raise
                if "HTTP 500" in str(e):
                    run["invalid_tool_calls"] += 1
                # The retry streams its answer from the start: the failed attempt's text is void (#1108).
                await self.bus.aemit(sid, "llm_retry", {"attempt": attempt + 1, "error": str(e)[:500],
                                                        "discard_partial": stream.discard()})
                await asyncio.sleep(2 * attempt)

    def _turn_metrics_payload(self, s: dict, run: dict, completion, tools: list) -> dict:
        composed = efficiency.compose(s["context"], len(json.dumps(tools)),
                                      run.get("chars_per_token", 3.0), completion.prompt_tokens)
        cache = completion.cache_tokens
        return {
            "turn": run["turns"],
            "prompt_tokens": completion.prompt_tokens,
            "completion_tokens": completion.completion_tokens,
            "composition": composed["buckets"],
            "estimated": composed["estimated"],
            "cache_tokens": cache,
            "recomputed_tokens": efficiency.recomputed_tokens(completion.prompt_tokens, cache),
            **efficiency.schema_overhead(tools, run.get("chars_per_token", 3.0)),
        }

    def _emit_turn_metrics(self, sid: str, final: bool = False) -> None:
        s = self.db.sessions.get_session(sid)
        pending = (s.get("run") or {}).get("pending_turn_metrics")
        if not pending and (not final or s.get("backend", "local") != "local"):
            return  # hosted runs have no native turns: their retry aggregate stays null
        counts = efficiency.turn_counts(self.db.sessions.events(sid))
        if not pending:
            # The run ended after a compaction or a tool result that no model turn committed (the next call failed or
            # was cancelled). Keep those counts in a row with no turn data, so totals and the metrics still hold them.
            if not efficiency.has_increments(counts):
                return
            pending = {"turn": (s.get("run") or {}).get("turns", 0)}
        payload = {**pending, **counts}

        def emit_turn_metrics() -> None:
            totals = efficiency.add_activity(self.db.sessions.get_session(sid)["totals"], counts)
            self.db.sessions.unset_run(sid, "pending_turn_metrics")
            self.db.sessions.update_session(sid, totals=totals)
            self.bus.emit(sid, "turn_metrics", payload)
        self.db.for_session(sid).write(emit_turn_metrics)

    async def _commit_completion(self, s: dict, run: dict, completion, model, tools: list, *,
                                 before: dict) -> bool:
        """Record one model reply: the context, totals and events, and whether the run is over. `run` is this turn's
        copy of the session's `run`, and `before` the copy it started from: what the turn changed in it is merged into
        the row as it stands when the reply is committed, so a field another write set during the model call stays
        (#1189)."""
        sid = s["id"]
        run["pending_turn_metrics"] = self._turn_metrics_payload(s, run, completion, tools)
        msg: dict = {"role": "assistant", "content": completion.content}
        if completion.reasoning:
            msg["reasoning_content"] = completion.reasoning
        if completion.tool_calls:
            msg["tool_calls"] = completion.tool_calls
        event = {"content": completion.content, "reasoning": completion.reasoning,
                 "tool_calls": completion.tool_calls, "finish_reason": completion.finish_reason,
                 "prompt_tokens": completion.prompt_tokens, "completion_tokens": completion.completion_tokens,
                 "prompt_tps": round(completion.prompt_tps, 1), "gen_tps": round(completion.gen_tps, 1)}
        context = s["context"] + [msg]
        totals = self._add_totals(s["totals"], completion)
        totals["schema_tokens"] = totals.get("schema_tokens", 0) + run["pending_turn_metrics"]["schema_tokens"]
        event["totals"] = totals
        self.last_completion = {"model": model.name, "prompt_tps": completion.prompt_tps, "gen_tps": completion.gen_tps,
                                "at": time.time()}

        final = not completion.tool_calls and completion.content.strip() and completion.finish_reason != "length"
        quotes = self._quote_check(s, run, completion.content) if final else []
        if quotes:
            final = False

        def commit_completion() -> bool:
            if final:
                run["idle"] = 0
                self._write_run_changes(sid, before, run)
                self.db.sessions.update_session(sid, context=context, totals=totals)
                self.bus.emit(sid, "assistant", event)
                if self._goes_on_for_inbox(sid):
                    return False
                self.db.sessions.update_session(sid, status="done", stop_reason="final_message",
                                                answer=completion.content)
                self._flag_end_pending(sid, "done")
                self.bus.emit(sid, "status", {"status": "done", "stop_reason": "final_message",
                                              "answer": completion.content})
                return True
            self._nudge(sid, context, run, completion, quotes, model)
            self._write_run_changes(sid, before, run)
            self.db.sessions.update_session(sid, context=context, totals=totals)
            self.bus.emit(sid, "assistant", event)
            return False
        if await self.db.for_session(s["id"]).awrite(commit_completion):
            return True
        if run["idle"] >= 3:
            await self.aset_status(sid, "done", stop_reason="empty_replies")
            return True
        return False

    def _write_run_changes(self, sid: str, before: dict, run: dict) -> None:
        """Write what a turn changed in its copy `run` of the session's `run`, which started as `before`, onto the
        row as it stands now: a counter in `RUN_COUNTERS` as what the turn added to it, any other key it set as its
        value. Keys the turn left alone keep what other writes put there meanwhile (#1189). Call it inside a writer
        job, so the merge and the write are one transaction."""
        added = {k: v - (before.get(k) or 0) for k, v in run.items()
                 if k in RUN_COUNTERS and isinstance(v, (int, float)) and v != before.get(k)}
        changed = {k: v for k, v in run.items() if k not in added and (k not in before or before[k] != v)}
        if added:
            self.db.sessions.bump_run(sid, **added)
        if changed:
            self.db.sessions.patch_run(sid, **changed)

    def _nudge(self, sid: str, context: list, run: dict, completion, quotes: list[str], model: ModelConfig) -> None:
        """Steer a reply that isn't a final answer: fix ungrounded quotes, or keep going with the tools."""
        if quotes:
            context.append(authorship.harness_message(grounding.nudge(quotes)))
            self.bus.emit(sid, "quote_check", {"quotes": quotes})
        elif not completion.tool_calls:
            run["idle"] += 1
            nudge = CUT_OFF_NUDGE if completion.finish_reason == "length" else CONTINUE_NUDGE
            if completion.finish_reason == "length" and completion.completion_tokens < model.max_tokens \
                    and completion.prompt_tokens + model.max_tokens > model.context_tokens:
                # The window ended the reply, not the output limit: `_maybe_compact` makes room, by this count.
                run["no_room"] = completion.prompt_tokens + completion.completion_tokens
            context.append(authorship.harness_message(nudge))
        else:
            run["idle"] = 0

    @staticmethod
    def _add_totals(totals: dict, c: llm.Completion, turn: bool = True) -> dict:
        """Cumulative tokens for the session, compaction summaries included (they aren't turns)."""
        totals = dict(totals)
        totals["turns"] = totals.get("turns", 0) + (1 if turn else 0)
        totals["prompt_tokens"] = totals.get("prompt_tokens", 0) + c.prompt_tokens
        totals["completion_tokens"] = totals.get("completion_tokens", 0) + c.completion_tokens
        return totals

    # tool calls
    async def _resolve_calls(self, s: dict, pending: list[dict]) -> bool:
        """Run the unresolved tool calls of the last assistant message. Returns True if `finish` was called."""
        sid = s["id"]
        await self.refresh_artifact_availability(s)  # the calls' schemas and result formatting read its answer
        executing = dict(s["run"].get("executing") or {})
        budget = self._turn_budget(s)
        mutated: list[str] = []     # mutating tools that ran this turn (or started to), whatever their outcome
        try:
            for i, call in enumerate(pending):
                # Checked before each call, so a stop saved before a daemon restart runs nothing more either.
                if stuck.stop_reason(self.db.sessions.get_session(sid)["run"]):   # `_budget_reason` ends the run next
                    await self._skip_rest(sid, pending[i:], "Not run: the run stopped because it was stuck.")
                    return False
                done, used = await self._resolve_call(s, call, pending[i + 1:], executing, budget, mutated)
                if done is not None:
                    return done
                if used is not None:
                    budget -= used
                    s = self.db.sessions.get_session(sid)
            return False
        finally:
            if mutated:     # in the background: the next model call does not need it (see `_join_checkpoint`)
                await asyncio.shield(self._checkpoint(sid, defer=True))

    def _turn_budget(self, s: dict) -> int:
        """How many characters the results of the last reply's tool calls may still take. Parallel reads can overflow the
        window in one turn, so all results of a turn share one budget, with those from before a restart."""
        taken = 0
        for message in reversed(s["context"]):
            if message["role"] != "tool":
                break
            taken += len(message.get("content") or "")
        window = self.cfg.models[s["model"]].context_tokens
        return int(0.35 * window * s["run"].get("chars_per_token", 3.0)) - taken

    async def _checkpoint(self, sid: str, only_if_changed: bool = False, defer: bool = False) -> None:
        """Snapshot the workspace off the loop (git can take seconds), then report it on the loop. With `defer`
        the snapshot runs in the background and this returns once it is started: the model context and log
        position are taken now, so the checkpoint is of this turn whatever runs meanwhile, and the files are
        safe to read because only a mutating tool changes them. `_join_checkpoint` waits for it."""
        await self._join_checkpoint(sid)        # one at a time: the turn numbers and the store's index are shared
        at = (self.db.sessions.get_session(sid), self.db.sessions.last_event_seq(sid))
        stats: dict = {}
        if defer:
            # No trace span of its own: it would outlive the turn that owns it. `_join_checkpoint` records the wait.
            self._checkpoints[sid] = (asyncio.create_task(self._take_checkpoint(sid, only_if_changed, at, stats)), stats)
        else:
            with telemetry.span("checkpoint") as span:
                try:
                    await self._take_checkpoint(sid, only_if_changed, at, stats)
                finally:
                    self._span_checkpoint(span, stats)

    async def _join_checkpoint(self, sid: str) -> None:
        """Wait for the session's background checkpoint, if any. Called before anything that changes the files or
        needs the checkpoint recorded: a mutating tool, a final status, the end of the run (and so a rewind or fork,
        which wait for the run's task). Shielded: a cancel must not abandon a snapshot half way."""
        entry = self._checkpoints.pop(sid, None)
        if entry is None:
            return
        task, stats = entry
        with telemetry.span("checkpoint") as span:     # only the time spent waiting is on the critical path
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.done():
                    self._checkpoints.setdefault(sid, entry)
                raise
            finally:
                self._span_checkpoint(span, stats)

    @staticmethod
    def _span_checkpoint(span, stats: dict) -> None:
        span.set({"harness.turn": stats.get("turn"), "harness.files": stats.get("files"),
                  "harness.bytes": stats.get("bytes"), "harness.skipped_reason": stats.get("skipped")})

    async def _take_checkpoint(self, sid: str, only_if_changed: bool, at: tuple[dict, int], stats: dict) -> None:
        event = await asyncio.to_thread(self.checkpointer.take, sid, only_if_changed, stats, at)
        if event:
            await self.bus.aemit(sid, "checkpoint", event)

    async def _resolve_call(self, s: dict, call: dict, rest: list[dict], executing: dict,
                            budget: int, mutated: list[str]) -> tuple[bool | None, int | None]:
        """Run one tool call. Returns (done, used): done is True/False when the turn ends there (None to go on),
        used is the output length that counts against the turn's budget (None when nothing ran). A mutating tool
        is added to `mutated` as it starts, so a quota stop, an error or a cancel after it still checkpoints."""
        sid = s["id"]
        fn = call.get("function") or {}
        name = fn.get("name", "")
        mutating = name in MUTATING_TOOLS or name in self._module_mutating(s)
        if mutating:
            await self._join_checkpoint(sid)    # the last turn's snapshot must read the files before this changes them
        if executing.get("id") == call["id"]:
            executing.clear()                                     # a later call with this id did not start
            if mutating:                                          # it may have changed files before it was cut off
                mutated.append(name)

            def interrupted() -> int | None:  # an App's call closes with that, if the start of the Server didn't close it
                used = self._put_app_answer(sid, call, name)
                if used is None:
                    self._put_result(sid, call, name, INTERRUPTED, ok=False)
                return used
            return None, await self.db.for_session(sid).awrite(interrupted)
        try:
            args = json.loads(fn.get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as e:
            self._bump(sid, "invalid_tool_calls")
            await self._record_result(sid, call, name, f"{efficiency.INVALID_ARGUMENTS} ({e}).",
                                ok=False, invalid=True)
            return None, None

        tools_only = s.get("kind") == TOOLS_ONLY  # not even the loop's own tools: only the App's (#329)
        if name == "finish" and not tools_only:
            return await self._finish_call(s, call, args, rest), None
        if name == "update_notes" and isinstance(args.get("notes"), str) and not tools_only:
            return await self._update_notes_call(sid, call, args), None
        if name == "update_state" and not tools_only:
            return await self._update_state_call(sid, call, args), None
        if name == "reset_round" and not tools_only:
            return await self._reset_round_call(sid, call, args), None

        ws = self.workspace(s)
        schemas = {t["function"]["name"]: t for t in self.tool_schemas(s, ws)}
        if name not in schemas and tools_only:  # recorded as a policy denial; never run
            self._bump(sid, "invalid_tool_calls")
            if await self._authorize(s, call, name, args, ws) is None:
                # The policy allows the hosted alias (mcp__harness__<tool>), but it is no local tool name: answer it
                # so the call is resolved instead of left pending.
                await self._record_result(sid, call, name, f"{efficiency.UNKNOWN_TOOL}'{name}'. Available: "
                                                     f"{', '.join(schemas)}.", ok=False, invalid=True)
            return None, None
        if name not in schemas:
            self._bump(sid, "invalid_tool_calls")
            await self._record_result(sid, call, name, f"{efficiency.UNKNOWN_TOOL}'{name}'. Available: "
                                                 f"{', '.join(schemas)}.", ok=False, invalid=True)
            return None, None
        try:
            kit = next((k for k in self.daemon_toolkits(s) if name in k.tool_names), None)
            validator = getattr(kit, "validate_args", None)
            args = validator(name, args) if validator is not None else validate_args(schemas[name], args)
        except ToolError as e:
            self._bump(sid, "invalid_tool_calls")
            await self._record_result(sid, call, name, f"{efficiency.BAD_ARGUMENTS}{name}: {e}", ok=False,
                                      invalid=True)
            return None, None

        call = dict(call)  # `_authorize` adds to it; the original is part of the saved context
        with telemetry.tool_span(name, call["id"]) as span:
            output = await self._authorize(s, call, name, args, ws)
            executed = output is None
            if executed:
                if mutating:
                    mutated.append(name)
                output = await self._execute(sid, call, name, args, ws, max_chars=max(2000, budget))
            span.set({"harness.ok": executed, "harness.output_chars": len(output)})
        if executed and (name in ("run_shell", "git_clone", "write_file") or name in self._module_mutating(s)) \
                and await self._over_quota(sid):
            await self._skip_rest(sid, rest, "Not run: the workspace is over its disk quota.")
            return True, None
        return None, len(output)

    async def _skip_rest(self, sid: str, rest: list[dict], reason: str) -> None:
        for call in rest:
            await self._record_result(sid, call, call["function"].get("name", ""), reason, ok=False)

    async def _finish_call(self, s: dict, call: dict, args: dict, rest: list[dict]) -> bool:
        """The agent called `finish`: True when the task is done, False when its quotes need fixing first or a message
        came meanwhile."""
        sid = s["id"]
        answer = str(args.get("answer", ""))
        run = self.db.sessions.get_session(sid)["run"]
        quotes = self._quote_check(s, run, answer)
        if quotes:
            def quote_check() -> None:
                self.db.sessions.patch_run(sid, quote_check=run["quote_check"])
                self.bus.emit(sid, "quote_check", {"quotes": quotes})
            await self.db.for_session(s["id"]).awrite(quote_check)
            await self._record_result(sid, call, "finish", "Not finished yet. " + grounding.nudge(quotes), ok=False)
            await self._skip_rest(sid, rest, "Not run: fix the quotes first.")
            return False
        await self._record_bounded(sid, call, "finish", "Task finished.",
                                   change=lambda: self.db.sessions.patch_run(sid, **{FINISH_ANSWER: answer}))
        return await self._finish(sid, answer, rest)

    async def _finish_kept(self, sid: str, s: dict) -> bool:
        """After a stop of the server between the result of `finish` and the end: end the run with the kept answer, before
        anything that could fail a run or end it early. False when a message waits: then the run goes on."""
        if not await self._finish(sid, s["run"][FINISH_ANSWER], unresolved_calls(s["context"])):
            return False
        await self._end_run(sid)
        return True

    async def _finish(self, sid: str, answer: str, rest: list[dict]) -> bool:
        """End the run with the answer of its `finish` call, whose result is recorded; `rest` are the calls after it that
        have none yet. False when a message came meanwhile."""
        await self._skip_rest(sid, rest, "Not run: the task was already finished.")
        await self._join_checkpoint(sid)  # as `aset_status` does: a message can come during the wait
        set_done = self._status_writer(sid, "done", {"stop_reason": "finished", "answer": answer})

        def finished() -> bool:
            current = self.db.sessions.get_session(sid)
            assert current is not None  # a session is erased only after its run has ended
            self.db.sessions.update_session(sid, run={k: v for k, v in current["run"].items() if k != FINISH_ANSWER})
            if self._goes_on_for_inbox(sid):
                return False
            set_done()
            return True
        return await self.db.for_session(sid).awrite(finished)

    async def _over_quota(self, sid: str) -> bool:
        """Stop the run when the workspace outgrows its quota. Shrinking is always allowed, so a follow-up run
        can clean up."""
        s = self.db.sessions.get_session(sid)
        quota = self.quota_mb(s)
        run = s["run"]
        last = run.get("workspace_mb", 0)
        now = time.monotonic()
        if last < 0.8 * quota and now - self._quota_checked.get(sid, 0) < QUOTA_CHECK_SECONDS:
            return False
        self._quota_checked[sid] = now
        for again in (True, False):
            try:
                ws = self.workspace(s)
                mb = round(await (self._remote_await(sid, ws, "", ws.size_bytes()) if isinstance(ws, RemoteWorkspace)
                                  else ws.size_bytes()) / 2**20)
                break
            except (ToolError, RunnerError) as e:
                if not isinstance(e, SizeUnknown) and getattr(e, "kind", "") != "size_unknown":
                    return False
                said = str(e)
            if again:   # what passes on its own ends no run
                await asyncio.sleep(SIZE_RETRY_SECONDS)
        else:
            log.warning("session %s stopped: %s", sid, said)    # it could be over: no quota would stop it
            await self.bus.aemit(sid, "error", {"message": f"The run was stopped: {said}."})
            await self.aset_status(sid, "failed", stop_reason="workspace_size_unknown")
            return True
        self.db.sessions.patch_run(sid, workspace_mb=mb)  # the row as it is after the await, not the copy read before it
        user_id = session_user_id(s)
        if user_id != OWNER_USER_ID:
            from .storage import AccountUsageError, quota_message, settled_usage_bytes
            account = self.db.accounts.account_by_id(user_id)
            if account is not None:
                try:
                    used = await asyncio.to_thread(settled_usage_bytes, self.cfg, user_id)
                except AccountUsageError as e:  # it could be over: no quota would stop it
                    log.warning("session %s stopped: %s (%s)", sid, e, e.__cause__)
                    await self.bus.aemit(sid, "error", {"message": f"The run was stopped: {e}."})
                    await self.aset_status(sid, "failed", stop_reason="account_usage_unknown")
                    return True
                limit = int(account["disk_quota_bytes"])
                if used >= limit:
                    message = (f"{quota_message(used, limit)}, so the run was stopped. Delete unused files "
                               "or ask the owner to raise the account quota.")
                    await self.bus.aemit(sid, "error", {"message": message})
                    await self.aset_status(sid, "failed", stop_reason=f"account_quota_exceeded: {used} > {limit}")
                    return True
        if mb <= quota or mb <= last:
            return False
        message = (f"The workspace is {mb} MB, over its {quota} MB quota, so the run was stopped. Send a message "
                   "asking the agent to delete build artifacts or other large files, or raise quota_mb for the project.")
        await self.bus.aemit(sid, "error", {"message": message})
        await self.aset_status(sid, "failed", stop_reason=f"quota_exceeded: {mb} MB > {quota} MB")
        return True

    async def _prepare_repo(self, s: dict) -> None:
        """Clone the project repo on the session's first run; refresh origin on later runs. A cancel that lands
        mid-clone waits for the clone and its record: the git work runs in a thread (or on a runner) the cancel
        can't stop, so returning early would leave a workspace and branch nobody records or removes (#203). Only a Mac
        that is offline is not waited for after a cancel: the clone is recorded when it is back (`settle`)."""
        sid, target = s["id"], s["target"]
        while target != "tower" and not await self.settle_save(sid):
            await self._wait_for_target(sid)
        setup = asyncio.ensure_future(self._setup_repo(s))
        if target == "tower":
            await ride_out(setup)
        else:
            await self._ride_out_on_target(sid, target, setup)
        setup.result()
        # What is still kept now is of a run before this one, and the setup had no use for it. It must not pass for this
        # run's (`save_branch`). Without a clone it stays: that may still come.
        if ((self.db.sessions.get_session(sid) or s)["run"].get(TARGET_REQUEST) or {"op": "prepare"})["op"] != "prepare":
            self.db.sessions.unset_run(sid, TARGET_REQUEST)

    async def _ride_out_on_target(self, sid: str, target: str, setup: asyncio.Future) -> None:
        """`ride_out` for a setup on a Mac, as long as the Mac is online. Offline, the session shows as waiting for it,
        and a cancel gives the setup up."""
        try:
            while not setup.done():
                await self._wait_for_target(sid)    # not at all while it is online
                await asyncio.wait({setup}, timeout=TARGET_CHECK_SECONDS)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):    # the cancel wins over how the setup ended
                await finish_then_cancel(self._while_online(target, setup))
            raise

    async def _setup_repo(self, s: dict, anew: bool = True) -> None:
        project = self.project_for(s)
        if s["workspace_removed"]:
            return
        ws = Path(s["workspace"])
        if not project or not project.repo:
            if s["base_commit"] and s["target"] == "tower":  # the project is gone; its clone and `origin` are not
                await self._with_own_git_dir(s, projects.drop_login, ws)
            return
        remote = s["target"] != "tower"
        member = session_user_id(s) != OWNER_USER_ID
        if member and remote:
            return
        if not s["base_commit"]:
            info = await (self._asked_once(s, "prepare", lambda now: self._first_prepare(now, project, ws, remote, member),
                                           anew) if remote else self._first_prepare(s, project, ws, remote, member))

            def workspace_ready() -> None:  # the context as it is now: a Mac's late answer can come beside a new message
                now = self.db.sessions.get_session(s["id"])
                if now is None:     # erased: nothing of it may be written again
                    return
                context = now["context"]
                context[0] = {**context[0], "content": context[0]["content"].replace("{base_branch}", info["base_branch"])}
                self.db.sessions.update_session(s["id"], context=context, **info)
                if remote:
                    self.db.sessions.unset_run(s["id"], TARGET_REQUEST)
                if s.get("app_id"):
                    self.db.sessions.patch_run(s["id"], **{BASE_IS_THE_PROJECTS: True})
                self.bus.emit(s["id"], "workspace_ready",
                              {"repo": projects.without_login(project.repo, project.repo), **info})
            await self.db.for_session(s["id"]).awrite(workspace_ready)
        elif not s["run"].get("origin_refreshed"):
            error = await self._refresh_origin(s, project, ws, remote, member)
            if error:
                await self.bus.aemit(s["id"], "error", {"message": f"could not refresh origin: {error}"})
            self.db.sessions.patch_run(s["id"], origin_refreshed=True)

    async def _first_prepare(self, s: dict, project, ws: Path, remote: bool, member: bool) -> dict:
        github_branch = pull_request_branch(s)
        if github_branch:
            from dataclasses import replace
            project = replace(project, base_branch=github_branch)
        base_only = _app_base_only(s, project)
        if remote:
            return await self.hub.call(s["target"], "prepare", {"session": s["id"], "repo": project.repo,
                                                                "base_branch": project.base_branch,
                                                                "base_only": base_only}, timeout=900,
                                       **_request_id(s))
        await self._no_container_running(s)
        if member:
            from . import clone, storage
            uid = session_user_id(s)
            root = storage.workspaces_dir(self.cfg, uid)
            await self._github_refresh(s, project)
            # What a stopped Server left of this clone would count against the member's room.
            await asyncio.to_thread(projects.drop_unfinished_clones, ws, s["id"])
            budget = await asyncio.to_thread(self._member_clone_budget, uid, settled=True)
            try:
                return await asyncio.to_thread(clone.isolated_prepare, ws, project.repo, s["id"], root, budget)
            except clone.QuotaExceeded as e:
                raise projects.Refusal(str(e)) from e
        if base_only:
            return await asyncio.to_thread(projects.prepare, project, ws, s["id"], base_only=True)
        return await asyncio.to_thread(projects.prepare, project, ws, s["id"])

    async def _no_container_running(self, s: dict) -> None:
        """Refuse the host's clone into the workspace while a container of the session runs, which could write to the
        clone. A new session has none. One that ran before can: its project got a repository since, and its container
        outlived the Server or a failed stop. The next run removes that container, as after a refused Merge."""
        sid = s["id"]
        if self.cfg.fake_model is not None or not (
                sid in self._recovered_runs or self.db.sessions.has_tool_result(sid)):
            return
        try:
            found = await sandbox_mod.running_session_containers(sid, install_identity(self.cfg.data_dir))
        except (SandboxUnavailable, OSError):
            raise projects.Refusal("could not ask Docker whether a container of this session is still running, so its "
                                   "repository was not cloned; retry when Docker answers", 503) from None
        if found:
            self.sandbox(s).mark_left_running()
            # With files there, sending the message again would only lead to this other refusal.
            with contextlib.suppress(OSError):  # it can't be listed: the clone says so, once the container is gone
                await asyncio.to_thread(projects.refuse_a_full_workspace, Path(s["workspace"]))
            raise projects.Refusal("a container of this session is still running, so its repository was not cloned; "
                                   "it is removed as this run ends, so send the message again", 409)

    async def _refresh_origin(self, s: dict, project, ws: Path, remote: bool, member: bool):
        base = (s.get("base_branch") or "") if _app_base_only(s, project) else ""
        if base_unconfirmed(s, project):
            if projects.is_url(project.repo):   # its own branch alone, for what clean-up reads from its record
                await self._fetch_origin(s, project, ws, remote, member, s["branch"])
            return "this session keeps the copy it started with; start a new session for a newer one"
        return await self._fetch_origin(s, project, ws, remote, member, base)

    async def _fetch_origin(self, s: dict, project, ws: Path, remote: bool, member: bool, base: str):
        if remote:
            params = {"session": s["id"], **remote_source(self.db, s, project), "base_branch": base}
            answer = await self._asked_once(s, "refresh_origin", lambda now: self.hub.call(
                s["target"], "refresh_origin", {**params, "shown": True}, timeout=400, **_request_id(now)))
            self.db.sessions.unset_run(s["id"], TARGET_REQUEST)
            if not answer:
                return ""
            said = answer.get("shown") if isinstance(answer, dict) else None    # an older runner sends git's text alone
            if isinstance(said, str):
                said = projects.without_login(said, project.repo)
            failed = RunnerError(str(answer), "git", shown=said)
            return projects.tell(f"origin of {s['id']} on {s['target']}", failed, project.repo)
        if member:
            from . import clone, storage
            uid = session_user_id(s)
            await self._github_refresh(s, project)
            remaining = await asyncio.to_thread(self._member_clone_budget, uid, settled=True)
            try:
                cap = None if remaining is None else remaining + dir_size(ws)
            except SizeUnknown as e:
                return str(e)
            return await asyncio.to_thread(
                clone.isolated_refresh_origin, ws, project.repo, storage.user_root(self.cfg, uid), cap)
        return await self._with_own_git_dir(s, projects.refresh_origin, project, ws, base, s["branch"])

    async def _with_own_git_dir(self, s: dict, work, *args):
        """`work(*args)` in a thread. The sandbox runs as root, so a submodule that the agent added belongs to root, and
        the host can't take a login out of its config: then hand `.git` back to the daemon user and try once more."""
        try:
            return await asyncio.to_thread(work, *args)
        except projects.LoginStays as e:
            from . import storage
            root = storage.session_dirs(self.cfg, s)["workspaces"]
            if not e.denied or self.hand_back is None or not storage.is_own_workspace(Path(s["workspace"]), root, s["id"]):
                raise
            try:
                if not await asyncio.to_thread(self.hand_back, Path(s["workspace"]), root, ".git"):
                    raise
            except OSError as failed:
                raise projects.LoginStays(failed, advice="send a message to try again") from None
        return await asyncio.to_thread(work, *args)

    async def _github_refresh(self, s: dict, project) -> None:
        """Issue #63: update a member's managed copy from their private GitHub origin, host-side and credentialed.

        Failure is not fatal: the session works from the last fetched copy and the member sees a generic,
        actionable message (for example, reconnect GitHub). The credential never reaches the sandbox.
        """
        gh = self.github_auth
        if gh is None:
            return
        uid = session_user_id(s)
        row = self.db.accounts.get_member_project(uid, project.name)
        if not row or row.get("source_auth") != "github":
            return
        from . import storage
        from .github_auth import GitHubAuthError
        try:
            await asyncio.to_thread(gh.fetch, uid, row["source_url"], Path(row["repo"]),
                                    storage.repos_dir(self.cfg, uid), forward=False)
            state = await when_repository_is_free(gh.fast_forward, uid, Path(row["repo"]), wait=None)
        except GitHubAuthError as e:
            await self.bus.aemit(s["id"], "error", {"message": f"could not refresh from GitHub: {e} "
                                                        "This session uses the last fetched copy."})
            return
        if state == "diverged":
            await self.bus.aemit(s["id"], "error", {"message": "fetched from GitHub, but the project's branch has "
                                                         "local merges, so it was not fast-forwarded."})

    async def _authorize(self, s: dict, call: dict, name: str, args: dict, ws: Workspace) -> str | None:
        """Apply the policy. Returns None to proceed, or the tool result to record instead of running it. To proceed,
        it names in `call["approval_id"]` the approval the call runs on, "" when the policy allowed it without one."""
        sid = s["id"]
        existing = self.db.sessions.approval_for_exact_call(sid, call["id"], name, args)
        if existing is not None and existing["used_at"] is not None:
            existing = None  # it let one call run, whatever came of that: this is another call
        if existing is None:
            decision = await self._decide_off_loop(s, name, args)
            telemetry.annotate({"harness.policy_decision": decision.action})
            await self.bus.aemit(sid, "tool_call", {"id": call["id"], "name": name, "args": args,
                                             "decision": decision.action, "reason": decision.reason})
            if decision.action == ALLOW:
                call["approval_id"] = ""
                return None
            if decision.action != ASK:
                output = f"Error: blocked by policy ({decision.reason or 'not allowed'}). Don't retry this."
                await self._record_result(sid, call, name, output, ok=False)
                return output
            detail, reason, error, binding = await self._ask_card(s, name, args, ws, decision.reason)
            if error is not None:
                await self._record_result(sid, call, name, error, ok=False)
                return error
            existing = {"id": "a-" + uuid.uuid4().hex[:8], "session_id": sid, "tool_call_id": call["id"],
                        "tool": name, "args": args, "reason": reason, "detail": detail, "binding": binding}
            extra = await self._review_ask(s, name, args, decision)
            existing = self._persist_ask(sid, existing, extra)

        if existing["status"] == "pending":
            self.scheduler.release(sid)
            await self._await_approval_status(sid)
            await self._park_sandbox(sid)
            with telemetry.span("approval_wait") as span:
                existing = await self._wait_approval(existing["id"])
                span.set({"harness.approval_status": existing["status"]})
            await self._acquire(sid)
        if existing["status"] == "approved":
            call["approval_id"] = existing["id"]  # `_execute` marks it used as the call starts
            return await self._member_tool_block(s, call, name, ws)
        note = f" Their note: {existing['note']}" if existing.get("note") else ""
        output = f"Error: the user denied this {name} call.{note} Don't retry it; choose another approach or explain."
        await self._record_result(sid, call, name, output, ok=False)
        return output

    def _decide(self, s: dict, name: str, args: dict):
        """The policy decision for a call. Applying a delegated proposal is decided as an edit_file of each of its
        edits, with the same args a direct edit_file would carry, taking the strictest, so project rules about edits
        (including content-based ones) cover it too. SearchTimeLimit when a rule's pattern runs past its time."""
        return self._taint_layer(s, name, args, self._decide_rules(s, name, args))

    async def _decide_off_loop(self, s: dict, name: str, args: dict):
        """`_decide`, with the rule matching (model-chosen text against rule patterns) on the policy pool
        (harness/policy_checks.py) so the event loop keeps running. A rule that runs past the decision's deadline, or
        whose pattern the matcher refuses, or a full pool, denies the call: it was not decided."""
        policy = self.policy(s)
        rules = await self.policy_checks.decide(
            s["id"], lambda budget: self._decide_rules(s, name, args, policy, budget), policy)
        return rules if rules.undecided else self._taint_layer(s, name, args, rules)

    def _taint_layer(self, s: dict, name: str, args: dict, decision):
        sources = self._taint_of(s)
        if not sources or s.get("kind") == TOOLS_ONLY:  # AppToolsPolicy is final: no owner is there to approve
            return decision
        app_names = self.app_tools.names(s) if self.app_tools is not None else set()
        return taint.escalate(decision, name, args, sources, app_names)

    def _taint_of(self, s: dict) -> list:
        """The session's current taint (read fresh: an earlier call in the same batch may have just set it)."""
        if s.get("kind") == "chat":
            return []
        fresh = self.db.sessions.get_session(s["id"])
        return list((fresh or s).get("taint") or [])

    def _add_taint(self, sid: str, kind: str, origin: str) -> None:
        s = self.db.sessions.get_session(sid)
        if s is None or s.get("kind") == "chat":
            return
        updated = taint.add(s.get("taint") or [], kind, origin)
        if updated is None:
            return

        def add_taint() -> None:
            self.db.sessions.update_session(sid, taint=updated)
            self.bus.emit(sid, "taint_added", {"kind": kind, "origin": origin, "sources": len(updated)})
        self.db.for_session(sid).write(add_taint)

    def _decide_rules(self, s: dict, name: str, args: dict, policy=None, budget: Budget | None = None):
        policy = policy or self.policy(s)
        budget = budget or Budget()  # one decision, one time limit, however many edits it covers
        if name != delegate_edit.APPLY:
            return policy.decide(name, args, budget)
        proposal = (s["run"].get("delegate_proposals") or {}).get(str(args.get("patch_id")))
        if proposal is None:  # nothing to write; execution reports the unknown patch_id
            return policy.decide(name, args, budget)
        rank = {ALLOW: 0, ASK: 1, DENY: 2}
        decisions = [policy.decide("edit_file", {"path": e["path"], "old_text": e["old_text"],
                                                 "new_text": e["new_text"]}, budget) for e in proposal["edits"]]
        decisions += [policy.decide("edit_file", {"path": path}, budget) for path in proposal["hashes"]
                      if not any(e["path"] == path for e in proposal["edits"])]
        return max(decisions, key=lambda d: rank.get(d.action, 1))

    def _context_banner(self, s: dict, name: str, tainted: bool = False) -> str:
        policy = self.policy(s) if name.startswith("mcp__") else None
        return taint.context_banner(name, mcp_client=isinstance(policy, Policy) and policy.is_mcp_client_tool(name),
                                    tainted=tainted)

    def _result_banner(self, s: dict, name: str, args: dict, tainted: bool = False) -> str:
        """The context-only banner for a result (taint.context_banner); `tainted` when it carried taint sources. A
        read_artifact range gets the banner of any result its artifact was stored from (identical outputs share one),
        so a masked MCP result, transcript or tainted session_search stays marked when recovered, also in a fork."""
        if name != "read_artifact":
            return self._context_banner(s, name, tainted)
        digest = str(args.get("artifact_id") or "")
        return self.artifact_banners(s, [digest]).get(digest, "")

    def artifact_banners(self, s: dict, digests: list) -> dict[str, str]:
        """Digest -> the banner that a range of that stored result of the session gets, for those of `digests` with one."""
        sources: dict[str, set] = {digest: set() for digest in digests}
        for e in self.db.sessions.events(s["id"]):
            if e["type"] == "tool_result" and e["data"].get("artifact_id") in sources:
                sources[e["data"]["artifact_id"]].add((e["data"].get("name", ""), bool(e["data"].get("tainted"))))
        inherited = s["run"].get(INHERITED_BANNERS) or {}
        banners = {digest: next((b for b in sorted(self._context_banner(s, n, t) for n, t in found) if b),
                                inherited.get(digest, "")) for digest, found in sources.items()}
        return {digest: banner for digest, banner in banners.items() if banner}

    def _taint_from_result(self, s: dict, name: str, args: dict, output: object = None) -> None:
        policy = self.policy(s) if name.startswith("mcp__") else None
        source = taint.source_for(name, args, mcp_client=isinstance(policy, Policy) and policy.is_mcp_client_tool(name))
        if source is None and s.get("kind") == TOOLS_ONLY and name in {t["name"] for t in s.get("app_tools") or []}:
            source = ("app_tool", f"app tool {name}")  # free text from the App's data, e.g. bank descriptions (#329)
        # Else the result's own: the session session_read opened (#794), each tainted session session_search shows (#795)
        sources = [source] if source is not None else output.taint if isinstance(output, ToolOutput) else []
        for kind, origin in sources:
            self._add_taint(s["id"], kind, origin)

    def _error_result(self, s: dict, name: str, args: dict, e: Exception) -> str:
        """The result text of a failed call. A failure carrying text a remote party chose (#1060) opens with the
        tool's untrusted banner and taints the session exactly as a successful result of that call would."""
        if not isinstance(e, UntrustedToolError):
            return f"Error: {e}"
        self._taint_from_result(s, name, args)
        return f"{e.banner}\nError: {e}"

    async def _member_tool_block(self, s: dict, call: dict, name: str, ws: Workspace) -> str | None:
        """An approved call still can't run for a household member without the tool; the recorded error, else None."""
        if session_user_id(s) == OWNER_USER_ID:
            return None
        if name in {t["function"]["name"] for t in self.tool_schemas(s, ws)}:
            return None
        output = "Error: this account cannot use that tool."
        await self._record_result(s["id"], call, name, output, ok=False)
        return output

    async def _ask_details(self, s: dict, name: str, args: dict, ws: Workspace,
                           reason: str) -> tuple[str, str, str | None]:
        """What the user sees when asked to approve a call: (detail, reason, error). An error means the call can't
        be applied as proposed, so the agent is told instead of bothering the user."""
        detail, reason, error, _ = await self._ask_card(s, name, args, ws, reason)
        return detail, reason, error

    async def _ask_card(self, s: dict, name: str, args: dict, ws: Workspace,
                        reason: str) -> tuple[str, str, str | None, dict]:
        """_ask_details and the approval's binding: the state of each file its card was made from (file_state), from
        the same read as the card. A file change is applied only while that state still holds."""
        unshown = unshown_change(name, args)
        if unshown is not None:
            return "", reason, f"Error: {unshown}", {}
        if name in ("write_file", "edit_file"):
            empty = ("Error: the harness couldn't work out this change's diff (the path or old_text doesn't apply, "
                     "the file can't be read, or nothing changes), so it was not asked and nothing was written.")
        elif name == delegate_edit.APPLY:
            proposal = (s["run"].get("delegate_proposals") or {}).get(str(args.get("patch_id")))
            if proposal is None:
                return "", reason, f"Error: unknown patch_id {args.get('patch_id')!r}; call delegate_edit first.", {}
            empty = ("Error: this proposal no longer applies to the files as they are now (or changes nothing), so "
                     "it was not asked and nothing was written. Call delegate_edit again.")
        else:
            return await self._kit_details(s, name, args, reason)
        try:
            # The diff and the binding from one read of each file, on the host that writes it.
            if name == delegate_edit.APPLY:
                card = asyncio.to_thread(delegate_edit.preview_bound, ws.files, proposal)
            else:
                card = ws.approval_card(name, args)
            diff, binding = await (self._remote_await(s["id"], ws, name, card) if isinstance(ws, RemoteWorkspace) else card)
            if not diff:  # a card that shows nothing would not show what the write does
                return "", reason, empty, {}
            card = card_diff(diff, FILE_SPLIT_HINTS[name])
        except ToolError as e:
            return "", reason, f"Error: {e}", {}
        return card, reason, None, binding

    async def _kit_details(self, s: dict, name: str, args: dict,
                           reason: str) -> tuple[str, str, str | None, dict]:
        """_ask_card for a module tool whose toolkit makes its own card (the memory library): its preview_bound
        returns (detail, warning, binding), or its preview (detail, warning) with no binding."""
        kit = next((k for k in self.daemon_toolkits(s) if name in k.tool_names and hasattr(k, "preview")), None)
        if kit is None:
            return "", reason, None, {}
        try:
            if hasattr(kit, "preview_bound"):
                detail, warning, binding = await kit.preview_bound(name, args)
            else:
                (detail, warning), binding = await kit.preview(name, args), {}
        except ToolError as e:
            return "", reason, f"Error: {e}", {}
        return detail, f"{reason} {warning}".strip(), None, binding

    async def _wait_approval(self, aid: str) -> dict:
        """Wait for the decision. Past `approval_timeout_seconds` the approval is denied and ApprovalExpired raised."""
        event = self.approval_events.setdefault(aid, asyncio.Event())
        try:
            while True:
                approval = self.db.sessions.get_approval(aid)
                if approval["status"] != "pending":
                    return approval
                left = self._approval_time_left(approval)
                if left is not None and left <= 0:
                    await self._expire_approval(approval)
                    continue
                try:
                    await asyncio.wait_for(event.wait(), timeout=30 if left is None else min(30, left))
                except asyncio.TimeoutError:
                    pass
                event.clear()
        finally:
            self.approval_events.pop(aid, None)

    def _approval_time_left(self, approval: dict) -> float | None:
        limit = float(self.cfg.approval_timeout_seconds or 0)
        if limit <= 0:
            return None
        return float(approval["created_at"]) + limit - time.time()

    async def _expire_approval(self, approval: dict) -> None:
        """Deny an approval nobody decided in time and end its run; a decision that landed first stands."""
        if await self._decide_expired(approval):
            raise ApprovalExpired(approval["id"])

    async def _decide_expired(self, approval: dict) -> bool:
        """Deny `approval` as expired; False when a decision landed first."""
        sid, aid = approval["session_id"], approval["id"]
        note = "Expired: nobody decided it in time."

        def expire() -> bool:
            if not self.db.sessions.decide_approval(aid, "denied", note):
                return False
            self.bus.emit(sid, "approval_decided", {"id": aid, "status": "denied", "note": note, "expired": True})
            return True
        return await self.db.for_session(sid).awrite(expire)

    async def _execute(self, sid: str, call: dict, name: str, args: dict, ws: Workspace,
                       max_chars: int = 10**9) -> str:
        await self._acquire(sid)  # e.g. resumed after a restart with the approval already granted
        s = self.db.sessions.get_session(sid)
        assert s is not None  # the loop only resolves calls of a session it holds
        if name == "run_shell":
            args = self._shell_within_budget(s, args)
        approval_id = call.get("approval_id")

        def start() -> dict | None:
            """Mark the call as started and its approval as used in one commit, so a restart finds both or neither:
            before it the approved call still runs, once; after it, it never runs on this approval again. The new
            `run`, or None when the approval was used already."""
            if approval_id and not self.db.sessions.use_approval(sid, approval_id):
                return None
            return self.db.sessions.patch_run(sid, executing={"id": call["id"], "name": name}) or s["run"]
        run = self.db.for_session(sid).write(start)
        s["run"] = s["run"] if run is None else run
        started = time.monotonic()
        ok = True
        try:
            if run is None:
                raise ToolError("the approval of this call was already used, so nothing was run. Make the call again "
                                "to ask for a new one.")
            kit = next((k for k in self.daemon_toolkits(s) if name in k.tool_names), None)
            gate = self._module_gate(kit)
            with telemetry.span((gate.span if gate is not None else "") or "sandbox_exec", {"gen_ai.tool.name": name}):
                output = await self._dispatch(sid, s, call, name, args, ws, kit)
        except (ToolError, OSError, UnicodeError) as e:
            ok = False
            output = self._error_result(s, name, args, e)
        if ok:
            self._taint_from_result(s, name, args, output)
        extra = {}
        artifact_content = None
        tainted = False
        if isinstance(output, ToolOutput):
            extra = dict(output.extra)
            artifact_content = output.artifact_content
            if output.taint:  # the event says so, for the banner of a read_artifact range of it (#798)
                tainted = extra["tainted"] = True
            output = output.text
        # The tool-result boundary (#777): a lone surrogate (an MCP JSON "\ud800", say) becomes U+FFFD here, so the
        # digest, the artifact store, the session database and the model request below all get valid UTF-8.
        output = utf8_text(output)
        if artifact_content is not None:
            artifact_content = utf8_text(artifact_content)
        # Store the untruncated shell string, then middle-truncate the model-facing text.
        # run_shell, verify and the other results share this artifact_tool_available gate: a recover-with-read_artifact
        # footer is only valid when the session can actually call that tool. Keep the branches in sync.
        if ok and name == "run_shell":
            limits = resolve_tool_output(self.cfg, self.project_for(s))
            cap = clamp_tool_limit(args.get("max_chars"), limits.run_shell_chars, limits.run_shell_chars_max)
            if len(output) > cap:
                artifact_content = output
                output = self._bound_result(s, output, cap, capped=CAPTURE_CAPPED_NOTE in output)
        elif ok and name == "verify" and extra.get("verify") is not None:
            limits = resolve_tool_output(self.cfg, self.project_for(s))
            cap = limits.verify_summary_chars
            rendered = render_verify(extra["verify"], cap)
            raw = artifact_content or ""
            if self.artifact_tool_available(s):
                output = bound_rendered(rendered, cap, raw)
            else:
                output = bound_rendered(rendered, cap, raw, artifact_available=False)
        elif ok and name not in ("run_shell", "verify", "read_artifact"):
            # read_artifact is the recovery path: storing its range again would let masking loop on it.
            output, stored = self._bound_native(s, output)
            if stored is not None:
                artifact_content = stored
        # MCP results, session_read transcripts and tainted session_search results (#798) open with a banner in the
        # model's context only (#644). Size the artifact on the bannered text, so masking recovers the plain text
        # rather than storing the banner.
        banner = self._result_banner(s, name, args, tainted) if ok else ""
        change = None  # what the run keeps of a change to the files: written with its result, so no stop comes between
        if ok and name in ("write_file", "edit_file"):
            path = str(args.get("path") or "").replace("\\", "/")
            if path:
                change = functools.partial(self._touch, sid, path)
        elif ok and name == delegate_edit.APPLY:
            change = functools.partial(self._proposal_applied, sid, str(args.get("patch_id", "")))
        output_chars = len(output)
        output, artifact_content = self._fit_turn(s, name, output, ok, artifact_content, banner, max_chars)
        await self._record_result(sid, call, name, output, ok=ok, change=change, seconds=time.monotonic() - started,
                            artifact_content=artifact_content, extra=extra, output_chars=output_chars, banner=banner)
        return banner + output

    def _fit_turn(self, s: dict, name: str, output: str, ok: bool, artifact_content: str | None, banner: str,
                  max_chars: int) -> tuple[str, str | None]:
        """(text, what is stored whole) of a result that may take `max_chars` of its turn's budget, failed or not."""
        # A recovered range is already backed by its artifact; storing it again would let masking loop on it.
        if artifact_content is None:
            artifact_content = (output if ok and name != "read_artifact"
                                and len(banner) + len(output) >= self.cfg.mask_min_chars
                                and self.artifact_tool_available(s) else None)
        elif not self.artifact_tool_available(s):
            artifact_content = None
        if len(banner) + len(output) > max_chars:
            output = self._cut_to_fit(output, artifact_content, name == "verify", max(0, max_chars - len(banner)),
                                      max_chars)
        return output, artifact_content

    @staticmethod
    def _cut_to_fit(output: str, stored: str | None, rendered: bool, room: int, max_chars: int) -> str:
        """Cut a result to the `room` left in its turn's budget. A result backed by a stored artifact keeps its
        read_artifact footer, the only place the model learns the artifact id (#775 review): the stored text is
        re-bounded to fit instead, or for verify (`rendered`) the summary is trimmed; with no room, only the footer."""
        note = (f"\n... {compaction.OUTPUT_CUT}{max_chars} characters: this turn's tool results "
                "would overflow the context window. Request less at once, e.g. a smaller line range.]")
        if stored is None:
            return output[:room] + note
        digest = hashlib.sha256(stored.encode("utf-8")).hexdigest()
        capped = artifact_footer(len(stored), digest, capped=True)
        footer = capped if output.endswith("\n" + capped) else artifact_footer(len(stored), digest)
        body = output.removesuffix("\n" + footer) if rendered else stored
        limit = room - len(footer) - len(note) - len(f"\n\n... [{len(body)} characters truncated] ...\n")
        return (truncate_middle(body, limit) + "\n" if limit > 0 else "") + footer + note

    def _bound_result(self, s: dict, output: str, cap: int, capped: bool = False) -> str:
        """The model-facing head and tail of an output over `cap`, which the caller stores whole as the artifact. The
        read_artifact footer only when the session can call that tool; otherwise plain middle truncation."""
        if self.artifact_tool_available(s):
            return bound_shell_text(output, cap, hashlib.sha256(output.encode("utf-8")).hexdigest(), capped)
        return truncate_middle(output, cap)

    def _bound_native(self, s: dict, output: str) -> tuple[str, str | None]:
        """(model-facing text, text to store) for a successful native result other than run_shell, verify and
        read_artifact: over `result_chars` it gets run_shell's shape (#670). Hosted sessions' results are unchanged."""
        if s.get("backend", "local") != "local":
            return output, None
        cap = resolve_tool_output(self.cfg, self.project_for(s)).result_chars
        if len(output) <= cap:
            return output, None
        return self._bound_result(s, output, cap), output

    async def _record_bounded(self, sid: str, call: dict, name: str, output: str,
                              change: Callable[[], object] | None = None) -> None:
        """Record a successful result the loop builds itself (update_state, reset_round, finish), bounded the same way.
        `change`: as for `_record_result`."""
        s = self.db.sessions.get_session(sid)
        assert s is not None  # the loop only resolves calls of a session it holds
        output, stored = self._bound_native(s, output)
        await self._record_result(sid, call, name, output, ok=True, change=change,
                                  artifact_content=stored if self.artifact_tool_available(s) else None)

    async def _dispatch(self, sid: str, s: dict, call: dict, name: str, args: dict, ws: Workspace, kit) -> str:
        """Run one authorized tool call wherever it lives (daemon, app, image service, sandbox, runner)."""
        if name == "read_artifact":
            if not self.artifact_tool_available(s):
                raise ToolError("unknown tool 'read_artifact'")
            output = self._read_artifact(sid, args)
        elif name in delegate_edit.TOOL_NAMES:
            if not self.delegate_edit_available(s) or not isinstance(ws, Workspace):
                raise ToolError(f"unknown tool '{name}'")
            output = await (self._delegate_propose(sid, args, ws) if name == delegate_edit.PROPOSE
                            else self._delegate_apply(sid, args, ws, call))
        elif self.app_tools is not None and name in self.app_tools.names(s):
            def waiting() -> None:  # the app works on it: give the GPU to other sessions meanwhile
                self.scheduler.release(sid)
                self.set_status(sid, "waiting_app")
            output = await self.app_tools.call(s, call["id"], name, args, on_wait=waiting,
                                               on_resume=lambda: self._acquire(sid))
        elif (gate := self._module_gate(kit)) is not None and gate.workspace:
            output = await self._call_workspace_kit(sid, s, ws, kit, name, args)
        elif kit is not None and getattr(kit, "wants_session", False):
            output = await kit.call(name, args, session=s, call_id=call["id"])
        elif kit is not None:
            output = await kit.call(name, args)  # daemon-side for every target
        elif isinstance(ws, RemoteWorkspace):
            await self._wait_for_target(sid)
            binding = self._approved_binding(sid, call, name, args)
            output = await (self._remote_call(sid, ws, name, args) if binding is None
                            else self._remote_await(sid, ws, name, ws.write_bound(name, args, binding)))
        else:
            binding = self._approved_binding(sid, call, name, args)
            output = await (ws.call(name, args) if binding is None else ws.write_bound(name, args, binding))
        return output

    def _write_approval(self, sid: str, call: dict, name: str, args: dict) -> dict | None:
        """The approval a file change runs on; None for a call the policy allowed, which showed no card.

        `call["approval_id"]` is what the decision said (`_authorize`): the approval's id, or "" for a call the policy
        allowed. Without it, the newest approval recorded for this exact call counts, used or not. An approval that
        says anything but yes, or that is not the one the call was let run on, writes nothing."""
        approval_id = call.get("approval_id")
        if approval_id == "":
            return None
        approval = self.db.sessions.approval_for_exact_call(sid, call["id"], harness_tool_names(name), args)
        if approval is None and not approval_id:
            return None
        if approval is None or approval["status"] != "approved" or (approval_id and approval["id"] != approval_id):
            raise ToolError("the approval of this change could not be found, so nothing was written. Propose the "
                            "change again.")
        return approval

    def _approved_binding(self, sid: str, call: dict, name: str, args: dict) -> dict | None:
        """For an approved write_file or edit_file (`_write_approval`), the state its card was made from (its binding:
        each file's bytes, existence and mode), which the write checks as it writes (write_bound); else None."""
        approval = self._write_approval(sid, call, name, args) if name in ("write_file", "edit_file") else None
        if approval is None:
            return None
        if not approval.get("binding"):  # asked before approvals recorded it: it can't be checked, so ask again
            raise ToolError(f"{args.get('path')} changed after this change was approved, so the approved diff no "
                            "longer matches. Nothing was written: read the file again and propose the change again.")
        return approval["binding"]

    # delegated edits (#157)
    @staticmethod
    def _delegate_result(patch_id: str | None = None, summary: str = "", status: str = "proposed",
                         error: str | None = None) -> str:
        """Everything the worker sees from delegate_edit or apply_delegated_edit: never file text or snippets."""
        return json.dumps({"patch_id": patch_id, "summary": summary, "status": status, "error": error})

    async def _delegate_propose(self, sid: str, args: dict, ws: Workspace) -> str:
        """Ask a fresh, bounded model call for search/replace edits to the listed files and store them as a
        proposal on the run. Failures are tool errors in the same {patch_id, summary, status, error} shape."""
        try:
            return await self._delegate_propose_inner(sid, args, ws)
        except ToolError as e:
            raise ToolError(self._delegate_result(status="error", error=str(e))) from None

    async def _delegate_propose_inner(self, sid: str, args: dict, ws: Workspace) -> str:
        s = self.db.sessions.get_session(sid)
        model = self.cfg.models[s["model"]]
        paths = [str(p) for p in args.get("paths") or []]
        cap = int(delegate_edit.INPUT_SHARE * model.context_tokens * s["run"].get("chars_per_token", 3.0))
        texts = await asyncio.to_thread(delegate_edit.read_inputs, ws.files, paths, cap)
        key = delegate_edit.edit_key(list(texts), args.get("task_id"))

        def count_attempt() -> int:  # the attempts already made; one more is counted while the limit allows it
            counts = dict(self.db.sessions.get_session(sid)["run"].get("delegate_edits") or {})
            made = counts.get(key, 0)
            if made < delegate_edit.MAX_ATTEMPTS:
                self.db.sessions.patch_run(sid, delegate_edits={**counts, key: made + 1})
            return made
        made = await self.db.for_session(sid).awrite(count_attempt)
        if made >= delegate_edit.MAX_ATTEMPTS:  # raised here: raised in the job, it would take a cancel's place
            raise ToolError(f"this edit was already delegated {made} times without being applied; make "
                            "the change yourself with edit_file")
        try:
            completion = await self._model_call(
                sid, model, delegate_edit.request(str(args.get("instruction", "")), texts), None, None,
                max_tokens=min(model.max_tokens or delegate_edit.DELEGATE_MAX_TOKENS,
                               delegate_edit.DELEGATE_MAX_TOKENS),
                extra={"chat_template_kwargs": {"enable_thinking": False}})
        except llm.LLMError as e:  # no usage to record: the endpoint returned none
            raise ToolError(f"the delegate call failed: {e}") from None
        self._add_delegate_tokens(sid, completion)
        summary, edits = delegate_edit.parse_reply(completion.content, completion.finish_reason, texts)
        new_texts = delegate_edit.apply_to_texts(texts, edits)
        summary = delegate_edit.summarize(summary, edits, new_texts, texts)
        patch_id, proposal = delegate_edit.new_proposal(texts, edits, key, summary)

        def store_proposal() -> None:
            run = self.db.sessions.get_session(sid)["run"]
            proposals = {k: v for k, v in (run.get("delegate_proposals") or {}).items() if v.get("key") != key}
            proposals[patch_id] = proposal  # a new proposal for the same edit supersedes the old one
            self.db.sessions.patch_run(sid, delegate_proposals=proposals)
        await self.db.for_session(sid).awrite(store_proposal)
        return self._delegate_result(patch_id, summary)

    async def _delegate_apply(self, sid: str, args: dict, ws: Workspace, call: dict) -> str:
        """Write a stored proposal, all of it or nothing. A stale file is an error and doesn't use up a retry. An
        approved apply writes only while the change worked out again is the one its card showed. The proposal goes off
        the run with the call's result (`_proposal_applied`)."""
        patch_id = str(args.get("patch_id", ""))
        proposal = (self.db.sessions.get_session(sid)["run"].get("delegate_proposals") or {}).get(patch_id)
        try:
            if proposal is None:
                raise ToolError(f"unknown patch_id {patch_id!r}; call delegate_edit first")
            approval = self._write_approval(sid, call, delegate_edit.APPLY, args)
            binding = None
            if approval is not None:
                diff = await asyncio.to_thread(delegate_edit.preview, ws.files, proposal)
                try:
                    card = card_diff(diff, FILE_SPLIT_HINTS[delegate_edit.APPLY]) if diff else None
                except ToolError:
                    card = None
                binding = approval.get("binding")
                if card is None or card != approval["detail"] or not binding:
                    raise ToolError("the files changed after this proposal was approved, so the approved diff no "
                                    "longer matches. Nothing was written: call delegate_edit again.")
            # Approved: checked against its binding and written as one step.
            written = await asyncio.to_thread(delegate_edit.apply, ws.files, proposal, binding)
        except ToolError as e:
            raise ToolError(self._delegate_result(patch_id, status="error", error=str(e))) from None
        return self._delegate_result(patch_id, written, status="applied")

    def _proposal_applied(self, sid: str, patch_id: str) -> None:
        """Take an applied proposal off the run, with the attempts at its edit, and count its files as touched. Run it
        in a writer job."""
        run = self.db.sessions.get_session(sid)["run"]
        proposals = dict(run.get("delegate_proposals") or {})
        proposal = proposals.pop(patch_id, None)
        if proposal is None:
            return
        edits = {k: v for k, v in (run.get("delegate_edits") or {}).items() if k != proposal["key"]}
        self.db.sessions.patch_run(sid, delegate_proposals=proposals, delegate_edits=edits)
        self._touch(sid, *proposal["hashes"])

    def _add_delegate_tokens(self, sid: str, c: llm.Completion) -> None:
        """A delegate call's tokens go to session totals (not a turn) and to a separate delegate_tokens tally, on
        the run and in totals; run["completion_tokens"], which the budget uses, stays the worker's alone."""
        def add_tokens() -> None:
            s = self.db.sessions.get_session(sid)
            totals = self._add_totals(s["totals"], c, turn=False)

            def tally(holder: dict) -> dict:
                d = dict(holder.get("delegate_tokens") or {})
                d["prompt_tokens"] = d.get("prompt_tokens", 0) + c.prompt_tokens
                d["completion_tokens"] = d.get("completion_tokens", 0) + c.completion_tokens
                d["calls"] = d.get("calls", 0) + 1
                return d
            self.db.sessions.patch_run(sid, delegate_tokens=tally(s["run"]))
            self.db.sessions.update_session(sid, totals={**totals, "delegate_tokens": tally(totals)})
        self.db.for_session(sid).write(add_tokens)

    def _read_artifact(self, sid: str, args: dict) -> str:
        """The model-facing read of a masked result: characters [start, end) of this session's artifact."""
        artifact_id = args["artifact_id"]
        start = args.get("start", 0)
        end = args.get("end")
        if (len(artifact_id) != 64 or any(c not in "0123456789abcdef" for c in artifact_id) or start < 0
                or (end is not None and end < start)):
            raise ToolError("invalid artifact range or id")
        recovered = self.db.sessions.read_artifact(sid, artifact_id, start, end)
        if recovered is None:
            raise ToolError("artifact not found")
        output, truncated = recovered
        return output + "\n[truncated; request a smaller range to continue]" if truncated else output

    async def _call_workspace_kit(self, sid: str, s: dict, ws: Workspace, kit, name: str, args: dict) -> str:
        """A module tool that writes into the session workspace: on the tower by path, on a runner through put_file."""
        put_bytes = None
        root = Path(s["workspace"]) if s["target"] == "tower" else None
        if root is None and isinstance(ws, RemoteWorkspace):
            async def put_bytes(rel: str, data: bytes) -> str:
                await self._wait_for_target(sid)
                return await self._remote_await(sid, ws, "put_file", ws.put_file(rel, data))
        return await kit.call(name, {**args, "_session": sid}, workspace_root=root, put_bytes=put_bytes)

    def _bump(self, sid: str, counter: str) -> None:
        self.db.sessions.bump_run(sid, **{counter: 1})

    async def _record_result(self, sid: str, *args, **kwargs) -> None:
        await self.db.for_session(sid).awrite(self._put_result, sid, *args, **kwargs)

    def _put_result(self, sid: str, call: dict, name: str, output: str, ok: bool, seconds: float = 0.0,
                    artifact_content: str | None = None, extra: dict | None = None,
                    output_chars: int | None = None, banner: str = "", invalid: bool = False,
                    change: Callable[[], object] | None = None) -> None:
        """Append the tool message to the context and emit tool_result. `banner` opens the context message only;
        the event and any artifact keep the plain output. `invalid` marks a call the harness rejected before running
        it (bad JSON, unknown tool, bad arguments), for the stuck caps. `change` writes what else the run keeps of the
        call, in the same transaction, which is the caller's inside a write."""
        def record_result() -> None:
            nonlocal output, output_chars
            if change is not None:
                change()  # before the row is read, as `run` is written back whole below
            s = self.db.sessions.get_session(sid)
            run = s["run"]
            run["tool_calls"] = run.get("tool_calls", 0) + 1
            if not ok:
                run["tool_errors"] = run.get("tool_errors", 0) + 1
            note, stop = stuck.observe(run, self._stuck_caps(), name, (call.get("function") or {}).get("arguments"),
                                       output, ok, invalid)
            if note:
                output += note
                if output_chars is not None:
                    output_chars += len(note)
            if (run.get("executing") or {}).get("id") == call["id"]:
                run["executing"] = None
            context = s["context"] + [{"role": "tool", "tool_call_id": call["id"], "content": banner + output}]
            artifact_id = None
            if artifact_content is not None:
                artifact_id = hashlib.sha256(artifact_content.encode("utf-8")).hexdigest()
                try:
                    self.db.sessions.put_artifact(sid, artifact_id, artifact_content)
                except Exception:
                    output = _without_unstored_artifact(output, artifact_id)
                    context[-1]["content"] = banner + output
                    artifact_id = None
            payload = {"id": call["id"], "name": name, "ok": ok, "artifact_id": artifact_id,
                       "seconds": round(seconds, 2),
                       "output_chars": len(output) if output_chars is None else output_chars,
                       "output": truncate_middle(output, 20000)}
            if extra:
                payload.update(extra)
            self.db.sessions.update_session(sid, context=context, run=run)
            self.bus.emit(sid, "tool_result", payload)
            if stop is not None:
                self.bus.emit(sid, "stuck", stop)
        self.db.for_session(sid).write(record_result)

    def _put_app_answer(self, sid: str, call: dict, name: str) -> int | None:
        """Inside a write, of the running call that is being cut off: when it is one of an App's tool and the App has
        answered it, put that answer where the agent finds it, as `_execute` would have. How much of the turn's budget
        it takes, or None when there is no answer."""
        if self.app_tools is None or (row := self.app_tools.cut_off(sid)) is None:
            return None
        s = self.db.sessions.get_session(sid)
        assert s is not None  # the caller's write has read it
        try:
            output, ok = utf8_text(self.app_tools.answer(row)), True
            self._taint_from_result(s, name, row["args"], output)
        except ToolError as e:
            output, ok = utf8_text(self._error_result(s, name, row["args"], e)), False
        stored = None
        if ok:
            output, stored = self._bound_native(s, output)
        output_chars = len(output)
        # A run whose model is gone ends too, and nothing says how much fits.
        left = self._turn_budget(s) if s["model"] in self.cfg.models else 0
        banner = self._result_banner(s, name, row["args"]) if ok else ""
        output, stored = self._fit_turn(s, name, output, ok, stored, banner, max(2000, left))
        self._put_result(sid, call, name, output, ok=ok, seconds=row["finished_at"] - row["created_at"],
                         artifact_content=stored, output_chars=output_chars, banner=banner)
        return len(banner) + len(output)

    def _stuck_caps(self) -> stuck.Caps:
        return stuck.Caps(self.cfg.stuck_nudge_after, self.cfg.stuck_stop_after, self.cfg.stuck_invalid_after)

    def _progress_reporter(self, sid: str, event: str, base: dict):
        """on_progress callback that sends throttled ephemeral progress events for long prompts."""
        state = {"first": None, "last": 0.0}

        async def report(processed: int, total: int, cache: int = -1) -> None:
            if state["first"] is None:
                state["first"] = cache if cache >= 0 else processed  # the first chunk covers the cached prefix
            if total - state["first"] < PROGRESS_MIN_TOKENS:
                return
            now = time.monotonic()
            if processed < total and now - state["last"] < 0.5:
                return
            state["last"] = now
            self.bus.ephemeral(sid, event, {**base, "processed": processed, "total": total,
                                            "cached": state["first"]})
        return report

    async def _update_notes_call(self, sid: str, call: dict, args: dict) -> None:
        """Deprecated alias: set notes only and preserve every other state field."""
        notes = args["notes"]

        def update_notes() -> None:
            fields = {"notes": notes}
            state = self.db.sessions.get_session(sid)["run"].get("state")
            if isinstance(state, dict):
                fields["state"] = {**state, "notes": notes}
                self.bus.emit(sid, "state", {"state": fields["state"]})
            self.db.sessions.patch_run(sid, **fields)
            self.bus.emit(sid, "notes", {"notes": notes})
        await self.db.for_session(sid).awrite(update_notes)
        await self._record_bounded(sid, call, "update_notes", f"Notes saved ({len(notes)} characters).")

    async def _update_state_call(self, sid: str, call: dict, args: dict) -> None:
        try:
            payload = agent_state.validate_state(args, self.cfg.state_max_chars)
        except ToolError as e:
            self._bump(sid, "invalid_tool_calls")
            await self._record_result(sid, call, "update_state", f"Error: {e}", ok=False, invalid=True)
            return

        def update_state() -> None:
            self.db.sessions.patch_run(sid, state=payload, notes=payload["notes"])
            self.bus.emit(sid, "state", {"state": payload})
            if payload["notes"]:
                self.bus.emit(sid, "notes", {"notes": payload["notes"]})
        await self.db.for_session(sid).awrite(update_state)
        await self._record_bounded(sid, call, "update_state",
                                   f"State saved ({len(agent_state.dump_state(payload))} characters).")

    async def _reset_round_call(self, sid: str, call: dict, args: dict) -> None:
        if args:
            self._bump(sid, "invalid_tool_calls")
            await self._record_result(sid, call, "reset_round",
                                "Error: reset_round takes no arguments.", ok=False, invalid=True)
            return
        s = self.db.sessions.get_session(sid)
        if not self.has_valid_saved_state(s):
            self._bump(sid, "invalid_tool_calls")
            await self._record_result(sid, call, "reset_round",
                                "Error: call update_state first so a valid saved state exists before reset_round.",
                                ok=False, invalid=True)
            return
        self.db.sessions.patch_run(sid, pending_round_reset=True)
        await self._record_bounded(sid, call, "reset_round", "Round reset scheduled.")

    @staticmethod
    def has_valid_saved_state(s: dict) -> bool:
        """True when this session's run carries schema-valid state from a successful update_state."""
        return agent_state.is_valid_state((s.get("run") or {}).get("state"))

    def _guidance_eligible(self, s: dict) -> bool:
        """Local-model agent sessions on the tower read the workspace's AGENTS.md or CLAUDE.md (#642)."""
        return (s.get("kind", "agent") == "agent" and s.get("target") == "tower"
                and s.get("backend", "local") == "local" and not s.get("workspace_removed")
                and bool(s.get("context")))

    def _repo_map_eligible(self, s: dict) -> bool:
        """Experiment (#264): only local-model agent sessions on the tower, with the switch on, get a map."""
        return self.cfg.repo_map.enabled and self._guidance_eligible(s)

    def _with_workspace_context(self, s: dict, context: list) -> list:
        """`context` with its system message carrying a fresh guidance section and, with the switch on, a fresh
        repo map after it (each left out when empty)."""
        from . import repomap, workspace_guidance
        system = context[0]
        workspace = Path(s["workspace"])
        content = workspace_guidance.apply_to_prompt(repomap.strip_section(system["content"]), workspace)
        if self._repo_map_eligible(s):
            content = repomap.apply_to_prompt(content, workspace, self.cfg.repo_map.budget_tokens)
        return context if content == system["content"] else [{**system, "content": content}, *context[1:]]

    def _workspace_context_at_start(self, sid: str) -> None:
        """Add the workspace guidance and map once, the first time a session runs, after the clone; later changes
        only come from a round reset."""
        s = self.db.sessions.get_session(sid)
        run = s["run"]
        if not self._guidance_eligible(s) or run.get("workspace_context_applied") or run.get("repo_map_applied"):
            return
        context = self._with_workspace_context(s, s["context"])

        def applied() -> None:
            self.db.sessions.update_session(sid, context=context)
            self.db.sessions.patch_run(sid, workspace_context_applied=True)
        self.db.for_session(sid).write(applied)

    def _snapshot_git_baseline(self, sid: str) -> None:
        s = self.db.sessions.get_session(sid)
        if s.get("kind", "agent") != "agent" or s.get("target") != "tower" or s.get("workspace_removed"):
            return
        if "git_baseline" in s["run"]:
            return
        snapshot = agent_state.snapshot_git_baseline(Path(s["workspace"]))
        if snapshot is None:
            return
        self.db.sessions.patch_run(sid, git_baseline=snapshot)  # the row as it is after git, not the copy from before

    def _files_modified(self, s: dict) -> list[str]:
        """Git changes since the run-start HEAD on tower agent sessions; otherwise write/edit paths."""
        touched = list(s["run"].get("files_touched") or [])[:agent_state.FILES_MODIFIED_MAX]
        if s.get("kind", "agent") != "agent" or s.get("target") != "tower" or s.get("backend", "local") != "local":
            return touched
        if s.get("workspace_removed"):
            return touched
        baseline = s["run"].get("git_baseline")
        if not isinstance(baseline, dict):
            return touched
        paths = agent_state.files_modified_since(Path(s["workspace"]), baseline)
        return touched if paths is None else paths

    def log_senders(self, s: dict) -> dict[str, str]:
        """Who sent what by the event logs (harness/authorship.py). A fork's own log lacks what it inherited, so its
        parents' are read too, as far as they still exist."""
        logged: list[dict] = []
        source: dict | None = s
        while source is not None:
            logged += self.db.sessions.events(source["id"])
            source = self.db.sessions.get_session(source["parent_id"]) if source.get("parent_id") else None
        return authorship.senders(logged)

    def _reset_context(self, s: dict, context: list, payload: dict, known: dict, before: int, cpt: float,
                       overhead: int, counted: int = 0) -> tuple[list, dict]:
        """`context` after a round reset that leaves room for a reply, and what the event tells the person about what
        the model doesn't see. `counted`: the last prompt or reply didn't fit, and took so many tokens by the server's
        count where the estimate, before masking, said `before`."""
        model = self.cfg.models[s["model"]]
        measured = min(cpt, before * cpt / counted) if counted else cpt
        new = compaction.apply_round_reset(
            context, payload, authorship.limit_chars(model.context_tokens), known,
            (model.context_tokens - self._reply_tokens(model)) * measured - overhead * cpt, bool(counted))
        return new, {**({"newest_message_shortened": True} if authorship.newest_shortened(new, known) else {}),
                     **self._left_out(context, new)}

    @staticmethod
    def _left_out(before: list, after: list) -> dict:
        count = authorship.left_out(after) - authorship.left_out(before)
        return {"app_context_left_out": count} if count > 0 else {}

    def _give_up_information(self, s: dict, context: list, counted: int, known: dict, at_least_one: bool = False,
                             enough: bool = False) -> dict | None:
        """`context` stored without the oldest context blocks of an app, so that by the estimate it leaves room for a
        reply. `s`, as it was sent, took `counted` tokens by the server's count and was too long, so the window is taken
        to be no larger than that. The estimate goes by the average density of all of `s`: where masking took a dense
        result, a block can go although there was room. `at_least_one`: `context` is as the server refused it, so
        it can't stay as it is, whatever the estimate says. None if there is none to give up, no need to, or not `enough`."""
        sid, model = s["id"], self.cfg.models[s["model"]]
        tools = len(json.dumps(self.tool_schemas(s, self.workspace(s))))
        ratio = (sum(compaction.message_chars(m) for m in s["context"]) + tools) / counted
        window = min(model.context_tokens, counted)
        room = (window - min(model.max_tokens, window // 2)) * ratio - tools
        size = sum(compaction.message_chars(m) for m in context)
        new = authorship.without_information(context, known, size - room, at_least_one)
        after = sum(compaction.message_chars(m) for m in new)
        if new is context or enough and after > room:
            return None

        def give_up() -> None:
            self.db.sessions.update_session(sid, context=new)
            self.db.sessions.unset_run(sid, "pending_round_reset", "no_room")
            self.bus.emit(sid, "compaction", {"tier": "elide", "tokens_before": round((size + tools) / ratio),
                                              "tokens_after": int((after + tools) / ratio),
                                              "context_tokens": model.context_tokens, "reason": "overflow",
                                              **self._left_out(context, new)})
        self.db.for_session(sid).write(give_up)
        return self.db.sessions.get_session(sid)

    @staticmethod
    def _reply_tokens(model: ModelConfig) -> int:
        return min(model.max_tokens, model.context_tokens // 2)

    def _round_reset(self, s: dict, context: list, before: int, cpt: float, overhead: int, counted: int = 0,
                     reason: str = "", known: dict | None = None) -> dict:
        sid = s["id"]
        model = self.cfg.models[s["model"]]
        payload = agent_state.inject_payload(s["run"].get("state"), self._files_modified(s),
                                             self.cfg.state_max_chars)
        new_context, told = self._reset_context(
            s, context, payload, self.log_senders(s) if known is None else known, before, cpt, overhead, counted)
        if self._guidance_eligible(s):  # the one place the guidance and map are refreshed after the start
            new_context = self._with_workspace_context(s, new_context)
        after = compaction.estimate_tokens(new_context, cpt) + overhead

        def round_reset() -> None:
            self.db.sessions.update_session(sid, context=new_context)
            self.db.sessions.unset_run(sid, "pending_round_reset", "no_room")
            self.bus.emit(sid, "compaction", {"tier": "round_reset", "tokens_before": before, "tokens_after": after,
                                              "context_tokens": model.context_tokens,
                                              **({"reason": reason} if reason else {}), **told})
        self.db.for_session(s["id"]).write(round_reset)
        return self.db.sessions.get_session(sid)

    def _reset_pays(self, s: dict, context: list, pressure: int, cpt: float, overhead: int,
                    senders: Callable[[], dict]) -> bool:
        """Whether a reset that nothing forces is worth rewriting the prompt for. Over the threshold that is the first
        one, and a later one that frees enough; once there is no room for a reply, anything it frees will do. At any
        size it is one that puts a shortened request back, once for each request: what it is estimated from can be far
        from how dense the request is."""
        model = self.cfg.models[s["model"]]

        def after(files: list[str]) -> list:
            payload = agent_state.inject_payload(s["run"].get("state"), files, self.cfg.state_max_chars)
            return self._reset_context(s, context, payload, senders(), pressure, cpt, overhead)[0]
        over = pressure >= self.cfg.reset_at * model.context_tokens
        cut = any(authorship.WHOLE in m and authorship.AGAIN not in m for m in context)
        if not over and not cut:
            return False
        if over and not compaction.reset_again(context):
            return True
        estimate = after(list(s["run"].get("files_touched") or [])[:agent_state.FILES_MODIFIED_MAX])  # without git
        if cut and authorship.restored(context, estimate) \
                and authorship.restored(context, after(self._files_modified(s))):
            return True
        freed = compaction.estimate_tokens(context, cpt) - compaction.estimate_tokens(estimate, cpt)
        full = pressure + self._reply_tokens(model) > model.context_tokens
        return over and freed >= (1 if full else compaction.RESET_MIN_SHARE * model.context_tokens)

    # compaction
    async def _maybe_compact(self, s: dict) -> dict:
        sid = s["id"]
        model = self.cfg.models[s["model"]]
        n = model.context_tokens
        cpt = s["run"].get("chars_per_token", 3.0)
        # Tool schemas are part of every prompt but not of the context list.
        overhead = efficiency.schema_overhead(self.tool_schemas(s, self.workspace(s)), cpt)["schema_tokens"]
        before = compaction.estimate_tokens(s["context"], cpt) + overhead
        context, artifacts, masked_chars, outcomes = s["context"], {}, 0, None
        if self.artifact_tool_available(s):  # a receipt tells the model to call read_artifact
            outcomes = self._tool_outcomes(sid, s["context"])  # loaded once a pass: trim reuses them
            if compaction.mask_due(before, n, self.cfg.mask_batch_at, self.cfg.elide_at):
                masked, found, saved = self._mask_used_results(s, outcomes)
                if compaction.mask_batch_worthwhile(saved / cpt, before, n, self.cfg.mask_batch_at, self.cfg.elide_at):
                    context, artifacts, masked_chars = masked, found, saved
        await self._store_masked(sid, context, artifacts, masked_chars, cpt)
        measured, s = s, self.db.sessions.get_session(sid)  # `no_room` counts the context from before masking
        # Per-turn masking keeps `before` close to the masked size. A batch can be most of it, and what it frees is
        # no reason to reset or elide.
        pressure = compaction.estimate_tokens(context, cpt) + overhead if self.cfg.mask_batch_at else before
        explicit = bool(s["run"].get("pending_round_reset"))
        valid = self.has_valid_saved_state(s)
        no_room = int(s["run"].get("no_room", 0))
        senders = functools.cache(lambda: self.log_senders(s))  # it reads the whole event log: once is enough here
        if valid and (explicit or no_room or self._reset_pays(s, context, pressure, cpt, overhead, senders)):
            with telemetry.span("compaction", {"harness.compaction_tier": "round_reset",
                                               "harness.tokens_before": before}):
                return self._round_reset(s, context, before, cpt, overhead, no_room, known=senders())
        if valid and pressure >= self.cfg.reset_at * n:
            return s  # what is left is mostly what the user wrote: no summary in place of that either
        if no_room and (given := self._give_up_information(measured, context, no_room, senders(), enough=True)):
            return given
        if explicit or no_room:
            self.db.sessions.unset_run(sid, "pending_round_reset", "no_room")
            s = self.db.sessions.get_session(sid)
        if pressure >= self.cfg.elide_at * n:
            s = await self._elide_and_summarize(s, context, before, cpt, overhead, outcomes=outcomes)
        if no_room:  # the blocks alone weren't enough, and maybe what the pass freed isn't either: then both
            s = self._give_up_information(measured, s["context"], no_room, senders()) or s
        return s

    async def _store_masked(self, sid: str, context: list, artifacts: dict, masked_chars: int, cpt: float) -> None:
        if not artifacts:
            return

        def mask_results() -> None:
            for digest, content in artifacts.items():
                self.db.sessions.put_artifact(sid, digest, content)
            self.db.sessions.update_session(sid, context=context)
            if masked_chars > 0:
                self.bus.emit(sid, "compaction", {"tier": "mask", "tokens_saved": int(masked_chars / cpt),
                                                   "characters_saved": masked_chars})
        await self.db.for_session(sid).awrite(mask_results)

    async def _compact_on_overflow(self, s: dict, refused: int = 0, known: dict | None = None,
                                   tried: set[str] | None = None) -> dict | None:
        """The model server rejected the prompt as too long, `refused` tokens where it says so. This is the one list of
        the ways to make room then, from the cheapest for the person to the last. `tried` goes from call to call of one
        turn. None: the list is at its end, and so is the run.

        At the first refusal the estimate decides:
        1. Results that a mask batch hasn't reached yet are masked.
        2. With a saved state the round is reset. Without one an app's context blocks go, if that is enough.
        3. If 2 doesn't make the context fit, an elide and summary pass, whatever `summarize_at` says.
        At each later one the estimate was wrong, and it no longer decides whether 4 or 5 is tried:
        4. At least one more message with an app's blocks goes, until none is left.
        5. Once, a pass like 3. Which messages its summary covers and how long the summary's own prompt can be goes by
           the size of what was refused. If it changes nothing, the run ends. It is behind the blocks because it puts
           the requests in other words, and it is there at all because a run that goes on is worth more than both.

        A way can be left at the end: where the server refuses the last summary's own prompt, no shorter one is tried."""
        tried = set() if tried is None else tried
        n = self.cfg.models[s["model"]].context_tokens
        counted, known = refused or n + 1, self.log_senders(s) if known is None else known
        cpt = s["run"].get("chars_per_token", 3.0)
        overhead = int(len(json.dumps(self.tool_schemas(s, self.workspace(s)))) / cpt)
        before = compaction.estimate_tokens(s["context"], cpt) + overhead
        context, artifacts = s["context"], {}
        if "first" in tried:
            if given := self._give_up_information(s, context, counted, known, at_least_one=True):
                return given
            if "last" in tried:
                return None
            tried.add("last")
            size = sum(compaction.message_chars(m) for m in context)
            last = await self._elide_and_summarize(s, context, before, cpt, overhead, overflow=True,
                                                   window=min(n * cpt, size * min(1, n / counted)))
            return None if last["context"] == context else last
        tried.add("first")
        if self.cfg.mask_batch_at and self.artifact_tool_available(s):
            context, artifacts, masked_chars = self._mask_used_results(s, self._tool_outcomes(s["id"], s["context"]))
            await self._store_masked(s["id"], context, artifacts, masked_chars, cpt)
        if not self.has_valid_saved_state(s):
            if given := self._give_up_information(s, context, counted, known, at_least_one=not artifacts, enough=True):
                return given
        else:
            s = self._round_reset(s, context, before, cpt, overhead, counted, reason="overflow", known=known)
            context = s["context"]
            if (compaction.estimate_tokens(context, cpt) + overhead) * counted <= n * before:
                return s
        return await self._elide_and_summarize(s, context, before, cpt, overhead, overflow=True)

    async def _elide_and_summarize(self, s: dict, context: list, before: int, cpt: float, overhead: int,
                                   overflow: bool = False, outcomes: dict | None = None, window: float = 0) -> dict:
        """`window`: the characters that the window holds, where a refusal shows that the estimate is too high. Only the
        summary goes by it: what it covers and how long its own prompt can be. Trim and elide don't. With it, a pass
        that finds nothing to shorten or to summarize leaves `s` as it is and says nothing."""
        sid = s["id"]
        n = self.cfg.models[s["model"]].context_tokens
        chars = window or n * cpt
        with telemetry.span("compaction", {"harness.tokens_before": before}) as span:
            context = await self._trim(s, context, cpt, outcomes)
            context, _ = compaction.elide(context)
            after = compaction.estimate_tokens(context, cpt) + overhead
            # Under summarize_at after trim and elide: no summary call, so the pass is elide-only (#639). An overflow
            # always summarizes.
            data = {"tier": "elide", "tokens_before": before, "tokens_after": after,
                    "summary_averted": not overflow and after < self.cfg.summarize_at * n}
            if overflow:
                data["reason"] = "overflow"
            if overflow or after >= self.cfg.summarize_at * n:
                split = compaction.split_for_summary(context, keep_chars=int(self.cfg.keep_recent * chars))
                if window and not split and context == s["context"]:
                    return s
                if split:
                    context = await self._summarize_context(s, context, split, data, before, cpt, overhead, chars)
            data["context_tokens"] = n
            span.set({"harness.compaction_tier": data["tier"], "harness.tokens_after": data.get("tokens_after"),
                      "harness.compaction_reason": data.get("reason", "threshold")})

            def compact() -> None:
                self.db.sessions.update_session(sid, context=context)
                if data["tier"] == "summary":  # the next summary request quotes it as the prior notes
                    self.db.sessions.patch_run(sid, summary=data["summary"],
                                      summary_notes=s["run"].get("notes", ""))  # what apply_summary framed it with
                self.bus.emit(sid, "compaction", data)
            await self.db.for_session(s["id"]).awrite(compact)
        return self.db.sessions.get_session(sid)

    async def _trim(self, s: dict, context: list, cpt: float, outcomes: dict | None = None) -> list:
        """The free rule tier ahead of elide and summary (compaction.trim); the `trim` event goes out before any summary
        request. The context itself is stored with the elide or summary result."""
        sid = s["id"]
        keep_chars = int(self.cfg.keep_recent * self.cfg.models[s["model"]].context_tokens * cpt)
        if outcomes is None:
            outcomes = self._tool_outcomes(sid, context)
        context, saved = compaction.trim(context, self.cfg.trim, keep_chars, outcomes)
        if saved > 0:
            await self.db.for_session(sid).awrite(lambda: self.bus.emit(sid, "compaction", {
                "tier": "trim", "tokens_saved": int(saved / cpt), "characters_saved": saved}))
        return context

    def _tool_outcomes(self, sid: str, context: list) -> dict[int, dict]:
        """Index of each tool result in `context` -> its tool_result event data (compaction.own_outcomes). Masking and
        trim keep the indexes."""
        seqs = {c["turn"]: c["event_seq"] for c in self.db.sessions.checkpoints(sid, hidden=None)}
        return compaction.own_outcomes(context, self.db.sessions.events(sid), seqs)

    def _mask_used_results(self, s: dict, outcomes: dict[int, dict]) -> tuple[list, dict, int]:
        """Replace this session's used, oversized tool results with receipts (see compaction.mask_used_results).
        `outcomes` is _tool_outcomes for the session's context."""
        full_outputs = {}
        for i, outcome in outcomes.items():
            artifact_id = outcome.get("artifact_id")
            if artifact_id and not (s["context"][i].get("content") or "").startswith(compaction.RECEIPT_PREFIX):
                recovered = self.db.sessions.full_artifact(s["id"], artifact_id)
                if recovered is not None:
                    full_outputs[i] = recovered
        return compaction.mask_used_results(s["context"], outcomes, self.cfg.mask_min_chars, full_outputs)

    async def _summarize_context(self, s: dict, context: list, split: tuple[int, int], data: dict, before: int,
                                 cpt: float, overhead: int, chars: float) -> list:
        """Replace the oldest messages with a model-written summary; `data` gets the compaction details. `chars`: what
        the window holds."""
        sid = s["id"]
        model = self.cfg.models[s["model"]]
        n = model.context_tokens
        start, end = split
        # Persisted, so a client that opens the session mid-summary still shows it.
        await self.bus.aemit(sid, "compaction_started", {"messages": end - start, "tokens_before": before,
                                                  "context_tokens": n})
        request = compaction.summary_request(context, start, end, max_chars=int(0.45 * chars),
                                             known=s["run"].get("summary", ""), notes=s["run"].get("notes", ""),
                                             known_notes=s["run"].get("summary_notes", ""))
        written = {"tokens": 0, "last": 0.0}

        async def writing(kind: str, text: str) -> None:
            written["tokens"] += 1  # one streamed chunk is about one token
            now = time.monotonic()
            if now - written["last"] >= 0.5:
                written["last"] = now
                self.bus.ephemeral(sid, "compacting", {"phase": "writing", "tokens": written["tokens"],
                                                       "max_tokens": 4096})

        reading = self._progress_reporter(sid, "compacting", {"phase": "reading"})
        try:
            summary = await self._model_call(sid, model, request, None, writing, max_tokens=4096,
                                             extra={"chat_template_kwargs": {"enable_thinking": False}},
                                             on_progress=reading)
        except llm.LLMError as e:
            await self.bus.aemit(sid, "error", {"message": f"compaction summary failed: {e}"})
            return context
        totals = self._add_totals(self.db.sessions.get_session(sid)["totals"], summary, turn=False)
        self.db.sessions.update_session(sid, totals=totals)
        data.update(prompt_tokens=summary.prompt_tokens, completion_tokens=summary.completion_tokens,
                    totals=totals)
        if summary.content.strip():
            whole, context = context, compaction.apply_summary(
                context, start, end, summary.content, notes=s["run"].get("notes", ""),
                limit=authorship.limit_chars(n), known=self.log_senders(s))
            after = compaction.estimate_tokens(context, cpt) + overhead
            data.update(tier="summary", tokens_after=after, summarized_messages=end - start,
                        summary=summary.content, **self._left_out(whole, context))
        return context

    def _quote_check(self, s: dict, run: dict, answer: str) -> list[str]:
        """Quotes in a final answer that nothing the agent read contains. The agent gets one chance per run to fix
        them (returns them and marks `run`); after that the answer is accepted and _end_run flags what's left."""
        if run.get("quote_check") or not self.cfg.web.quote_check:
            return []
        quotes = grounding.ungrounded_quotes(answer, grounding.session_sources(s["context"], self.db.sessions.events(s["id"])))
        if quotes:
            run["quote_check"] = 1
        return quotes

    # run end
    async def _take_pending_cancel(self, sid: str, cancelled: bool = False) -> bool:
        """If the user cancelled, finalize as cancelled and skip any failure path. False if not pending.
        `cancelled`: the run's task was cancelled, by anyone (daemon shutdown too); a final status that already
        committed still gets its _end_run then."""
        if sid not in self.user_cancelled:
            s = self.db.sessions.get_session(sid)
            if not cancelled or sid not in self._unended or not s or s["status"] in ACTIVE:
                return False
            await self._end_run(sid)
            return True
        s = self.db.sessions.get_session(sid)
        if s["status"] in ("cancelled", "done"):
            if sid not in self._unended:
                return False
            # The final status committed, but the cancel came before the run ended: end it as it stands.
            await self._end_run(sid)
            return True
        # One unit: a second cancel (daemon shutdown) during the cancelled status write must not skip the run's end.
        await finish_then_cancel(self._record_cancel_and_end(sid))
        return True

    async def _record_cancel_and_end(self, sid: str) -> None:
        await self._record_cancel(sid)
        await self._end_run(sid)

    async def cancel_idle(self, sid: str) -> None:
        """Cancel an active session that no run works on, and end it as a run's cancel would."""
        self._unended.add(sid)
        if self._has_run(sid):      # else it left nothing
            self._note_recovered(sid)
        try:
            try:
                await finish_then_cancel(self._record_cancel_and_end(sid))
            finally:
                await self._stop_cli_first(sid)     # whatever failed before
        finally:
            self.scheduler.release(sid)
            self.admitted.pop(sid, None)
            self.user_cancelled.discard(sid)
            self._unended.discard(sid)

    def _has_run(self, sid: str) -> bool:
        """Whether any run of the session may have begun, this one or one before it: a message's queued run looks like a
        new session's, though the run before may have left a CLI that could not be stopped."""
        s = self.db.sessions.get_session(sid)
        return (s is None or s["status"] != "queued" or bool(s["run"].get(HOLDS_PLACE))
                or any(e["type"] == "status" and e["data"].get("status") == "running" for e in self.db.sessions.events(sid)))

    async def not_ended(self, theirs: Callable[[dict], bool],
                        row: Callable[[str], dict | None] | None = None) -> list[str]:
        """Of the sessions for which `theirs` is true, those whose hosted CLI may still run, or whose sandbox could not
        be stopped and can't be removed now either. For sessions whose access has ended: no run needs the sandbox. `row`
        gives a session's row, where the store's own isn't to be asked."""
        def mine(sid: str) -> bool:
            # An erased session has no row any more, but the stop of its CLI knows whose it was.
            s = (row or self.db.sessions.get_session)(sid) or next((stop.whose for stop in self._cli_stops.get(sid, [])), None)
            return s is not None and theirs(s)

        def stays(sandbox) -> bool:
            return bool(getattr(sandbox, "stop_failed", False) or getattr(sandbox, "staying", None))
        left = {sid for sid in self.clis_not_ended() if mine(sid)}
        for sid, sandbox in list(self._sandboxes.items()):
            if stays(sandbox) and mine(sid):
                await sandbox.remove()
                if stays(sandbox):
                    left.add(sid)
        return sorted(left)

    async def end_pending_run(self, sid: str) -> None:
        """At daemon start: end a run whose final status committed but whose _end_run never finished."""
        self._note_recovered(sid)
        try:
            await self._end_run(sid)
        finally:
            await self._stop_cli_first(sid)     # whatever failed before

    async def _close_unresolved(self, sid: str, not_run: str, while_running: str = "") -> None:
        """Give each tool call the run ends without a result one, so the next run's context answers every call. In one
        write, which closes the App's running call too: an answer of the App comes before it and the agent gets it, or
        after it and is refused (#1363, #1380)."""
        def close() -> None:
            s = self.db.sessions.get_session(sid)
            executing = (s["run"].get("executing") or {}).get("id")
            for call in unresolved_calls(s["context"]):
                name, text = call["function"].get("name", ""), not_run
                if while_running and call["id"] == executing:
                    text, executing = while_running, None  # a later call with this id did not start
                    if self._put_app_answer(sid, call, name) is not None:
                        continue
                self._put_result(sid, call, name, text, ok=False)
        await self.db.for_session(sid).awrite(close)

    async def _record_cancel(self, sid: str) -> None:
        await self._close_unresolved(sid, "Not run: the user cancelled the task.",
                                     "Cancelled by the user while running.")
        await self.aset_status(sid, "cancelled", stop_reason="cancelled")  # and cancels its pending approvals

    async def _end_run(self, sid: str) -> None:
        """Runs to the end even if the run is cancelled meanwhile (the cancel is raised after), so a run that
        reached a final status always gets its run_finished, branch save and transcript."""
        self._unended.discard(sid)
        try:
            with telemetry.span("run_end"):
                await finish_then_cancel(self._end_run_inner(sid))
        finally:
            self._recovered_runs.discard(sid)   # a later run in this process is not a recovered one

    async def _stop_earlier_run(self, s: dict) -> None:
        """A recovered run ends before it came to stop what an earlier process of the server left running: tell the
        runner to stop the session's commands (it hears it when it is back, too), and have `_stop_cli` remove the
        containers of a hosted CLI. The end of the run stops a sandbox here itself (`mark_recovered`)."""
        sid = s["id"]
        if sid not in self._unswept_runs:
            return
        self._unswept_runs.discard(sid)
        if s["target"] != "tower":
            try:
                await self.sandbox(s).restart()
            except Exception:  # noqa: BLE001 - no such runner any more: the session ends all the same
                log.warning("session %s: could not stop its commands on %s", sid, s["target"], exc_info=True)
        backend = s.get("backend", "local")
        if backend != "local":
            self._left_over_clis[sid] = LeftOverCli(sid, backend, self._login_key(s))

    async def _end_run_inner(self, sid: str) -> None:
        await self._join_checkpoint(sid)
        s = self.db.sessions.get_session(sid)
        if s is None:  # erased: nothing of it may be written again
            self._unswept_runs.discard(sid)
            return
        await self._stop_earlier_run(s)
        if s["run"].get(END_PENDING) != RUN_FINISHED:  # else a restart after its run_finished: just the rest
            s = await self._run_finished(sid)
        if s.get("backend", "local") == "local":
            if sid in self._sandboxes or sid in self._recovered_runs or s["run"].get(HOLDS_PLACE):     # else it never ran
                await asyncio.shield(self.sandbox(s).stop())
        else:
            await asyncio.shield(self._stop_cli(sid))
            if sid in self._sandboxes:  # split mode: its shell and file tools ran there, maybe still running
                await asyncio.shield(self._sandboxes[sid].stop())
            elif sid in self._recovered_runs and s["target"] == "tower" and self.split_mode(s):
                # recovered split mode: an earlier process may have left a container that no object here knows of
                await asyncio.shield(self.sandbox(s).stop())
            held = self._held_slots.get(sid)
            if held is not None:        # nothing of the run uses the backend any more, and the save may wait for room
                await held.give_up()
            await self._release_cli_turn(sid)
        if s["target"] != "tower":
            self.scheduler.release(sid)     # nothing of the run needs the GPU any more, and the Mac may fall asleep now
        await asyncio.shield(self.save_branch(sid))
        if s.get("kind") == TOOLS_ONLY:
            await asyncio.to_thread(self._clear_tools_only_workspace, s)
        elif s.get("backend", "local") != "local":    # hosted runs are checkpointed once per run (Fork only)
            await asyncio.shield(self._checkpoint(sid, only_if_changed=True))
        self.write_transcript(sid)

        def ended() -> None:
            current = self.db.sessions.get_session(sid)
            if current and END_PENDING in current["run"]:
                self.db.sessions.unset_run(sid, END_PENDING)
        await self.db.for_session(sid).awrite(ended)

    def _clear_tools_only_workspace(self, s: dict) -> None:
        """An App-tools-only session's working directory is a throwaway the hosted CLI needed; it goes when the run
        ends (and is made again, empty, if the App sends another message). Another folder that the record names stays."""
        from . import storage
        from .maintenance import remove_tree
        path = Path(s["workspace"])
        try:
            storage.require_own_workspace(path, storage.session_dirs(self.cfg, s)["workspaces"], s["id"])
        except storage.ContainmentError as e:
            log.warning("not removing the working directory of %s: %s", s["id"], storage.readable(str(e)))
            return
        remove_tree(path)

    async def _run_finished(self, sid: str) -> dict:
        self._emit_turn_metrics(sid, final=True)
        s = self.db.sessions.get_session(sid)
        assert s is not None  # `_end_run_inner` looked
        extra, fields, quotes = {}, {}, []
        # A scheduled job's own run: the answer's last STATUS line decides how loudly to notify (jobs.py).
        if s.get("job_id") and SCHEDULED_RUN not in s["run"]:
            from .job_results import parse_status
            job_status, reason = parse_status(s["answer"]) if s["status"] == "done" else ("", "")
            fields["job_status"] = job_status
            extra = {"job_id": s["job_id"], "job_status": job_status, "job_reason": reason}
        if s["status"] == "done" and s["answer"] and self.cfg.web.quote_check:
            quotes = grounding.ungrounded_quotes(s["answer"],
                                                 grounding.session_sources(s["context"], self.db.sessions.events(sid)))
            if quotes:
                extra["ungrounded_quotes"] = quotes

        def run_finished() -> dict:  # one commit, so nobody sees the job status without its run_finished
            if fields:
                self.db.sessions.update_session(sid, **fields)
            if quotes:
                self.db.sessions.patch_run(sid, ungrounded_quotes=quotes)
                self.bus.emit(sid, "ungrounded_quotes", {"quotes": quotes})
            final = self.db.sessions.get_session(sid)
            run = {k: v for k, v in final["run"].items() if k not in (END_PENDING, TARGET_REQUEST, SCHEDULED_RUN, FINISH_ANSWER)}
            if FINISH_ANSWER in final["run"]:       # the run ended another way, so this answer was never given
                self.db.sessions.update_session(sid, run={k: v for k, v in final["run"].items() if k != FINISH_ANSWER})
            self.db.sessions.patch_run(sid, **{END_PENDING: RUN_FINISHED})
            self.bus.emit(sid, "run_finished", {"status": final["status"], "stop_reason": final["stop_reason"],
                                                "answer": final["answer"], "run": run, **extra})
            return final
        return await self.db.for_session(sid).awrite(run_finished)

    def write_transcript(self, sid: str) -> None:
        try:
            from .transcript import write_transcript
            from . import storage
            s = self.db.sessions.get_session(sid)
            if s is None:  # erased meanwhile
                return
            dest = storage.session_dirs(self.cfg, s)["transcripts"]
            dest.mkdir(parents=True, exist_ok=True)
            write_transcript(self.db, dest, sid)
        except OSError:
            log.exception("could not write transcript for %s", sid)

    def _project_to_save(self, s: dict):
        """The project of a session whose branch can be saved, else None."""
        project = self.project_for(s)
        return project if project and project.repo and s["base_commit"] and not s["workspace_removed"] else None

    async def settle_save(self, sid: str) -> bool:
        """Before anything else is asked of the session's Mac: get the answer to a save that it slept through. Until then
        the save may still be at work there, and the Server doesn't know which commit it saved. False while it is owed."""
        def owed_by() -> str:
            s = self.db.sessions.get_session(sid)
            if not s or (s["run"].get(TARGET_REQUEST) or {}).get("op") != "save_branch" or self._project_to_save(s) is None:
                return ""
            return s["target"]
        if (target := owed_by()) and self.hub.online(target):
            await self.save_branch(sid)
        return not owed_by()

    async def settle_clone(self, sid: str) -> bool:
        """As `settle_save`, for a first clone: until the answer is there, it may still come, and nobody would remove it."""
        def owed_by() -> str:
            s = self.db.sessions.get_session(sid)
            if not s or (s["run"].get(TARGET_REQUEST) or {}).get("op") != "prepare" or s["workspace_removed"]:
                return ""
            return s["target"]
        if (target := owed_by()) and self.hub.online(target):
            await self.settle(sid)
        return not owed_by()

    async def settle(self, sid: str) -> None:
        """The session's Mac is back and no run of the session is there to ask: record the answer to the save or the first
        clone that it slept through. The Mac remembers an answer only for a while."""
        try:
            s = self.db.sessions.get_session(sid)
            op = (s["run"].get(TARGET_REQUEST) or {}).get("op") if s else None
            if not s or op not in ("prepare", "save_branch"):   # a fetch is the next run's: nobody needs it before
                return
            try:
                if op == "prepare":
                    await self._while_online(s["target"], self._setup_repo(s, anew=False))
                else:
                    await self.settle_save(sid)
            except (RunnerError, RunnerOffline) as e:       # the next run asks
                log.info("session %s: its clone was not finished on the %s: %s", sid, s["target"], getattr(e, "kind", "offline"))
            self.write_transcript(sid)
        except Exception:  # noqa: BLE001 - whatever it is, a message that waits for this must go on
            log.exception("session %s: could not take what its Mac answered late", sid)

    async def save_branch(self, sid: str) -> None:
        """Commit leftovers on the session branch and copy it to a local source repo. A Mac that is offline, or falls
        asleep meanwhile, isn't waited for: the branch is saved when it is back (`settle`)."""
        s = self.db.sessions.get_session(sid)
        project = self._project_to_save(s) if s else None
        if not s or project is None:
            return
        ws, last_saved = Path(s["workspace"]), projects.saved_head(self.db.sessions.events(sid))

        async def work() -> dict:
            waits = iter(projects.ROOM_WAITS)   # for all steps together, and no thread waits
            saved = await _when_there_is_room(waits, projects.save_work, ws,
                                              f"Uncommitted work at the end of a run (session {sid})")
            published = await when_repository_is_free(
                projects.publish_local, project, ws, s["branch"], last_saved=last_saved, wait=projects.REPOSITORY_WAIT,
                thread=functools.partial(_when_there_is_room, waits))
            head = await _when_there_is_room(waits, projects.head, ws)
            return {**saved, "published": bool(published), "head": head[:12], "saved": published[:12],
                    **await asyncio.to_thread(projects.saved_commits, ws, s["base_commit"])}

        try:
            if s["target"] != "tower":
                if (s["run"].get(TARGET_REQUEST) or {"op": "save_branch"})["op"] != "save_branch":
                    return  # cancelled in its setup, which the Mac may still be at: the run did nothing to save
                info = await self._while_online(s["target"], self._asked_once(s, "save_branch", lambda now: self.hub.call(
                    s["target"], "save_branch", {
                        "session": sid, **remote_source(self.db, s, project), "branch": s["branch"],
                        "base_commit": s["base_commit"], "saved": last_saved}, timeout=300, **_request_id(now))))
            else:
                info = await work()
        except RunnerOffline:
            def not_saved_yet() -> None:
                owed = ((self.db.sessions.get_session(sid) or s)["run"].get(TARGET_REQUEST)
                        or {"id": uuid.uuid4().hex[:12], "op": "save_branch"})     # not even asked for
                if owed.get("said"):    # once for one save, however often the Mac wakes and sleeps again
                    return
                self.db.sessions.patch_run(sid, **{TARGET_REQUEST: {**owed, "said": True}})
                self.bus.emit(sid, "error", {"message": f"the {s['target']} is offline, so the branch "
                                                        "wasn't saved yet; review saves it when it's back"})
            await self.db.for_session(sid).awrite(not_saved_yet)
            return
        except (projects.GitError, RunnerError, subprocess.TimeoutExpired) as e:
            said = projects.tell(f"the branch of {sid} was not saved", e, project.repo)
            await self.bus.aemit(sid, "error", {"message": f"could not save the session branch: {said}"})
            return
        not_saved = projects.without_login(info.pop("not_saved", ""), project.repo)
        if not_saved:
            await self.bus.aemit(sid, "error", {
                "message": f"the session branch was saved without some files: {not_saved}"})
        unlisted = info.pop("commits_error", "")
        if unlisted:
            await self.bus.aemit(sid, "error", {"message": f"the session branch was saved, but {unlisted}"})

        def branch_saved() -> None:
            reviewed = next((e["data"] for e in reversed(self.db.sessions.events(sid)) if e["type"] == "review"), None)
            if s["review"] and reviewed and reviewed.get("head") != info["head"]:
                self.db.sessions.update_session(sid, review="", review_detail="")  # new work since the last review action
            if s["target"] != "tower":
                self.db.sessions.unset_run(sid, TARGET_REQUEST)
            self.bus.emit(sid, "branch_saved", {"branch": s["branch"], **info})
        await self.db.for_session(sid).awrite(branch_saved)
