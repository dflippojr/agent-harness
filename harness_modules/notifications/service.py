"""Phone notifications through a self-hosted ntfy server.

Tapping a notification opens the session in the web app; long-pressing it shows Approve / Deny buttons, which
the ntfy iOS app sends straight to the daemon from the phone (so the phone must be on the tailnet). Those
buttons carry a per-approval secret instead of a login. Approve is there only when the notification's text is the
whole call, with its line ends marked, and the card shows nothing more. Otherwise the text says how much is missing,
and the secret only denies. The contents of a memory change, and of a change to a secret file, stay on the card
(docs/modules.md, "What a phone notification contains").

The iOS app doesn't dismiss a notification after an action button (ntfy issue #1728), so once an approval is
decided the notification is replaced, using the approval id as ntfy's sequence id.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import posixpath
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Callable

import httpx

from harness.modules import (Config, Database, TOOLS_ONLY, beside_call, first_part, frozen_app_defaults, misread,
                             use_live_app_settings)

log = logging.getLogger("harness.notify")


class DeliveryError(Exception):
    """ntfy never accepted a notification. The message is the plain reason, e.g. "ntfy answered 401"."""


WATCHED = {"approval_requested", "approval_decided", "run_finished", "model_waking", "target_waiting",
           "target_online", "gpu_paused", "gpu_resumed", "waiting_memory", "memory_recovered"}

# What a notification shows whole. ntfy holds 4096 bytes of text, but a push is about 4000 bytes in all and can carry
# the text twice, beside the links and the title. A phone shows only so many lines at once, and a long line takes
# several: COLUMNS is an estimate for a narrow phone (320 points wide, at the usual text size).
MAX_BYTES = 1000
MAX_LINES = 12
COLUMNS = 32
PREVIEW_CHARS = 400  # how much of a longer text is shown

_LINE_END, _TAB, _SPACE, _NOT_SHOWN = "⏎", "⇥", "␣", "□"
_MODEL_SAYS = "▸"  # starts a line that the model wrote about its request, so nothing in a call may show it or its like
# The marks that a card does not have, and what looks like them. `misread` knows the others, for both.
_OWN_MARKS = {_SPACE, _NOT_SHOWN, *"🔲🔳"}
# The symbols that count as shown. Phones have had them for years, and none of them looks like a mark above. Any other
# symbol may be an empty box, or nothing, on the phone that shows it.
_SYMBOLS = frozenset((
    *"$+<=>^`|~",                                     # ASCII
    *"¢£¤¥", *map(chr, range(0x20A0, 0x20C0)),        # currency
    *"←↑→↓↔↕↖↗↘↙⇐⇑⇒⇓⇔",                               # plain arrows, not the bent ones that keys carry
    *"¬±×÷∀∂∃∅∆∇∈∉∋∏∑√∝∞∧∨∩∪∫≈≠≡≤≥⊂⊃⊆⊇⊕⊗",         # maths, without the signs that look like ASCII ones
    *map(chr, range(0x2500, 0x2580)),                 # box drawing
    *"©®°™⚠⚡⚙♻⏰⏳✅✓✔✗✘❌❓❗✨❤⭐",                 # common in the output and messages of programs
))
_EMOJI = ((0x1F300, 0x1F64F), (0x1F680, 0x1F6FF), (0x1F900, 0x1F9FF))  # the blocks every phone has; see _is_emoji
_SHELL_TOOLS = ("run_shell", "Bash", "exec_command")
# Its arguments only name a stored proposal: the change itself is in the approval's detail.
_CHANGE_IN_DETAIL = "apply_delegated_edit"
# Calls whose card has nothing beside the arguments, unless its detail says more: they run a command, read something,
# act on a service, or replace a text that the arguments hold too.
_ARGUMENTS_ARE_ALL = frozenset((
    *_SHELL_TOOLS, "git_clone", "restart_service", "rebuild_service", "open_claude_remote_control",
    "read_file", "list_files", "search", "web_search", "web_fetch",
    "Read", "Glob", "Grep", "LS", "WebFetch", "WebSearch", "Edit", "MultiEdit"))
_CODEX_CHANGES = ("add", "delete", "update")
_TEXT_IN_ARGUMENTS = ("Edit", "MultiEdit")  # the ones of _ARGUMENTS_ARE_ALL that hold a file's text
_MEMORY_CHANGES = ("memory_edit", "memory_write")
_PATH_ARGUMENTS = ("path", "file_path", "notebook_path", "grant_root")
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
# Hosted commands and file changes whose stored detail can be only what the model says about the request, and the card's
# words for it. A card made from its call names that text itself (beside_call).
_ABOUT_REQUEST = {**dict.fromkeys(("exec_command", "apply_patch"), "Reason from Codex"),
                  **dict.fromkeys(("Bash", "Edit", "MultiEdit"), "About this request, written by the model")}
_DESCRIPTION = "Description, written by the model"  # a Bash call's own


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_emoji(char: str) -> bool:
    """A picture of the common emoji blocks. The wide symbols there are the ones drawn as emoji by default; the skin
    tones, which only change the picture before them, have another category."""
    return (any(first <= ord(char) <= last for first, last in _EMOJI)
            and unicodedata.category(char) == "So" and unicodedata.east_asian_width(char) == "W")


def _shows(char: str) -> bool:
    """Whether a phone shows this character as itself: a letter, digit, punctuation mark, plain space or one of the
    named symbols. Not another symbol, a control or format character, another kind of space, a mark on the character
    before, a letter or digit that turns the direction of the text, or one of the notification's own marks."""
    if char in _OWN_MARKS or misread(char):
        return False
    if char == " " or char in _SYMBOLS or _is_emoji(char):
        return True
    return (unicodedata.category(char)[0] in "LNP"
            and unicodedata.bidirectional(char) not in ("R", "AL", "AN"))


