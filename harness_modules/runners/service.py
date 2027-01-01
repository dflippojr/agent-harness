"""Runners: machines that execute tool calls for sessions targeting them (Phase 4: the MacBook).

The model and the agent loop stay on the tower. A runner connects *outbound* to the daemon over the tailnet and
long-polls for requests (`POST /runners/<name>/poll`), then posts each result (`POST /runners/<name>/results`).
Long-polling instead of a WebSocket keeps the runner stdlib-only (the Mac's stock Python 3.9) and copes with
sleep: a sleeping Mac simply stops polling, and a process frozen mid-command carries on after wake.

Delivery is at-least-once. Each poll lists the request ids the runner is still working on; a request that was
handed out but isn't in that list is handed out again, and the runner answers a repeat from its result cache.
A new runner instance id (the process restarted) fails the requests the old instance had taken, since their
effects are unknown.

Timeouts only count while the runner is online, so a command that was running when the lid closed isn't
declared dead during the night.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from harness.modules import (
    RunnerConfig, ToolOutputConfig, runner_compatibility, PROTOCOLS,
    FILE_TOOLS, MAX_PUT_BYTES, ToolError, shell_result, tool_schemas, ToolOutput, over_harness_limit, run_verify,
    RunnerError, RunnerOffline, RemoteWorkspaceContract, without_login, log_safe,
)

log = logging.getLogger("harness.remote")

ONLINE_SECONDS = 45       # a runner that hasn't polled for this long is offline
POLL_HOLD_SECONDS = 25    # how long a poll waits for work before returning empty
REDELIVER_SECONDS = 20    # a handed-out request the runner doesn't report as in flight is resent after this
TOOL_TIMEOUT_SECONDS = 180


@dataclass
class Request:
    id: str
    op: str
    params: dict
    future: asyncio.Future
    delivered_at: float = 0.0
    instance: str = ""


@dataclass
class RunnerState:
    name: str
    last_seen: float = 0.0
    instance: str = ""
    info: dict = field(default_factory=dict)
    requests: dict[str, Request] = field(default_factory=dict)
    work: asyncio.Event = field(default_factory=asyncio.Event)
    seen: asyncio.Event = field(default_factory=asyncio.Event)


class RunnerHub:
    def __init__(self, runners: dict[str, RunnerConfig], keep_awake: Callable[[str], bool] | None = None,
                 on_change: Callable[[str, bool], None] | None = None):
        self.cfg = runners
        self.state = {name: RunnerState(name) for name in runners}
        self.keep_awake = keep_awake or (lambda name: False)
        self.on_change = on_change  # (runner, online) when a runner comes online
        self._closing = False
        self.started = time.monotonic()

    def startup_grace(self) -> float:
        """Seconds left in which a runner that was connected before a daemon restart is expected back."""
        return max(0.0, ONLINE_SECONDS - (time.monotonic() - self.started))

    def sandbox(self, target, sid):
        return RemoteSandbox(self, target, sid)

    def workspace(self, target, sid, context_tokens, **kwargs):
        return RemoteWorkspace(self, target, sid, context_tokens, **kwargs)

    # auth
    def token(self, name: str) -> str:
        rc = self.cfg.get(name)
        if rc is None or not rc.token_file:
            return ""
        try:
            return Path(rc.token_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):  # missing, or not UTF-8 text: no token is right
            log.warning("runner token file %s is unreadable", rc.token_file)
            return ""

    def authorized(self, name: str, header: str | None) -> bool:
        expected = self.token(name)
        given = (header or "").removeprefix("Bearer ").strip()
        # Bytes, not str: the header is decoded as Latin-1, and compare_digest raises on non-ASCII str.
        same = hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))  # for an unknown name too
        return bool(expected) and same

    # presence
    def online(self, name: str) -> bool:
        st = self.state.get(name)
        return bool(st and st.last_seen and time.monotonic() - st.last_seen < ONLINE_SECONDS)

    async def wait_online(self, name: str) -> None:
        st = self.state[name]
        while not self.online(name):
            st.seen.clear()
            try:
                await asyncio.wait_for(st.seen.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass

    def status(self) -> list[dict]:
        now = time.monotonic()
        out = []
        for name, st in self.state.items():
            try:
                update_supported = 2 <= int(st.info.get("protocol")) <= PROTOCOLS["runner"]["max"]
            except (TypeError, ValueError):
                update_supported = False
            out.append({"name": name, "online": self.online(name),
                        "last_seen_seconds": round(now - st.last_seen) if st.last_seen else None,
                        "pending_requests": len(st.requests), "info": st.info,
                        "compatibility": runner_compatibility(st.info),
                        "update_supported": update_supported,
                        "manual_update": "harness update",
                        "last_update": st.info.get("last_update")})
        return out

    def close(self) -> None:
        self._closing = True
        for st in self.state.values():
            st.work.set()

    # runner side
    async def poll(self, name: str, instance: str, inflight: list[str], info: dict) -> dict:
        st = self.state[name]
        if st.instance and instance != st.instance:
            self._fail_restarted(name, st)
        st.instance = instance
        st.info = info
        self._heard_from(name, st)
        st.seen.set()

        deadline = time.monotonic() + POLL_HOLD_SECONDS
        inflight_ids = set(inflight or [])
        while True:
            now = time.monotonic()
            st.last_seen = now  # a held poll is a live connection
            batch = self._deliverable(st, inflight_ids, instance, now)
            if batch or self._closing or now >= deadline:
                return {"requests": batch, "keep_awake": self.keep_awake(name)}
            st.work.clear()
            try:
                await asyncio.wait_for(st.work.wait(), timeout=min(5.0, deadline - now))
            except asyncio.TimeoutError:
                pass

    def _heard_from(self, name: str, st) -> None:
        was_online = self.online(name)
        st.last_seen = time.monotonic()
        if not was_online:
            log.info("runner %s online (%s)", name, log_safe(st.instance[:8]))
            if self.on_change:
                self.on_change(name, True)

    @staticmethod
    def _fail_restarted(name: str, st) -> None:
        """Fail the requests the previous runner instance picked up: their effects are unknown."""
        lost = [req for req in st.requests.values()
                if req.delivered_at and req.instance == st.instance and not req.future.done()]
        for req in lost:
            req.future.set_exception(RunnerError(
                f"the {name} runner restarted while this was running, so its effects are unknown",
                kind="restarted"))
            st.requests.pop(req.id, None)

    @staticmethod
    def _deliverable(st, inflight_ids: set[str], instance: str, now: float) -> list[dict]:
        """New requests, plus delivered ones the runner stopped reporting in flight; marks them delivered."""
        batch = []
        for req in st.requests.values():
            if req.future.done():
                continue
            if not req.delivered_at or (req.id not in inflight_ids and now - req.delivered_at > REDELIVER_SECONDS):
                req.delivered_at, req.instance = now, instance
                batch.append({"id": req.id, "op": req.op, "params": req.params})
        return batch

    def result(self, name: str, rid: str, ok: bool, value=None, error: str = "", kind: str = "internal",
               shown: str = "") -> bool:
        st = self.state[name]
        self._heard_from(name, st)      # after a sleep the late answer can come before the first poll
        req = st.requests.pop(rid, None)
        if req is None or req.future.done():
            return False
        if ok:
            req.future.set_result(self._shown(value, req))
        else:
            req.future.set_exception(RunnerError(self._shown(error, req) or "runner error", kind=kind,
                                                 shown=self._shown(shown, req)))
        return True

    @staticmethod
    def _shown(value, req: Request):
        """A git answer's text without the login of the repository's address: a runner that isn't updated yet still
        sends it, and the text goes into events and errors."""
        repo = req.params.get("repo") or ""
        if not repo:
            return value
        if isinstance(value, dict) and isinstance(value.get("message"), str):
            return {**value, "message": without_login(value["message"], repo)}
        return without_login(value, repo) if isinstance(value, str) else value

    # daemon side
    async def call(self, name: str, op: str, params: dict, timeout: float = TOOL_TIMEOUT_SECONDS,
                   wait_if_offline: bool = True, request_id: str = ""):
        """Send one request and wait for its result. Time spent while the runner is offline doesn't count
        against `timeout`. With wait_if_offline False, raises RunnerOffline instead of queueing. `request_id` asks again
        for a request that was given up: the runner goes on with it, or answers it from its recent results."""
        st = self.state.get(name)
        if st is None:
            raise RunnerError(f"unknown runner {name!r}", status=400)
        if not wait_if_offline and not self.online(name):
            raise RunnerOffline(f"the {name} is offline or asleep")
        req = Request(id=request_id or uuid.uuid4().hex[:12], op=op, params=params,
                      future=asyncio.get_running_loop().create_future())
        st.requests[req.id] = req
        st.work.set()
        counted, last = 0.0, time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({req.future}, timeout=2)
                if done:
                    return req.future.result()
                now = time.monotonic()
                if self.online(name):
                    counted += now - last
                last = now
                if counted > timeout:
                    raise RunnerError(f"the {name} runner didn't answer {op} within {timeout:.0f} s", kind="timeout")
        except BaseException:
            st.requests.pop(req.id, None)
            if req.delivered_at and not req.future.done():
                self._send_cancel(name, req.id)
            raise

    def _send_cancel(self, name: str, rid: str) -> None:
        """Fire and forget: ask the runner to kill whatever is running for a request."""
        st = self.state[name]
        loop = asyncio.get_running_loop()
        cid = uuid.uuid4().hex[:12]
        fut = loop.create_future()
        fut.add_done_callback(lambda f: f.exception())  # nobody awaits it
        st.requests[cid] = Request(id=cid, op="cancel", params={"request_id": rid}, future=fut)
        st.work.set()

    def fire(self, name: str, op: str, params: dict) -> None:
        """Queue a request nobody waits for (e.g. kill a session's processes after a daemon restart)."""
        st = self.state[name]
        fut = asyncio.get_running_loop().create_future()
        fut.add_done_callback(lambda f: f.exception())
        rid = uuid.uuid4().hex[:12]
        st.requests[rid] = Request(id=rid, op=op, params=params, future=fut)
        st.work.set()


class RemoteWorkspace(RemoteWorkspaceContract):
    """Tools for a session whose target is a runner. Same schemas as the tower; every call goes to the runner."""

    homelab = None

    def __init__(self, hub: RunnerHub, target: str, sid: str, context_tokens: int,
                 tool_output: ToolOutputConfig | None = None, verify_checks: list | None = None):
        self.hub = hub
        self.target = target
        self.sid = sid
        self.context_tokens = context_tokens
        self.tool_output = tool_output or ToolOutputConfig()
        self.verify_checks = list(verify_checks or [])
        self.read_lines = self.tool_output.read_file_lines
        self.output_chars = self.tool_output.run_shell_chars

    def schemas(self) -> list[dict]:
        limits = self.tool_output
        return tool_schemas(self.read_lines, target=self.target, search_matches=limits.search_matches,
                            read_file_lines_max=limits.read_file_lines_max,
                            search_matches_max=limits.search_matches_max,
                            run_shell_chars=limits.run_shell_chars,
                            run_shell_chars_max=limits.run_shell_chars_max)

    def _file_params(self, name: str, args: dict) -> dict:
        limits = self.tool_output
        return {"name": name, "args": args, "context_tokens": self.context_tokens,
                "read_lines": limits.read_file_lines, "read_lines_max": limits.read_file_lines_max,
                "search_matches": limits.search_matches, "search_matches_max": limits.search_matches_max}

    async def _call(self, op: str, params: dict, timeout: float = TOOL_TIMEOUT_SECONDS):
        try:
            return await self.hub.call(self.target, op, {"session": self.sid, **params}, timeout=timeout)
        except RunnerError as e:
            if e.kind in ("tool", "restarted", "timeout"):
                raise ToolError(str(e)) from None
            raise

    async def call(self, name: str, args: dict, direct: bool = False) -> str:
        """`direct`: the policy decided the call by the path it names, so the runner refuses a path with a link on the
        way (FileOps.direct). A runner too old to know it follows the link."""
        checked = {"direct": True} if direct else {}
        if name in FILE_TOOLS:
            return await self._call("file", {**self._file_params(name, args), **checked})
        if name == "run_shell":
            timeout = max(1, min(int(args.get("timeout", 120)), 1800))
            network = bool(args.get("network", False))
            out = await self._call("shell", {"command": args["command"], "timeout": timeout, "network": network},
                                   timeout=timeout + 90)
            return shell_result(out["code"], out["output"], network)
        if name == "verify":
            return await self.verify()
        if name == "git_clone":
            return await self._call("git_clone", {**args, **checked}, timeout=700)
        raise ToolError(f"{name} isn't available on the {self.target}")

    async def verify(self) -> ToolOutput:
        async def exec_cmd(command: str, timeout: int):
            out = await self._call("shell", {"command": command, "timeout": timeout, "network": False},
                                   timeout=timeout + 90)
            return out["code"], out["output"], over_harness_limit(out["code"], out["output"])
        return await run_verify(self.verify_checks, exec_cmd, self.tool_output.verify_summary_chars)

    async def put_file(self, path: str, data: bytes) -> str:
        """Copy bytes generated on the tower into this session's runner workspace."""
        if len(data) > MAX_PUT_BYTES:
            raise ToolError(f"file is {len(data)} bytes; limit is {MAX_PUT_BYTES}")
        return await self._call("put_file", {
            "path": path,
            "content_b64": base64.b64encode(data).decode("ascii"),
        }, timeout=120)

    async def preview(self, name: str, args: dict) -> str:
        try:
            return await self._call("preview", {"name": name, "args": args}, timeout=60)
        except (ToolError, RunnerError):
            return ""

    async def approval_card(self, name: str, args: dict) -> tuple[str, dict]:
        """(diff, binding) for asking about a file change, from one read on the runner (FileOps.approval_card). A
        runner too old to report them can't have file changes approved: the agent is told to have it redeployed."""
        try:
            diff, binding = await self._call("card", {"name": name, "args": args}, timeout=60)
        except RunnerError as e:
            raise ToolError(f"the {self.target} runner couldn't make the approval card ({e}); redeploy the runner") \
                from None
        return diff, binding

    async def write_bound(self, name: str, args: dict, binding: dict) -> str:
        """An approved write_file or edit_file, sent with the state it was approved in: the runner checks and writes
        it as one step (FileOps.write_bound). A runner too old to know the op refuses it, so nothing is written."""
        try:
            return await self._call("file_bound", {**self._file_params(name, args), "binding": binding})
        except RunnerError as e:
            raise ToolError(f"the {self.target} runner couldn't make the approved change ({e}). Nothing was written: "
                            "redeploy the runner") from None

    async def size_bytes(self) -> int:
        return int(await self._call("size", {}, timeout=120))


class RemoteSandbox:
    """What the loop does with a tower container, mapped to a runner: the process group is the 'container'."""

    def __init__(self, hub: RunnerHub, target: str, sid: str):
        self.hub, self.target, self.sid = hub, target, sid

    async def stop(self) -> None:
        pass  # nothing stays running between commands

    async def restart(self) -> None:
        self.hub.fire(self.target, "kill_session", {"session": self.sid})

    async def remove(self) -> None:
        pass  # the review/cleanup request removes the workspace
