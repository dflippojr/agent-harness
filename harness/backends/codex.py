"""Codex (`codex app-server --stdio`, JSON-RPC v2): the adapter (#991).

`CodexSession` is the transport: one long-lived app-server process, its requests and the active turn.
`CodexTranslator` turns its notifications and requests into neutral events.

Notes on the protocol are in docs/phase8a-design.md ("Codex CLI", "Harness tools over MCP"). The messages a session
turns into events:

- `thread/started`: the thread id, kept for `thread/resume`;
- `item/agentMessage/delta`, `item/reasoning/summaryTextDelta`, `item/reasoning/textDelta`: streamed text;
- `item/started` and `item/completed`: a command, file change or MCP tool call and its outcome, and the agent's
  message;
- `item/commandExecution/requestApproval`, `item/fileChange/requestApproval` and `mcpServer/elicitation/request`:
  Codex asks before a tool call. An elicitation names no call: it is matched to the newest unasked MCP call in
  progress with the same server and arguments. The card shows every field that changes what is approved, and a request
  with something a card cannot show is declined (`COMMAND_FIELDS`, `FILE_FIELDS`, `ELICITATION_FIELDS`);
- `item/permissions/requestApproval`: Codex asks for more access for the turn or the session, which is declined;
- `thread/tokenUsage/updated` (kept for the result), `account/rateLimits/updated`, `turn/completed`;
- `error`: with `willRetry: true` Codex lost the connection to its provider and tries again by itself
  (`Reconnecting`). Any other one ends the run.

Codex says what its sub-agents do on the same connection, each with the `threadId` of its own thread. The run is the main
thread's (`CodexTranslator.of_a_sub_agent`): of a sub-agent only the tool calls and the approval requests become events.
A usage report names no thread, because the limits are the account's.

Responses to the harness's own requests carry no method and are the transport's business.
"""

from __future__ import annotations

import json
import os
import posixpath
import re

from .. import cli_domains
from ..cli_backends import (HARDENING, INNER_SANDBOX_SECCOMP, WORKSPACE, CliBackendError, JsonlProcess,
                            container_limits, provider_run, split_note, workspace_args)
from ..mcp_server import TOKEN_ENV, codex_mcp_overrides
from ..policy import MCP_SERVER, canonical_args
from ..policy_paths import relative
from .card_text import CODEX_MESSAGE, CODEX_REASON, as_json, field, path_field, quoted, statement, tool_card, with_direction
from .events import Reconnected, Reconnecting
from .events import (Assistant, Delta, Error, Event, PermissionRequest, RateLimits, Result, Session, ToolCall,
                     ToolResult, epoch, obj, text_of)

# Thread items an App-tools-only Codex session may produce. Anything else means a built-in tool ran: the run stops.
# Split mode (#427) turns off the same tools, except the plan tool, which touches no environment.
CODEX_TOOLS_ONLY_ITEMS = ("userMessage", "hookPrompt", "agentMessage", "plan", "reasoning", "contextCompaction",
                          "mcpToolCall")
# Answers Codex takes for an MCP tool call approval (an MCP elicitation), as opposed to command and file approvals.
ELICITATION = "mcpServer/elicitation/request"
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_APPROVAL = "item/fileChange/requestApproval"
PERMISSIONS_APPROVAL = "item/permissions/requestApproval"
APPROVALS = (COMMAND_APPROVAL, FILE_APPROVAL, ELICITATION, PERMISSIONS_APPROVAL)
# Every field of an approval request in the pinned Codex's schema (`codex app-server generate-json-schema`), and what is
# done with it. "shown": it changes what is approved, so it is on the card and compared, or it decides whether the
# request can be asked at all. "declined": a request that sets it is refused, for the reason that follows. "harmless": it changes
# nothing that is approved, for the reason that follows. A request with a field that is not here is refused too.
SHOWN = "shown"
DECLINED = "declined: "
EXTRA_PERMISSIONS = "extra permissions cannot be approved here"
_NAMES = "harmless: names the request, its item or its turn"
_TIME = "harmless: when it was asked"
_OFFER = "harmless: offers more than this one approval, and the answer is only ever accept or decline"
_TOOL_TEXT = "harmless: describes the tool, whose name and arguments are shown"
_OTHER_MODE = "harmless: for a mode that is declined"
COMMAND_FIELDS = {
    "command": SHOWN, "cwd": SHOWN, "environmentId": SHOWN, "networkApprovalContext": SHOWN, "kind": SHOWN,
    "reason": SHOWN, "additionalPermissions": DECLINED + EXTRA_PERMISSIONS,
    "itemId": _NAMES, "approvalId": _NAMES, "threadId": _NAMES, "turnId": _NAMES, "startedAtMs": _TIME,
    "commandActions": "harmless: Codex's own reading of the command, which is shown as it is",
    "availableDecisions": _OFFER, "proposedExecpolicyAmendment": _OFFER, "proposedNetworkPolicyAmendments": _OFFER,
}
FILE_FIELDS = {"grantRoot": SHOWN, "reason": SHOWN, "itemId": _NAMES, "threadId": _NAMES, "turnId": _NAMES,
               "startedAtMs": _TIME}
