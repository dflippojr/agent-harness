"""Phone notifications through a self-hosted ntfy server.

Tapping a notification opens the session in the web app; long-pressing it shows Approve / Deny buttons, which
the ntfy iOS app sends straight to the daemon from the phone (so the phone must be on the tailnet). Those
buttons carry a per-approval secret instead of a login.

The iOS app doesn't dismiss a notification after an action button (ntfy issue #1728), so once an approval is
decided the notification is replaced, using the approval id as ntfy's sequence id.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Callable

import httpx

from harness.modules import Config, Database, TOOLS_ONLY, frozen_app_defaults, use_live_app_settings

log = logging.getLogger("harness.notify")


class DeliveryError(Exception):
    """ntfy never accepted a notification. The message is the plain reason, e.g. "ntfy answered 401"."""


WATCHED = {"approval_requested", "approval_decided", "run_finished", "model_waking", "target_waiting",
           "target_online", "gpu_paused", "gpu_resumed", "waiting_memory", "memory_recovered"}

MAX_HOST = 253  # the longest DNS name, so no valid host is cut


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _network_target(args: dict, named_in: str) -> str:
    """The protocol, host and port of a network request's arguments, or "" when they name no host. A request without a
    port says that it is unknown. Each part `named_in` (the text printed beside it) already names is left out."""
    host = _short(str(args.get("host") or ""), MAX_HOST)
    if not host:
        return ""
    protocol = _short(str(args.get("protocol") or ""), 20)
    port = _short(str(args.get("port") or "unknown"), 10)
    parts = {"protocol": protocol, "host": host, "port": f"port {port}"}
    # A whole host only: neither sub.one.example nor one.example.org names one.example.
    whole_host = rf"(?<![\w.:-]){re.escape(host)}(?![\w@-]|\.\w)"
    if re.search(whole_host, named_in, re.IGNORECASE):
        del parts["host"]
        if re.search(rf"(?<!\w){re.escape(protocol)}(?!\w)", named_in, re.IGNORECASE):
            del parts["protocol"]
        if re.search(rf"(?:\bport |{whole_host}\]?:){re.escape(port)}(?!\w)", named_in, re.IGNORECASE):
            del parts["port"]
    return " ".join(part for part in parts.values() if part)


def describe_call(tool: str, args: dict, named_in: str = "") -> str:
    """One line for a tool call. `named_in` is text the notification prints beside it: a network target that text
    names is not repeated."""
    if tool == "run_shell" or tool == "Bash" or tool == "exec_command":
        command = args.get("command", "")
        # The target goes first, so that cutting a long command never hides it.
        target = _network_target(args, named_in)
        if target:
            command = f"{target}: {command}" if command else target
        return ("🌐 " if args.get("network") else "") + command
    if tool in ("write_file", "edit_file"):
        return f"{tool} {args.get('path', '')}"
    if tool == "git_clone":
        return f"git clone {args.get('url', '')}"
    if tool == "restart_service":
        return f"restart {args.get('service', '')}"
    if tool == "rebuild_service":
        return f"rebuild and restart {args.get('service', '')}"
    if tool in ("memory_edit", "memory_write"):
        return f"{args.get('summary', '')} ({args.get('path', '')})"
    return f"{tool} {args}"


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
                log.warning("ntfy answered %s: %s", resp.status_code, resp.text[:200])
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
        reason = d["reason"] or "needs approval"
        payload = {
            **base,
            "sequence_id": approval["id"],
            "title": f"Approve? {title}",
            "message": f"{reason}: {_short(describe_call(d['tool'], d['args'], named_in=reason), 300)}",
            "priority": 4,
            "tags": ["warning"],
            "click": self.link(f"/#/s/{sid}/approval/{approval['id']}"),
        }
        # Issued once, here: the store keeps only its digest, so a second notification has no buttons.
        token = self.db.sessions.issue_approval_link(approval["id"]) if self.cfg.public_url else None
        if token:
            payload["actions"] = [
                {"action": "http", "label": "Approve", "method": "POST", "clear": True,
                 "url": self.link(f"/a/{token}/approve")},
                {"action": "http", "label": "Deny", "method": "POST", "clear": True,
                 "url": self.link(f"/a/{token}/deny")},
            ]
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
        mark = "✅ Approved" if d["status"] == "approved" else "🚫 Denied"
        return {**base, "sequence_id": approval["id"], "title": f"{mark}: {title}",
                "message": _short(describe_call(approval["tool"], approval["args"]), 300),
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