def _visible(text: str) -> tuple[str, int]:
    """`text` with its line ends, tabs, closing spaces and each space after another one marked, and the number of
    characters that don't show."""
    body = text.rstrip(" ")
    unseen = {char: number for char, number in Counter(body).items() if char not in "\n\t" and not _shows(char)}
    marks = {"\n": _LINE_END + "\n", "\t": _TAB, **dict.fromkeys(unseen, _NOT_SHOWN)}
    shown = re.sub("(?<= ) ", _SPACE, body.translate(str.maketrans(marks)))
    return shown + _SPACE * (len(text) - len(body)), sum(unseen.values())


def _rows(text: str) -> int:
    """The rows a phone of COLUMNS columns needs for `text`. It breaks a line between words, and inside a word that is
    longer than a row."""
    rows = 0
    for line in text.removesuffix("\n").split("\n"):
        rows, used = rows + 1, 0
        for word in line.split(" "):
            width = sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in word)
            if used and used + 1 + width > COLUMNS:
                rows, used = rows + 1, 0
            elif used:
                used += 1
            used += width
            if used > COLUMNS:
                rows, used = rows + (used - 1) // COLUMNS, (used - 1) % COLUMNS + 1
    return rows


def _push_bytes(text: str) -> int:
    """The bytes `text` takes in ntfy's push, a JSON text in which Go writes <, > and & as six bytes each."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 5 * sum(text.count(c) for c in "<>&")


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _fit(text: str, unseen: int, missing: str = "") -> tuple[str, bool]:
    """The message for a text from _visible, and whether it holds all of the call. One that does not opens with how
    much is missing. `missing` is what the text leaves to the card."""
    if len(text) <= MAX_BYTES and _push_bytes(text) <= MAX_BYTES and _rows(text) <= MAX_LINES:
        missing = _count(unseen, "character") if unseen else missing
        return (f"{missing} not shown, open to read\n{text}", False) if missing else (text, True)
    shown = "\n".join(text.split("\n", MAX_LINES)[:MAX_LINES])[:PREVIEW_CHARS]
    while _push_bytes(shown) > MAX_BYTES // 2 or _rows(shown) > MAX_LINES:
        shown = shown[:-10]
    rest = text[len(shown):].removesuffix("\n")
    if "\n" in rest:
        missing = _count(rest.count("\n") + (not rest.startswith("\n")), "line")
    else:
        missing = _count(len(rest), "character")
    return f"{missing} not shown, open to read\n{shown}…", False


def _network_target(args: dict, named_in: str) -> str:
    """The protocol, host and port of a network request's arguments, or "" when they name no host. A request without a
    port says that it is unknown. Also "" when `named_in`, the text printed beside it, has the whole target as one
    unit (https://one.example:443). The host alone is not enough: that text can name it in another role, such as the
    source of untrusted content."""
    host = str(args.get("host") or "")
    if not host:
        return ""
    protocol, port = str(args.get("protocol") or ""), str(args.get("port") or "unknown")
    target = f"{protocol} {host} port {port}".strip()
    if len(host) > len(named_in):
        return target
    url = f"{protocol}://{host}:{port}"
    whole = rf"(?<![^\s\"'(<`])(?:{re.escape(target)}|{re.escape(url)})(?![\w@])"
    return "" if re.search(whole, named_in, re.IGNORECASE) else target


def _value(value: object, empty: str = '""') -> str:
    return (value or empty) if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _own_description(tool: str, args: dict) -> str:
    """What the model wrote about its command in a Bash call's own arguments: shown after the call (_model_lines)."""
    description = args.get("description")
    return description if tool == "Bash" and isinstance(description, str) else ""


def _shell_line(tool: str, args: dict, named_in: str) -> tuple[str, set[str]]:
    """A shell call's first line, and the arguments that it covers."""
    covered = {"command", "network"} | {key for key in ("cwd", "host") if not args.get(key)}
    if args.get("host"):
        covered |= {"host", "protocol", "port"}
    if _own_description(tool, args):
        covered.add("description")
    # The target goes first, so that cutting a long command never hides it.
    target, command = _network_target(args, named_in), _value(args.get("command") or "", empty="")
    line = f"{target}: {command}" if target and command else target or command
    return " ".join(part for part in ("🌐" if args.get("network") else "", line) if part) or tool, covered


def describe_call(tool: str, args: dict, named_in: str = "", detail: str = "") -> list[str]:
    """The whole of a tool call: a line that names it, then each argument which that line leaves out, except what
    _model_lines shows. `named_in` is text the notification prints beside it: a network target it names in full is not
    repeated."""
    def arg(key: str) -> str:
        return _value(args.get(key, ""), empty="")

    covered: set[str]
    if tool in _SHELL_TOOLS:
        first, covered = _shell_line(tool, args, named_in)
    elif tool in ("write_file", "edit_file"):
        first, covered = f"{tool} {arg('path')}", {"path"}
    elif tool == "git_clone":
        first, covered = f"git clone {arg('url')}", {"url"}
    elif tool == "restart_service":
        first, covered = f"restart {arg('service')}", {"service"}
    elif tool == "rebuild_service":
        first, covered = f"rebuild and restart {arg('service')}", {"service"}
    elif tool in _MEMORY_CHANGES:
        first, covered = f"{arg('summary')} ({arg('path')})", {"summary", "path"}
    else:
        first, covered = tool, set()
    lines = [first] + [f"{key}: {_value(value)}" for key, value in args.items() if key not in covered]
    if tool.removeprefix("mcp__harness__") == _CHANGE_IN_DETAIL:
        lines.append(f"change: {_value(detail)}")
    return lines


def _removed_lines(diff: str) -> Counter[str] | None:
    """The lines that a file change's diff (fileops.file_diff) removes, or None when it does not read as one."""
    lines = diff.split("\n")
    if len(lines) < 3 or not lines[0].startswith("--- ") or not lines[1].startswith("+++ "):
        return None
    if not all(line.startswith((" ", "+", "-", "@@ ", "\\ ")) for line in lines[2:]):
        return None
    return Counter(line[1:] for line in lines[2:] if line.startswith("-"))


def _beside(tool: str, args: dict, detail: str) -> tuple[str, str] | None:
    """What a card's detail says that the arguments do not, with the card's words for it: ("", "") for nothing, None
    when it has a form that is not known here."""
    found = beside_call(tool, args, detail)
    if found is not None:
        return found
    says = _text_alone(args, detail)
    if not says:
        return None if says is None else ("", "")
    return (_ABOUT_REQUEST[tool], says) if tool in _ABOUT_REQUEST else None


def _text_alone(args: dict, detail: str) -> str | None:
    """The same for a stored detail that is only a text, or a network request's target and a text. A network request's
    detail opens with its target, then has Codex's reason or else the command, on one line."""
    if not detail or detail in [value for value in args.values() if isinstance(value, str)]:
        return ""
    if args.get("network"):
        first, _, detail = detail.partition("\n")
        if first != f"Network request: {_network_target(args, '')}" or "\n" in detail:
            return None
        command = str(args.get("command") or "")
        if detail == "".join(c if c.isprintable() and c != "\\" else
                             c.encode("unicode_escape", "surrogatepass").decode("ascii") for c in command):
            return ""
    return None if _MODEL_SAYS in detail else detail


def _model_lines(tool: str, args: dict, detail: str) -> list[tuple[str, str]]:
    """What the model wrote about its request, each text with the card's words for it."""
    return [(label, text) for label, text in ((_DESCRIPTION, _own_description(tool, args)),
                                              _beside(tool, args, detail) or ("", "")) if text]


def _only_on_card(tool: str, args: dict, detail: str) -> str:
    """What the card shows about a call and the notification does not, or "" when there is nothing. Each kind of call
    has its own reason for "": one that is not named here is decided on the card."""
    name = tool.removeprefix("mcp__harness__")
    whole = False
    detail_shown = _beside(tool, args, detail) is not None  # _model_lines shows what it says
    if name == _CHANGE_IN_DETAIL:
        whole = bool(detail)  # describe_call shows it
    elif name in ("write_file", "edit_file"):
        removed = _removed_lines(detail)
        if removed is not None:
            if name == "edit_file":
                removed -= Counter(str(args.get("old_text") or "").split("\n"))
            whole = not removed
            if removed:
                return _count(removed.total(), "removed line")
    elif name == "apply_patch":
        changes = args.get("changes")
        whole = isinstance(changes, list) and bool(changes) and detail_shown and all(map(_names_its_change, changes))
    elif tool in _SHELL_TOOLS:
        # Codex gives the exact command and folder in the request itself. What only its item names is a text to read
        # (codex-rs/app-server-protocol/src/protocol/item_builders.rs), so it never counts as whole here.
        # Neither does a network request that names no command.
        whole = detail_shown and not args.get("from_item") and bool(str(args.get("command") or "").strip())
    elif name in _ARGUMENTS_ARE_ALL:
        whole = detail_shown
    return "" if whole else "details"


def _names_its_change(change: object) -> bool:
    """Whether an entry of a Codex file change says which file it changes and how. An added or deleted file can be
    empty, but an update has a diff or a new path."""
    if not isinstance(change, dict) or change.get("kind") not in _CODEX_CHANGES:
        return False
    if not str(change.get("path") or "").strip():
        return False
    return change["kind"] != "update" or bool(change.get("diff_lines") or change.get("move_path"))


def _reviewer_agrees(smart: object) -> bool:
    """Whether the card has nothing from the smart reviewer that speaks against the call: there was no review, or it
    recommends to approve, without a risk flag or a reason to ask a person."""
    if not smart:
        return True
    return (isinstance(smart, dict) and smart.get("recommendation") == "approve" and smart.get("risk_flags") == []
            and not smart.get("escalate_reason"))


def _files_of_diff(diff: str) -> list[str]:
    """The files that a diff of several files (fileops.file_diff) changes. Lines inside a hunk are a file's text, also
    when they read like a header."""
    files, old, new = [], 0, 0
    for line in diff.split("\n"):
        if old > 0 or new > 0:
            old -= line.startswith((" ", "-"))
            new -= line.startswith((" ", "+"))
        elif hunk := _HUNK.match(line):
            old, new = (int(count or 1) for count in hunk.groups())
        elif line.startswith("+++ b/"):
            files.append(line.removeprefix("+++ b/"))
    return files


def _files_changed(tool: str, args: dict, detail: str) -> list[str]:
    """The files a call may write to, as far as its arguments or its card name them. None for a call that only reads,
    or whose arguments hold no file's text."""
    name = tool.removeprefix("mcp__harness__")
    if name in _ARGUMENTS_ARE_ALL and name not in _TEXT_IN_ARGUMENTS:
        return []
    if name == _CHANGE_IN_DETAIL:
        return _files_of_diff(detail)
    several, changes = args.get("file_paths"), args.get("changes")
    values = [args.get(key) for key in _PATH_ARGUMENTS] + (several if isinstance(several, list) else [])
    for change in changes if isinstance(changes, list) else []:
        if isinstance(change, dict):
            values += [change.get("path"), change.get("move_path")]
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value))