ELICITATION_FIELDS = {
    "serverName": SHOWN, "_meta": SHOWN, "mode": SHOWN, "message": SHOWN, "threadId": _NAMES, "turnId": _NAMES,
    "requestedSchema": "harmless: a form to fill in, and the answer sends no content",
    "url": _OTHER_MODE, "elicitationId": _OTHER_MODE, "title": _OTHER_MODE, "description": _OTHER_MODE,
    "challenge": _OTHER_MODE,
}
# The schema leaves an MCP tool call's `_meta` open: its keys are in Codex's protocol/src/mcp_approval_meta.rs.
META_FIELDS = {
    "codex_approval_kind": SHOWN, "tool_params": SHOWN, "persist": _OFFER, "tool_params_display": _TOOL_TEXT,
    "tool_name": _TOOL_TEXT, "tool_title": _TOOL_TEXT, "tool_description": _TOOL_TEXT, "source": _TOOL_TEXT,
    "connector_id": _TOOL_TEXT, "connector_name": _TOOL_TEXT, "connector_description": _TOOL_TEXT,
}
NETWORK_PROTOCOLS = {"http", "https", "socks5Tcp", "socks5Udp"}
# Fields that are text when they have a value.
TEXT_FIELDS = ("command", "cwd", "environmentId", "reason", "grantRoot", "itemId", "approvalId", "message")
# The kinds of file change, and the label of their text on a card.
CHANGE_TEXTS = {"add": "Content", "delete": "Content", "update": "Diff"}
PLAIN_HOST = re.compile(r"[A-Za-z0-9._:-]+")  # a name or an address: nothing that reads like more than a host
# They reorder the text around them, so what is read is not what runs. A command is also shown outside its card.
DIRECTION = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
# What Codex 0.154.0 writes where the command of an item leaves something out (`redact_secrets`, its only mark, in
# codex-rs/secrets/src/sanitizer.rs). An item's command is a text to read; a request's own command is the exact one. An
# item's folder, file changes and MCP arguments are not changed.
LEFT_OUT = "[REDACTED_SECRET]"
DELTAS = {"item/agentMessage/delta": "content", "item/reasoning/summaryTextDelta": "reasoning",
          "item/reasoning/textDelta": "reasoning"}
MODEL_ITEMS = ("agentMessage", "reasoning")  # the items whose text those stream
OWN_ITEMS = ("userMessage", "hookPrompt", "contextCompaction")  # the items that Codex starts without the model
# The calls of a script that the model wrote (Codex's code mode): `submit_nested_tool` in its tools/code_mode/mod.rs
# names each one this and a UUID. Any other call has the provider's name for it.
SCRIPT_CALL = "exec-"
# The item id of a network request, a format internal to Codex (`approval_id_for_key` in its network_approval.rs, then
# a UUID; the same in 0.154.0 and 0.166.0). Only the environment id, matched greedily, can hold a "#".
NETWORK_ITEM = re.compile(r"network#.*#([^#]+)#([^#]+)#([1-9][0-9]{0,4})#[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                          re.DOTALL)
NETWORK_ITEM_PROTOCOLS = {"socks5-tcp": "socks5Tcp", "socks5-udp": "socks5Udp"}  # the others are spelled the same
LIMIT_MARKERS = ("ratelimit", "rate_limit", "usage limit")
NO_FULL_WINDOW_SECONDS = 3600.0  # the longest wait at a reached limit when no window in the report is full


def rate_window(slot: str, value: dict) -> tuple[int, str, dict]:
    minutes = int(value.get("windowDurationMins") or 0)
    if minutes == 300:
        name = "five_hour"
    elif minutes == 10080:
        name = "seven_day"
    else:
        name = f"{minutes}_minute" if minutes else slot
    window: dict = {"utilization": float(value["usedPercent"]) / 100}
    if value.get("resetsAt") is not None:
        window["resetsAt"] = value["resetsAt"]
    return minutes, name, window


def rate_windows(snapshot: dict) -> list[tuple[int, str, dict]]:
    """The usage windows a report names (`rate_window`): none, one or two."""
    return [rate_window(slot, value) for slot in ("primary", "secondary")
            if isinstance(value := snapshot.get(slot), dict) and value.get("usedPercent") is not None]


def limit_end(snapshot: dict) -> tuple[float, float]:
    """When a reached limit is over, and the length of its window in seconds: of the windows that are full, the one that
    ends last. A spending limit (`individualLimit`) counts as one when `spendControlReached` says so. Without that it
    counts when nothing is left of it, except beside a full window with the type `rate_limit_reached`: then that window
    is what stopped the turn. The type doesn't say which window it is.

    With no full window (the credits are gone, or a share was rounded down) nothing says what has to end. Then it is the
    soonest end that is named, and no later than NO_FULL_WINDOW_SECONDS from now: too soon costs one more start of the
    CLI, too late would outlast the limit. (0, 0) when no time is named."""
    windows = [(epoch(window.get("resetsAt")), minutes * 60.0, window["utilization"] >= 1)
               for minutes, _, window in rate_windows(snapshot)]
    full = [(at, length) for at, length, is_full in windows if is_full]
    spending = obj(snapshot, "individualLimit")
    left = spending.get("remainingPercent")
    spent = isinstance(left, (int, float)) and left <= 0 and not (
        full and snapshot.get("rateLimitReachedType") == "rate_limit_reached")
    if spending and (snapshot.get("spendControlReached") or spent):
        full.append((epoch(spending.get("resetsAt")), 0.0))
    if full:
        return max(full)
    named = [at for at, _, _ in windows if at]
    return (min(named), NO_FULL_WINDOW_SECONDS) if named else (0.0, 0.0)


def rate_limits(snapshot: dict) -> dict:
    """App-server's percent windows in the shared 0..1 shape, as the usage display shows them: the longest window decides
    `utilization` and `resetsAt`, and a reached limit (or spend control) makes the status `rejected`. When a reached
    limit ends is `limit_end`'s business."""
    windows: dict[str, dict] = {}
    ranked: list[tuple[int, str, float, float]] = []
    for minutes, name, window in rate_windows(snapshot):
        windows[name] = window
        ranked.append((minutes, name, window["utilization"], float(window.get("resetsAt") or 0)))
    longest = max(ranked, default=(0, "", 0.0, 0.0))
    reached = snapshot.get("rateLimitReachedType") or ("spend_control" if snapshot.get("spendControlReached") else "")
    result = {**snapshot, "status": "rejected" if reached else "allowed", "unifiedWindows": windows}
    if longest[1]:
        result.update({"rateLimitType": longest[1], "utilization": longest[2], "resetsAt": longest[3]})
    return result


def changes_of(item: dict) -> list:
    changes = item.get("changes")
    return changes if isinstance(changes, list) else []


def _workspace_path(raw: str) -> str:
    """As Codex wrote it: a backslash is part of a name in its container, and the policy decides on this path."""
    return raw if raw.startswith("/") else "/workspace/" + raw


def file_args(item: dict) -> dict:
    """A fileChange item as apply_patch arguments: the paths under /workspace, what it does to each file, and the
    diffs. The paths are what the policy decides on, so a moved file's new path is one of them. The diff of an added
    and of a deleted file are both the file's text. `diff_lines` says how many lines of `patch` belong to a change."""
    paths, patches, kinds = [], [], []
    for change in changes_of(item):
        if not isinstance(change, dict):
            change = {}  # named without a kind, not left out
        diff, kind = str(change.get("diff") or ""), obj(change, "kind")
        paths += [_workspace_path(str(raw)) for raw in (change.get("path"), kind.get("move_path")) if raw]
        if diff:
            patches.append(diff)
        moved = {"move_path": str(kind["move_path"])} if kind.get("move_path") else {}
        kinds.append({"path": str(change.get("path") or ""), "kind": str(kind.get("type") or ""), **moved,
                      "diff_lines": len(diff.split("\n")) if diff else 0})
    return {"file_paths": paths, "changes": kinds, "patch": "\n".join(patches)}


def mcp_tool(item: dict) -> tuple[str, dict]:
    """An mcpToolCall item as the name the policy decides (mcp__<server>__<tool>, as Claude Code names it) and its
    arguments."""
    return f"mcp__{item.get('server') or ''}__{item.get('tool') or ''}", obj(item, "arguments")


def network_target(context: object) -> dict:
    """A networkApprovalContext as the arguments `host`, `protocol` and `port`, each only when Codex gave a usable
    one: the values are kept exactly (two targets never become equal), and nothing is guessed. Codex 0.154.0 sends no
    port here (`_port_of_item`); a target that lacks a part is incomplete (policy.reusable_decision)."""
    context = context if isinstance(context, dict) else {}
    target = {key: context[key] for key in ("host", "protocol") if isinstance(context.get(key), str) and context[key]}
    port = context.get("port")
    if type(port) is int and 0 < port < 65536:  # not a bool
        target["port"] = port
    return target


def _port_of_item(item_id: str, target: dict) -> int | None:
    """The port of a network request, read from its item id when its context leaves it out. None when the id is not in
    that format or is about another host (which it has in lower case) or protocol."""
    match = NETWORK_ITEM.fullmatch(item_id)
    if match is None or match[2].lower() != str(target.get("host")).lower():
        return None
    port = int(match[3])
    same = NETWORK_ITEM_PROTOCOLS.get(match[1], match[1]) == target.get("protocol")
    return port if same and port < 65536 else None


def _target_text(args: dict) -> str:
    """The target of a network request on its card. A host or protocol that could read like more than one is in quotes."""
    host, protocol, port = args.get("host") or "", args.get("protocol") or "", args.get("port")
    if not host:
        name = "host unknown"
    elif not PLAIN_HOST.fullmatch(host):
        name = json.dumps(host, ensure_ascii=False)
    else:
        name = f"[{host}]" if ":" in host and port else host
    shown = protocol if protocol in NETWORK_PROTOCOLS else json.dumps(protocol, ensure_ascii=False)
    port_text = f":{port}" if host and port else f", port {port or 'unknown'}"
    return f"{name}{port_text} ({shown if protocol else 'protocol unknown'})"


def _network_rest(context: object, args: dict) -> object:
    """What a networkApprovalContext holds beside the target in the arguments, None for nothing."""
    if not isinstance(context, dict):
        return context
    return {key: value for key, value in context.items()
            if value is not None and not (key in ("host", "protocol", "port") and args.get(key) == value
                                          and type(args[key]) is type(value))} or None


def _unshown_field(params: dict, fields: dict[str, str]) -> str:
    """Why a request can't be put to a person for one of its fields ("" when it can). A field without a value asks for
    nothing."""
    for key, value in params.items():
        if value is None:
            continue
        if key not in fields:
            return f"unknown field of the request: {repr(key)[:80]}"
        if fields[key].startswith(DECLINED):
            return fields[key].removeprefix(DECLINED)
        if key in TEXT_FIELDS and not isinstance(value, str):
            return f"the field {key!r} is not text"
    return ""


def _undecidable_command(params: dict, item: dict) -> str:
    """Why a command approval request can't be put to a person ("" when it can): a card would show it as something
    else, or not all of it. `kind` is absent from an older Codex, and `command` is the only one a card can show."""
    kind = params.get("kind")
    if kind == "writeStdin":
        return "input to a running terminal cannot be approved here"
    if kind is not None and kind != "command":
        return f"unknown kind of command request: {repr(kind)[:80]}"
    why = _unshown_field(params, COMMAND_FIELDS)
    if why:
        return why
    command = _command_of(params, item)
    if not command.strip() and not params.get("networkApprovalContext"):
        return "the request names no command, and neither does its item"
    if params.get("command") is None and LEFT_OUT in command:
        return "the request names no command, and its item shows only a part of it"
    if DIRECTION.search(command):
        return "the command holds characters that change the direction it is read in"
    return ""


def _command_of(params: dict, item: dict) -> str:
    return str((item if params.get("command") is None else params).get("command") or "")


def _undecidable_change(params: dict, item: dict) -> str:
    """The same for a file change, whose files are in its item. One that names no file says nothing to decide on."""
    why = _unshown_field(params, FILE_FIELDS)
    if why:
        return why
    if params.get("grantRoot") == "" or not (changes_of(item) or params.get("grantRoot")):
        return "the file change names no file"
    if not all(_can_show(change) for change in changes_of(item)):
        return "the file change holds an entry that cannot be shown"
    return ""


def _can_show(change: object) -> bool:
    if not isinstance(change, dict) or not set(change) <= {"path", "kind", "diff"}:
        return False
    kind = obj(change, "kind")
    return (isinstance(change.get("path"), str) and change["path"] != "" and isinstance(change.get("diff"), str)
            and set(kind) <= {"type", "move_path"} and isinstance(kind.get("type"), str) and kind["type"] in CHANGE_TEXTS
            and isinstance(kind.get("move_path"), (str, type(None))) and kind.get("move_path") != "")


def _reason_field(params: dict) -> list[str]:
    """The reason goes last on a card: it is text the model may have written, of any length."""
    return [field(CODEX_REASON, params["reason"])] if params.get("reason") else []


def call_card(tool: str, args: dict) -> str:
    """A call as its approval card shows it, from its arguments alone: everything the card says about the call is
    compared, and a stored approval's card can be made again."""
    if tool == "exec_command":
        return with_direction(_command_card(args))
    return with_direction(_file_card(args) if tool == "apply_patch" else tool_card(tool, args))


def _command_card(args: dict) -> str:
    fields, network, from_item = [], args.get("network"), args.get("from_item") or []
    if network:
        fields.append(field("Network access to", _target_text(args)))
    for key, label in (("command", "Command"), ("cwd", "Folder")):
        origin = " (from its item, the request names none)" if key in from_item else ""
        if args.get(key):
            fields.append((path_field if key == "cwd" else field)(label + origin, args[key]))
        elif not network:
            fields.append(statement(f"No {label.lower()} is named"))
        elif key == "command":  # Codex knows it and leaves it out
            fields.append(statement("The command is unknown: Codex does not say which one asks for this"))
    if "environment" in args:
        fields.append(field("Environment", args["environment"]))
    return "\n".join(fields)


def _file_card(args: dict) -> str:
    fields = []
    if args.get("grant_root"):
        fields.append(path_field("Allows writes for the rest of the session under", args["grant_root"]))
    lines = args["patch"].split("\n")
    for change in args["changes"]:
        fields.append(path_field(change["kind"].capitalize(), change["path"]))
        if change.get("move_path"):
            fields.append(path_field("Moved to", change["move_path"]))
        text, lines = lines[:change["diff_lines"]], lines[change["diff_lines"]:]
        fields.append(field(CHANGE_TEXTS[change["kind"]], "\n".join(text)))
    if not args["changes"]:
        fields.append(statement("No file is named"))
    return "\n".join(fields)


def _outside(changes: list[dict]) -> str:
    """The paths of a file change that are not in the workspace, for the approval's reason: a notification cuts the call
    itself short. "" when there are none."""
    paths = [path for change in changes for path in (change["path"], change.get("move_path"))
             if path and relative(posixpath.normpath(_workspace_path(path).replace("\\", "/"))) is None]
    if not paths:
        return ""
    more = f" and {len(paths) - 3} more" if len(paths) > 3 else ""
    return f"writes outside the workspace: {', '.join(map(quoted, paths[:3]))}{more}"


def _declined(record: dict, name: str, args: dict, call_id: str, why: str) -> PermissionRequest:
    """`call_id`: the call that the refusal is recorded under. No approval is looked up or stored for it."""
    return PermissionRequest(record.get("id"), name, args, call_id, why, decidable=False)


class CodexTranslator:
    """One app-server process's messages as neutral events. It keeps the thread's items by id (an approval request
    names only the item), which calls were already asked about, the agent's last message and the latest token
    usage. `mode` is "tools_only" or "split" for a session that starts with no environment: any built-in tool item
    then stops the run. `main_thread` is the id of the main agent's thread: the session sets it from the answer to
    thread/start or thread/resume, before any record is translated. Without that, the first `thread/started` names it."""

    def __init__(self, mode: str = ""):
        self.mode = mode
        self.main_thread = ""
        self.items: dict[str, dict] = {}
        self.sub_agents: dict[str, str] = {}    # the sub-agent's thread of an item that isn't the main agent's
        self.asked: set[object] = set()
        self.retries = 0        # the tries to connect again since the connection was lost
        self.partial = False    # text was streamed of a message that isn't complete yet
        self.last_answer = ""
        self.token_usage: dict = {}
        self.limits: dict = {}  # the latest usage report, for a turn that fails on a limit

    def of_a_sub_agent(self, record: dict) -> bool:
        """Whether a record names another thread than the main agent's. One that names none is the main agent's, and so is
        every one while the main thread isn't known."""
        thread = obj(record, "params").get("threadId")
        return bool(self.main_thread and isinstance(thread, str) and thread and thread != self.main_thread)

    def translate(self, record: object) -> list[Event]:
        if not isinstance(record, dict):
            return []
        method = str(record.get("method") or "")
        params = obj(record, "params")
        if self.of_a_sub_agent(record) and method not in APPROVALS:
            return self._sub_agent_works(method, params["threadId"], obj(params, "item"))
        if self.retries and self._model_speaks(method, params):
            self.retries = 0
            return [Reconnected(), *self.translate(record)]
        if method == "thread/started":
            return self._thread_started(obj(params, "thread"))
        if method in DELTAS:
            text = params.get("delta")
            if not isinstance(text, str) or not text:
                return []
            self.partial = True
            return [Delta(DELTAS[method], text)]
        if method == "item/started":
            return self._started(obj(params, "item"))
        if method == "item/completed":
            return self._completed(obj(params, "item"))
        if method == "thread/tokenUsage/updated":
            if isinstance(params.get("tokenUsage"), dict):
                self.token_usage = params["tokenUsage"]
            return []
        if method == "account/rateLimits/updated":
            self.limits = obj(params, "rateLimits")
            limits = rate_limits(self.limits)
            reached = limits["status"] == "rejected"
            resets_at, window = limit_end(self.limits) if reached else (
                epoch(limits.get("resetsAt")), 60.0 * max((m for m, _, _ in rate_windows(self.limits)), default=0))
            return [RateLimits(limits, limit_reached=reached, resets_at=resets_at, window=window)]
        if method in (COMMAND_APPROVAL, FILE_APPROVAL):
            return [self._approval(record, method, params)]
        if method == ELICITATION:
            return [self._elicitation(record, params)]
        if method == PERMISSIONS_APPROVAL:
            args = {"cwd": str(params.get("cwd") or ""), "permissions": obj(params, "permissions")}
            return [_declined(record, "request_permissions", args, self._new_id(params), EXTRA_PERMISSIONS)]
        if method == "turn/completed":
            return [self._result(obj(params, "turn"))]
        if method == "error" and params.get("willRetry") is True:
            return [self._reconnecting(obj(params, "error"))]
        if method == "error":
            return [Error(f"Codex app-server error: {params.get('error') or params}")]
        return []

    def _thread_started(self, thread: dict) -> list[Event]:
        """The main thread, to go on with after a restart. Not one that Codex starts beside it."""
        thread_id = str(thread.get("id") or "")
        if not self.main_thread and not thread.get("parentThreadId"):
            self.main_thread = thread_id
        return [Session(thread_id)] if thread_id and thread_id == self.main_thread else []

    def _sub_agent_works(self, method: str, thread: str, item: dict) -> list[Event]:
        """A sub-agent's tool calls are recorded, and its items kept for its approval requests. Nothing else it says is the
        main agent's: not its text, its token counts, its errors and lost connections, nor the end of its turn."""
        if item.get("type") in MODEL_ITEMS:
            return []
        self.sub_agents[str(item.get("id") or "")] = thread
        if method == "item/started":
            return self._started(item)
        return self._completed(item) if method == "item/completed" else []

    def _model_speaks(self, method: str, params: dict) -> bool:
        """Whether a message comes from an answer of the model, so the provider is connected: its text, a call that it
        makes itself, or more tokens in the thread's total, which Codex reports once an answer and its calls are done.

        Codex says other things without the provider too. A command goes on and ends, and a script of the model can go
        on in the background: it starts commands, looks at running ones (`item/commandExecution/terminalInteraction`)
        and changes the plan (`turn/plan/updated`). Codex also repeats the token report with the same total. None of
        these counts, or a run that is cut off could go on without end."""
        if method in DELTAS:
            return True
        if method == "thread/tokenUsage/updated":
            total = obj(obj(params, "tokenUsage"), "total")
            return bool(total) and total != obj(self.token_usage, "total")
        item = obj(params, "item")
        kind = item.get("type")
        if str(item.get("id") or "").startswith(SCRIPT_CALL):
            return False
        return (method == "item/started" and kind not in OWN_ITEMS) or (method == "item/completed" and kind in MODEL_ITEMS)

    def _reconnecting(self, error: dict) -> Reconnecting:
        self.retries += 1
        partial, self.partial = self.partial, False
        message, cause = str(error.get("message") or "Reconnecting..."), str(error.get("additionalDetails") or "")
        return Reconnecting(f"{message} ({cause})" if cause else message, self.retries, partial)

    def _keep(self, item: dict) -> str:
        item_id = str(item.get("id") or "")
        if item_id:
            self.items[item_id] = item
        return item_id

    def _guard(self, item: dict) -> list[Event]:
        """A session with no environment has every built-in tool off. Should one run anyway (a Codex change the
        pinned-version notes missed), the run stops rather than go on."""
        if not self.mode:
            return []
        kind = str(item.get("type") or "")
        if kind not in CODEX_TOOLS_ONLY_ITEMS or (kind == "mcpToolCall" and item.get("server") != MCP_SERVER):
            mode = "an App-tools-only" if self.mode == "tools_only" else "a split-mode"
            return [Error(f"Codex used a built-in tool ({kind}) in {mode} session; stopped")]
        return []

    def _started(self, item: dict) -> list[Event]:
        item_id, kind = self._keep(item), str(item.get("type") or "")
        stop = self._guard(item)
        if stop:
            return stop
        if kind == "commandExecution":
            name, args = "exec_command", {"command": str(item.get("command") or ""), "cwd": str(item.get("cwd") or "")}
        elif kind == "fileChange":
            name, args = "apply_patch", file_args(item)
        elif kind == "mcpToolCall":
            name, args = mcp_tool(item)
        else:
            return []
        return [Assistant(tool_calls=(ToolCall(item_id, name, args),))]

    def _completed(self, item: dict) -> list[Event]:
        item_id, kind = self._keep(item), str(item.get("type") or "")
        if kind in MODEL_ITEMS:
            self.partial = False
        if kind == "agentMessage":
            self.last_answer = str(item.get("text") or "")
            return [Assistant(self.last_answer)]
        stop = self._guard(item)
        if stop:
            return stop
        ok, seconds = str(item.get("status") or "") == "completed", float(item.get("durationMs") or 0) / 1000
        if kind == "mcpToolCall":
            name, _ = mcp_tool(item)
            output = text_of(obj(item, "result").get("content")) if ok else str(obj(item, "error").get("message") or "")
            return [ToolResult(item_id, name, ok, output, seconds)]
        if kind == "commandExecution":
            return [ToolResult(item_id, "exec_command", ok, str(item.get("aggregatedOutput") or ""), seconds)]
        if kind == "fileChange":
            output = "\n".join(str(c.get("diff") or "") for c in changes_of(item) if isinstance(c, dict))
            return [ToolResult(item_id, "apply_patch", ok, output, seconds)]
        return []

    def _approval(self, record: dict, method: str, params: dict) -> PermissionRequest:
        """An approval request names its thread item by `itemId`. Without one there is no call id: the request's own
        JSON-RPC id starts again with each app-server process, so it is never used as one (the runner gives such a
        request an id of its own). One item can ask several times: a callback's own `approvalId` is its call id, and
        any further request under an id already asked about names no call, since what sets it apart may not be in its
        arguments (a port Codex does not give). A request that a card cannot show in full is declined, and recorded under
        the same id, which it does not use up: the page then shows the refusal with the call it is about."""
        item = self.items.get(str(params.get("itemId") or ""), {})
        if method == COMMAND_APPROVAL:
            item = item if item.get("type") == "commandExecution" else {}
            why = _undecidable_command(params, item)
            if why:  # never with its item's command filled in
                args = {"command": str(params.get("command") or ""), "cwd": str(params.get("cwd") or "")}
                return _declined(record, "exec_command", args, self._new_id(params), why)
            return self._command(record, params, item, self._call_id(params))
        why = _undecidable_change(params, item)
        args = file_args(item)
        if why:
            return _declined(record, "apply_patch", args, self._new_id(params), why)
        target, root = _outside(args["changes"]), params.get("grantRoot")
        if root:  # it asks to write anywhere below this folder, for longer than this one change
            args.update(file_paths=[*args["file_paths"], _workspace_path(root)], grant_root=root)
            under = f"allows writes for the rest of the session under {quoted(root)}"
            target = f"{under}; {target}" if target else under
        return PermissionRequest(record.get("id"), "apply_patch", args, self._call_id(params),
                                 "\n".join([call_card("apply_patch", args), *_reason_field(params)]), target=target,
                                 shown=True, always_asks=bool(root))

    def _new_id(self, params: dict) -> str:
        """The id that a request names, or "" for none and for one already asked about."""
        call_id = params.get("approvalId") or params.get("itemId")
        return call_id if isinstance(call_id, str) and call_id not in self.asked else ""

    def _call_id(self, params: dict) -> str:
        """The same for a request that is asked: its id is used up."""
        call_id = self._new_id(params)
        if call_id:
            self.asked.add(call_id)
        return call_id

    def _command(self, record: dict, params: dict, item: dict, call_id: str) -> PermissionRequest:
        """A command or network request that a card can show. What only its item names is marked as such: a callback
        may be about another command than the one its item started with."""
        args: dict = {"command": _command_of(params, item), "cwd": str(params.get("cwd") or item.get("cwd") or "")}
        from_item = [key for key in ("command", "cwd") if args[key] and not params.get(key)]
        if from_item:
            args["from_item"] = from_item
        if params.get("environmentId") is not None:
            args["environment"] = params["environmentId"]
        target, rest = "", None
        context = params.get("networkApprovalContext")
        if context:
            args.update(network=True, **network_target(context))
            port = _port_of_item(str(params.get("itemId") or ""), args)
            if port is not None and obj(params, "networkApprovalContext").get("port") is None:
                args["port"] = port
            rest = _network_rest(context, args)
        elif "command" in from_item:
            target = "the command is its item's, the request names none"
        card = [call_card("exec_command", args)]
        if rest is not None:
            card.append(as_json("Other details of the network request", rest))
        return PermissionRequest(record.get("id"), "exec_command", args, call_id,
                                 "\n".join(card + _reason_field(params)), target=target, shown=True)

    def _elicitation(self, record: dict, params: dict) -> PermissionRequest:
        """Codex asks before every harness MCP call (default_tools_approval_mode "prompt") with an MCP elicitation
        that follows the call's item/started. It carries no call id, so it belongs to the newest started, unasked
        call of the same agent to that server with those arguments: Codex asks right after it starts the item, and never
        twice for one call. Calls to different tools with the same arguments are told apart by the tool the message
        names. Any other elicitation is a server's form, which nobody is there to fill in."""
        meta = obj(params, "_meta")
        calls = []
        if meta.get("codex_approval_kind") == "mcp_tool_call":
            server, wanted = params.get("serverName"), meta.get("tool_params") or {}
            agent = params["threadId"] if self.of_a_sub_agent(record) else None
            calls = [i for i in reversed(list(self.items.values()))
                     if i.get("type") == "mcpToolCall" and i.get("server") == server
                     and self.sub_agents.get(str(i.get("id"))) == agent
                     and i.get("status") == "inProgress" and i.get("id") not in self.asked
                     and canonical_args(i.get("arguments") or {}) == canonical_args(wanted)]
        if len({str(i.get("tool")) for i in calls}) > 1:
            named = {str(i.get("tool")) for i in calls if f'"{i.get("tool")}"' in str(params.get("message"))}
            calls = [i for i in calls if len(named) == 1 and str(i.get("tool")) in named]
        if not calls:
            return PermissionRequest(record.get("id"), "", {}, decidable=False)
        item = calls[0]
        self.asked.add(item.get("id"))
        name, args = mcp_tool(item)
        why = _unshown_field(params, ELICITATION_FIELDS) or _unshown_field(meta, META_FIELDS)
        if params.get("mode") not in (None, "form"):
            why = f"an MCP request of the kind {repr(params['mode'])[:80]} cannot be approved here"
        elif not isinstance(item.get("arguments"), (dict, type(None))):
            why = "the call's arguments cannot be shown"
        if why:
            return _declined(record, name, args, str(item.get("id") or ""), why)
        card = [call_card(name, args)]
        if params.get("message"):
            card.append(field(CODEX_MESSAGE, params["message"]))
        return PermissionRequest(record.get("id"), name, args, str(item.get("id") or ""), "\n".join(card), shown=True)

    def _result(self, turn: dict) -> Result:
        status = str(turn.get("status") or "")
        error = turn.get("error")
        error_text = json.dumps(error, ensure_ascii=False) if error else ""
        usage = obj(self.token_usage, "last")
        limit_reached = status == "failed" and any(x in error_text.lower() for x in LIMIT_MARKERS)
        resets_at, window = limit_end(self.limits) if limit_reached else (0.0, 0.0)
        return Result(
            answer=self.last_answer or error_text, turns=1, is_error=status != "completed",
            subtype="success" if status == "completed" else status or "failed",
            limit_reached=limit_reached, resets_at=resets_at, window=window,
            usage={"input_tokens": int(usage.get("inputTokens") or 0),
                   "output_tokens": int(usage.get("outputTokens") or 0),
                   "cached_input_tokens": int(usage.get("cachedInputTokens") or 0),
                   "reasoning_output_tokens": int(usage.get("reasoningOutputTokens") or 0)})


# Every Codex 0.154.0 built-in tool an App-tools-only session (#329) turns off, besides the ones that need an
# environment (exec_command, write_stdin, apply_patch, view_image, request_permissions), which `environments: []`
# removes. Source notes in docs/phase8a-design.md "Harness tools over MCP"; recheck them when the Codex pin moves.
CODEX_TOOLS_ONLY_OVERRIDES = (
    'web_search="disabled"',                          # hosted web_search and the standalone web.run
    "tools.update_plan.enabled=false",
    "tools.experimental_request_user_input.enabled=false",
    # Sub-agents. Each of their settings is off: this one, `multi_agent` and `multi_agent_v2`.
    "agents.enabled=false",
    *(f"features.{name}=false" for name in (
        "shell_tool", "unified_exec", "view_image", "code_mode", "multi_agent", "multi_agent_v2", "apps", "plugins",
        "tool_suggest", "image_generation", "goals", "sleep_tool", "memories", "browser_use", "computer_use",
        "skill_mcp_dependency_install")),
)
# Split mode (#427) turns off the same tools, except the plan tool, which touches no environment. Lost in split mode:
# view_image, apply_patch (edit_file replaces it), Codex's own multi-agent and web_search (web_search comes from the
# harness server). The thread items such a session may produce are CODEX_TOOLS_ONLY_ITEMS (harness/backends/codex.py).
CODEX_SPLIT_OVERRIDES = tuple(o for o in CODEX_TOOLS_ONLY_OVERRIDES if o != "tools.update_plan.enabled=false")


# The two features that let the model ask for more access, for one command or for the turn. Both stay off in every
# session, whatever name a config file uses: the managed cli_home/codex/requirements.toml holds the features themselves,
# and these flags are the second guard, one for each name (`request_permissions` is the old name of
# `exec_permission_approvals`). Codex ignores a name it doesn't know: recheck all of them when the Codex pin moves
# (docs/phase8a-design.md, "Codex 0.154.0 verification", (d)).
CODEX_PERMISSION_OVERRIDES = (
    "features.exec_permission_approvals=false",
    "features.request_permissions=false",
    "features.request_permissions_tool=false",
)


class CodexSession(JsonlProcess):
    """One long-lived ``codex app-server`` JSON-RPC process."""

    name, label = "codex", "Codex app-server"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._next_request_id = 1
        self._pending: list[dict] = []
        self._approval_methods: dict[str, str] = {}
        self.active_turn_id = ""
        self._turn_requests: set[int] = set()
        self.translator = CodexTranslator("tools_only" if self.tools_only else "split" if self.split else "")

    @property
    def no_environment(self) -> bool:
        """Whether Codex starts with no environment, and so no shell, apply_patch or view_image."""
        return self.tools_only or self.split

    def command(self) -> list[str]:
        if self._command_override is not None:
            return list(self._command_override)
        network = f"container:{self.mcp.container}" if self.mcp else self.backend.network
        args = [
            *provider_run(self.session_id, self.container, network, self.backend.proxy),
            *cli_domains.docker_args("codex", self.backend, self.app_id, end_user=self.end_user),
            *workspace_args(self.workspace, self.split),
            *container_limits(self.sandbox),
            # Linux Codex runs commands in bubblewrap, which starts in new user,
            # mount, PID, IPC and network namespaces. The pinned profile is
            # Docker's default plus only those (harness/seccomp/cli.json).
            *INNER_SANDBOX_SECCOMP,
            *HARDENING,
            self.backend.image, "codex", "app-server", "--stdio",
        ]
        for override in CODEX_PERMISSION_OVERRIDES:
            args += ["-c", override]
        if self.mcp:
            args += codex_mcp_overrides()
        if self.tools_only or self.split:
            for override in (CODEX_TOOLS_ONLY_OVERRIDES if self.tools_only else CODEX_SPLIT_OVERRIDES):
                args += ["-c", override]
        env_names = (["OPENAI_API_KEY"] if self.api_key else []) + ([TOKEN_ENV] if self.mcp else [])
        for name in env_names:  # by name only: the value comes from the docker client's environment
            at = args.index(self.backend.image)
            args[at:at] = ["-e", name]
        return args

    async def start(self) -> None:
        await self._prepare()
        child_env = os.environ.copy()
        if self.api_key:
            child_env["OPENAI_API_KEY"] = self.api_key
        if self.mcp is not None:
            child_env[TOKEN_ENV] = self.mcp_token
        self._open(child_env)

    def _id(self) -> int:
        value = self._next_request_id
        self._next_request_id += 1
        return value

    async def _request(self, method: str, params: dict) -> dict:
        request_id = self._id()
        await self._write({"id": request_id, "method": method, "params": params})
        while True:
            event = await self._read(timeout=30)
            if event is None:
                raise CliBackendError(f"Codex app-server timed out answering {method}")
            if event.get("id") == request_id:
                if event.get("error"):
                    raise CliBackendError(f"Codex app-server {method} failed: {event['error']}")
                result = event.get("result")
                if not isinstance(result, dict):
                    raise CliBackendError(f"Codex app-server returned an invalid {method} response: {event!r}"[:500])
                return result
            self._pending.append(event)

    async def initialize(self, prompt: str) -> None:
        init: dict[str, object] = {"clientInfo": {"name": "agent-harness", "version": "0.1.0"}}
        if self.no_environment:  # `environments` is an experimental field in 0.154.0; nothing else here opts in
            init["capabilities"] = {"experimentalApi": True}
        await self._request("initialize", init)
        await self._write({"method": "initialized"})
        common = {
            "cwd": WORKSPACE, "model": self.model, "approvalPolicy": self._approval_policy(),
            "approvalsReviewer": "user", "sandbox": "read-only" if self.no_environment else "workspace-write",
        }
        if self.backend_session_id:
            result = await self._request("thread/resume", {**common, "threadId": self.backend_session_id})
        elif self.split:
            result = await self._request("thread/start", {
                **common, "developerInstructions": self.system_prompt + split_note(self.tool_profile),
                "environments": []})
        elif self.tools_only:
            # The App's prompt replaces Codex's coding-agent instructions, as --system-prompt does for Claude Code.
            result = await self._request("thread/start", {**common, "baseInstructions": self.system_prompt,
                                                          "environments": []})
        else:
            result = await self._request("thread/start", {
                **common, "developerInstructions": self.system_prompt,
            })
        thread_id = str(obj(result, "thread").get("id") or self.backend_session_id)
        if not thread_id:
            raise CliBackendError("Codex app-server did not return a thread id")
        self.backend_session_id = self.translator.main_thread = thread_id
        result = await self._request("turn/start", self._turn_start_params(prompt))
        self.active_turn_id = str(obj(result, "turn").get("id") or "")

    def _approval_policy(self) -> str:
        # Codex itself refuses every MCP call under "never", so an App-tools-only session always asks (the harness
        # answers from AppToolsPolicy; nobody is prompted).
        if self.no_environment:
            return "on-request"
        return self.backend.permission_mode if self.backend.permission_mode in ("on-request", "never") else "on-request"

    def _turn_start_params(self, content: str) -> dict:
        params = {"threadId": self.backend_session_id, "input": [{"type": "text", "text": content}],
                  "cwd": WORKSPACE, "model": self.model, "effort": self.backend.effort,
                  "approvalPolicy": self._approval_policy(), "approvalsReviewer": "user"}
        if self.no_environment:
            # No environment for this turn and the ones after it: no shell, apply_patch, view_image or
            # request_permissions. Every turn/start says so again, so a resumed thread can't get one back.
            params["environments"] = []
        return params

    def user_message(self, content: str) -> dict:
        request_id = self._id()
        input_ = [{"type": "text", "text": content}]
        if self.active_turn_id:
            return {"id": request_id, "method": "turn/steer", "params": {
                "threadId": self.backend_session_id, "expectedTurnId": self.active_turn_id, "input": input_}}
        self._turn_requests.add(request_id)
        return {"id": request_id, "method": "turn/start", "params": self._turn_start_params(content)}

    async def send(self, item: dict) -> None:
        await self._write(item)

    @property
    def unread(self) -> bool:
        return bool(self._pending) or super().unread

    async def receive(self, timeout: float | None = None) -> dict | None:
        event = self._pending.pop(0) if self._pending else await self._read(timeout)
        if event and event.get("error") and event.get("id") is not None:
            raise CliBackendError(f"Codex app-server request failed: {event['error']}")
        if not event:
            return event
        method = event.get("method")
        if event.get("id") in self._turn_requests:
            self._turn_requests.discard(event["id"])
            self.active_turn_id = str(obj(obj(event, "result"), "turn").get("id") or self.active_turn_id)
        if method in APPROVALS:
            self._approval_methods[str(event.get("id"))] = str(method)
        elif self.translator.of_a_sub_agent(event):
            return event    # a message goes to the main agent's turn, whatever a sub-agent's does
        if method == "turn/started":  # the turn a message sent now steers
            self.active_turn_id = str(obj(obj(event, "params"), "turn").get("id") or self.active_turn_id)
        elif method == "turn/completed":  # a message sent now starts a new turn
            self.active_turn_id = ""
        return event

    async def respond_permission(self, request_id, behavior: str, _args: dict, _message: str = "") -> None:
        # App-server's stable approval response is deliberately narrower than
        # Claude's: notes remain in the harness transcript, while Codex gets the
        # accept/decline decision.
        accept = behavior == "allow"
        method = self._approval_methods.pop(str(request_id), "")
        if method == PERMISSIONS_APPROVAL:
            result: dict = {"permissions": {}}  # its answer is what is granted: nothing, whatever was decided
        elif method == ELICITATION:
            # An MCP tool call approval. A plain accept approves this one call; no "persist" in _meta, so Codex
            # never remembers it for the session and asks again next time.
            result = {"action": "accept" if accept else "decline", "content": None, "_meta": None}
        else:
            result = {"decision": "accept" if accept else "decline"}
        await self._write({"id": request_id, "result": result})