def _is_secret_file(path: str, patterns: list[str]) -> bool:
    """Whether a pattern matches the path, with or without its leading "/": patterns are relative or start with "*/".
    A pattern that YAML did not read as text, such as a bare 5, counts as its text."""
    absolute = "/" + path.replace("\\", "/").lstrip("/").lower()
    spellings = {spelled for form in (absolute, posixpath.normpath(absolute)) for spelled in (form, form[1:])}
    return any(fnmatch.fnmatchcase(spelled, str(pattern).lower()) for spelled in spellings for pattern in patterns)


def _without_contents(approval: dict, secret_files: list[str]) -> list[str]:
    """The lines for a call whose contents stay on the card, or [] when they may be sent: a memory change's summary and
    path, or the files that a change to a secret file names."""
    tool, args = approval["tool"], approval["args"]
    name = tool.removeprefix("mcp__harness__")
    if name in _MEMORY_CHANGES:
        return describe_call(name, {key: args.get(key, "") for key in ("summary", "path")})
    files = _files_changed(tool, args, approval.get("detail") or "")
    if not any(_is_secret_file(path, secret_files) for path in files):
        return []
    return [f"{tool} {files[0]}", *files[1:]]


def call_message(approval: dict, reason: str = "", secret_files: list[str] | None = None) -> tuple[str, bool]:
    """The text about an approval's call, after `reason` when there is one, and whether it leaves nothing to the card.
    The breaks between its own lines carry no mark, so a line end inside the call can't pass for one. What the model
    says about its request comes last, each text on one line behind a mark that the call can't show. The contents of a
    memory change, and of a change to a file that `secret_files` matches, are left out."""
    if lines := _without_contents(approval, secret_files or []):
        return _fit("\n".join(_visible(line)[0] for line in lines), 0, "contents")
    tool, args, detail = approval["tool"], approval["args"], approval.get("detail") or ""
    lines = describe_call(tool, args, reason, detail)
    if reason:
        lines[0] = f"{reason}: {lines[0]}"
    parts = [_visible(line) for line in lines]
    for label, says in _model_lines(tool, args, detail):
        text, unseen = _visible(says)
        parts.append((f"{_MODEL_SAYS} {label}: {text.replace(chr(10), '')}", unseen))
    return _fit("\n".join(text for text, _ in parts), sum(unseen for _, unseen in parts),
                _only_on_card(tool, args, detail) or ("" if _reviewer_agrees(approval.get("smart")) else "details"))


class Notifier:
    def __init__(self, cfg: Config, db: Database, scheduled_job: Callable[[str], dict | None] | None = None):
        self.cfg = cfg
        self.db = db
        # A scheduled job by id, from the module that schedules jobs (ModuleHost.scheduled_job); no lookup, no job.
        self.scheduled_job = scheduled_job or (lambda jid: None)
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._task: asyncio.Task | None = None
        self.sent: list[dict] = []  # last payloads, for tests and /notify/test

    @property
    def enabled(self) -> bool:
        return self.cfg.notify.enabled

    def _token(self) -> str:
        path = self.cfg.notify.token_file
        try:
            return Path(path).read_text(encoding="utf-8").strip() if path else ""
        except OSError:
            log.warning("ntfy token file %s is unreadable", path)
            return ""

    def listener(self, event: dict) -> None:
        if not self.enabled or event["type"] not in WATCHED:
            return
        sid = event.get("session_id")
        if sid:
            session = self.db.sessions.get_session(sid)
            if session and session.get("kind") == "chat":
                return  # Chat replies are read live, not pushed
            if session and (session.get("kind") == TOOLS_ONLY or session.get("app_id")):
                return  # an App's sessions belong to it alone: none of them reaches the owner's phone (#329, #330)
            if session and (session.get("owner_id") or "owner") != "owner":
                return  # household members do not receive owner ntfy notifications
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            log.warning("notification queue full; dropping %s", event["type"])

    def send(self, payload: dict) -> None:
        """Queue a ready-made notification that isn't about a session event (e.g. a finished image)."""
        if self.enabled:
            try:
                self.queue.put_nowait({"payload": payload})
            except asyncio.QueueFull:
                log.warning("notification queue full; dropping %s", payload.get("title"))

    async def deliver(self, payload: dict) -> str:
        """Post one notification now instead of queueing it: "" once ntfy accepted it, else why it didn't (#682)."""
        async with httpx.AsyncClient(timeout=15) as client:
            try:
                await self.publish(client, payload)
            except DeliveryError as e:
                return str(e)
        return ""

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._run(), name="notifier")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        async with httpx.AsyncClient(timeout=15) as client:
            while True:
                event = await self.queue.get()
                try:
                    # off the loop: building an approval's notification writes its one-tap link
                    payload = event.get("payload") or await asyncio.to_thread(self.build, event)
                    if payload:
                        await self.publish(client, payload)
                except DeliveryError as e:
                    log.warning("notification not delivered: %s", e)
                except Exception:  # noqa: BLE001 - a failed notification must not stop later ones
                    log.exception("notification for event %s failed", event.get("seq"))

    async def publish(self, client: httpx.AsyncClient, payload: dict) -> None:
        """Post one notification. A 5xx answer or a network error is retried twice more; a 4xx answer is not.
        Raises DeliveryError when ntfy never accepts the notification."""
        self.sent = (self.sent + [payload])[-50:]
        headers = {}
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        reason = "ntfy unreachable after 3 attempts"
        for attempt in range(3):
            try:
                resp = await client.post(self.cfg.notify.server, json=payload, headers=headers)
                if resp.status_code < 300:
                    return
                log.warning("ntfy answered %s: %s", resp.status_code, first_part(resp.text, 200))
                if resp.status_code < 500:
                    raise DeliveryError(f"ntfy answered {resp.status_code}")
                reason = f"ntfy answered {resp.status_code} after 3 attempts"
            except httpx.HTTPError as e:
                log.warning("ntfy unreachable (%s)", e)
                reason = "ntfy unreachable after 3 attempts"
            if attempt < 2:
                await asyncio.sleep(2 * (attempt + 1))
        raise DeliveryError(reason)

    def link(self, path: str) -> str:
        return f"{self.cfg.public_url}{path}" if self.cfg.public_url else ""

    def build(self, event: dict) -> dict | None:
        sid, d = event["session_id"], event["data"]
        session = self.db.sessions.get_session(sid)
        if session is None:
            return None
        if (session.get("owner_id") or "owner") != "owner":
            return None
        title = _short(session["title"], 60)
        base = {"topic": self.cfg.notify.topic}

        handler = self._BUILDERS.get(event["type"])
        return handler(self, sid, title, d, base, session) if handler else None

    def _approval_requested(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        approval = self.db.sessions.get_approval(d["id"])
        if approval is None or approval["status"] != "pending":
            return None
        message, whole = call_message(approval, approval["reason"] or "needs approval", self.cfg.homelab.deny)
        payload = {
            **base,
            "sequence_id": approval["id"],
            "title": f"Approve? {title}",
            "message": message,
            "priority": 4,
            "tags": ["warning"],
            "click": self.link(f"/#/s/{sid}/approval/{approval['id']}"),
        }
        # Issued once, here: the store keeps only its digest, so a second notification has no buttons.
        token = (self.db.sessions.issue_approval_link(approval["id"], may_approve=whole)
                 if self.cfg.public_url else None)
        if token:
            # Approve only beside the whole call. Otherwise a tap opens the card, which has all of it.
            payload["actions"] = [
                {"action": "http", "label": decision.capitalize(), "method": "POST", "clear": True,
                 "url": self.link(f"/a/{token}/{decision}")}
                for decision in (("approve", "deny") if whole else ("deny",))]
        return payload

    def _model_waking(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        return {**base, "title": f"Waking the model: {title}", "priority": 2, "tags": ["hourglass"],
                "message": f"The model was asleep; the first step takes about {d['expected_seconds']} s.",
                "click": self.link(f"/#/s/{sid}")}

    def _target_waiting(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        # Replaced by the "back online" notification through the same sequence id.
        return {**base, "sequence_id": f"target-{sid}", "title": f"Waiting for the {d['target']}: {title}",
                "priority": 3, "tags": ["zzz"], "click": self.link(f"/#/s/{sid}"),
                "message": f"The {d['target']} is offline or asleep. The task continues when it wakes."}

    def _target_online(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        seconds = d.get("seconds", 0)
        waited = f"{round(seconds / 60)} min" if seconds >= 90 else f"{seconds} s"
        return {**base, "sequence_id": f"target-{sid}", "title": f"Resumed on the {d['target']}: {title}",
                "priority": 2 if seconds >= 60 else 1, "tags": ["arrow_forward"], "click": self.link(f"/#/s/{sid}"),
                "message": f"The {d['target']} is back after {waited}; the task is running again."}

    def _gpu_paused(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        # Replaced by the "resumed" notification through the same sequence id.
        minutes = round(d.get("resume_after_seconds", 180) / 60)
        return {**base, "sequence_id": f"gpu-{sid}", "title": f"Paused for the GPU: {title}", "priority": 3,
                "tags": ["video_game"], "click": self.link(f"/#/s/{sid}"),
                "message": f"{d['reason']} needs the GPU, so the model was unloaded. The task continues "
                           f"{minutes} min after it's done (or resume from Actions → Resources)."}

    def _gpu_resumed(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        seconds = d.get("seconds", 0)
        waited = f"{round(seconds / 60)} min" if seconds >= 90 else f"{seconds} s"
        return {**base, "sequence_id": f"gpu-{sid}", "title": f"Resumed: {title}", "priority": 2,
                "tags": ["arrow_forward"], "click": self.link(f"/#/s/{sid}"),
                "message": f"The GPU is free again after {waited}; the model is loading and the task continues."}

    def _waiting_memory(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        # Replaced by the "memory recovered" notification through the same sequence id.
        return {**base, "sequence_id": f"mem-{sid}", "title": f"Waiting for memory: {title}", "priority": 3,
                "tags": ["hourglass"], "click": self.link(f"/#/s/{sid}"),
                "message": f"{d['reason']}, so the {d.get('waiting_for', 'work')} doesn't start yet. The task "
                           "continues when memory frees up (see Actions → Resources)."}

    def _memory_recovered(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        seconds = d.get("seconds", 0)
        waited = f"{round(seconds / 60)} min" if seconds >= 90 else f"{seconds} s"
        return {**base, "sequence_id": f"mem-{sid}", "title": f"Resumed: {title}", "priority": 2,
                "tags": ["arrow_forward"], "click": self.link(f"/#/s/{sid}"),
                "message": f"Memory recovered after {waited}; the task continues."}

    def _approval_decided(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        approval = self.db.sessions.get_approval(d["id"])
        if approval is None:
            return None
        if d["status"] == "cancelled":  # nobody decided it: the note says why it closed
            return {**base, "sequence_id": approval["id"], "title": f"Closed: {title}", "message": d.get("note") or "",
                    "priority": 2, "click": self.link(f"/#/s/{sid}")}
        mark = "✅ Approved" if d["status"] == "approved" else "🚫 Denied"
        return {**base, "sequence_id": approval["id"], "title": f"{mark}: {title}",
                "message": call_message(approval, secret_files=self.cfg.homelab.deny)[0],
                "priority": 2, "click": self.link(f"/#/s/{sid}")}

    def _run_finished(self, sid: str, title: str, d: dict, base: dict, session: dict) -> dict | None:
        if d.get("job_id"):
            return self._job_finished(sid, title, d, base)
        if self._app_silences_completion(session):
            return None
        status = d["status"]
        if status == "done":
            head, tags, prio = "Done", ["white_check_mark"], 3
            if d.get("stop_reason", "").startswith("budget"):
                head, tags = "Stopped (budget)", ["hourglass"]
        elif status == "failed":
            head, tags, prio = "Failed", ["x"], 4
        else:
            return None  # cancelled by the user: they already know
        body = d.get("answer") or d.get("stop_reason") or status
        if d.get("ungrounded_quotes"):
            head, tags = f"{head} (check quotes)", ["warning"]
            body = f"⚠ {len(d['ungrounded_quotes'])} quote(s) not found in anything the agent read.\n{body}"
        return {**base, "title": f"{head}: {title}", "message": _short(body, 400), "priority": prio,
                "tags": tags, "click": self.link(f"/#/s/{sid}")}

    _BUILDERS = {
        "approval_requested": _approval_requested, "model_waking": _model_waking,
        "target_waiting": _target_waiting, "target_online": _target_online,
        "gpu_paused": _gpu_paused, "gpu_resumed": _gpu_resumed,
        "waiting_memory": _waiting_memory, "memory_recovered": _memory_recovered,
        "approval_decided": _approval_decided, "run_finished": _run_finished,
    }

    def _app_silences_completion(self, session: dict) -> bool:
        app_id = session.get("app_id") or ""
        if not app_id:
            return False
        key = self.db.credentials.get_api_key(app_id)
        snapshot = session.get("app_defaults") if isinstance(session.get("app_defaults"), dict) else {}
        if use_live_app_settings(key):
            row = self.db.apps.get_app_settings(app_id)
            values = (row or {}).get("values") or {}
        else:
            values = frozen_app_defaults(snapshot)
        return values.get("app.notify.completion") == "never"

    def _job_finished(self, sid: str, title: str, d: dict, base: dict) -> dict | None:
        """Scheduled jobs are quiet unless something needs attention (user decision, Phase 7d)."""
        job = self.scheduled_job(d["job_id"]) or {}
        name = _short(job.get("name") or title, 60)
        click = self.link(f"/#/s/{sid}")
        if d["status"] == "cancelled":
            return None
        if d["status"] == "failed":
            return {**base, "title": f"Job failed: {name}", "message": _short(d.get("stop_reason") or "failed", 400),
                    "priority": 4, "tags": ["x"], "click": click}
        from harness.modules import job_summary as summary
        answer = summary(d.get("answer") or "") or d.get("stop_reason") or ""
        if d.get("job_status") == "ok":
            mode = job.get("notify", "low")
            if mode == "attention":
                return None
            return {**base, "title": f"OK: {name}", "message": _short(answer, 300), "tags": ["white_check_mark"],
                    "priority": 2 if mode == "low" else 3, "click": click}
        if d.get("job_status") == "attention":
            return {**base, "title": f"Needs attention: {name}", "priority": 4, "tags": ["warning"], "click": click,
                    "message": _short(d.get("job_reason") or answer, 400)}
        return {**base, "title": f"Done (no status line): {name}", "message": _short(answer, 400), "priority": 3,
                "tags": ["grey_question"], "click": click}
