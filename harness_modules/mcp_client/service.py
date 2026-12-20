"""Bounded newline JSON-RPC stdio transport. Tests substitute a local process for Docker."""

import asyncio
import hashlib
import json
import queue
import re
import subprocess
import threading
from pathlib import Path

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import NoSuchResource, Unresolvable

from harness.modules import ToolError, run_cmd

MAX_MESSAGE = 1_000_000
MAX_TOOLS = 128
RPC_TIMEOUT = 30


def _no_external_schema(uri):
    raise NoSuchResource(ref=uri)


LOCAL_SCHEMAS = Registry(retrieve=_no_external_schema)


def container_name(sid, server):
    token = hashlib.sha256(sid.encode()).hexdigest()[:24]
    return f"harness-mcp-{token}-{server['name']}"


def container_argv(session, server, cfg):
    args = ["docker", "run", "--rm", "-i", "--init", "--pull=never", "--name",
            container_name(session["id"], server), "--label", f"agent-harness.session={session['id']}",
            "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", cfg.memory, "--cpus", str(cfg.cpus), "--pids-limit", str(cfg.pids)]
    mount = server.get("mount_workspace", False)
    if mount:
        workspace = str(Path(session["workspace"]).resolve())
        if "," in workspace:
            raise ToolError("MCP workspace path cannot contain a comma")
        args += ["--mount", f"type=bind,source={workspace},target=/workspace" + (",readonly" if mount == "ro" else ""),
                 "--workdir", "/workspace"]
    for key in server.get("env", {}):
        args += ["--env", key]  # Docker reads the value from its process environment; secrets never enter argv.
    return args + [server["image"], *server["command"]]


class StdioClient:
    def __init__(self, argv, secrets=None, timeout=None):
        import os
        # Do not pass the daemon's credentials to Docker or the server.
        env = {k: v for k, v in os.environ.items() if k.upper() in
               {"PATH", "SYSTEMROOT", "TEMP", "TMP", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}}
        env.update(secrets or {})
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.messages = queue.Queue(maxsize=16)
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.counter = 0
        self.timeout = timeout  # None: the module default, RPC_TIMEOUT
        # Set once the server can no longer serve calls: a call timed out, or it sent bad output or exited.
        self.failed = threading.Event()
        self.timed_out = False
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while True:
                line = self.proc.stdout.readline(MAX_MESSAGE + 1)
                if not line or len(line) > MAX_MESSAGE:
                    raise ValueError("MCP server closed stdout or exceeded the message limit")
                try:
                    message = json.loads(line)
                except RecursionError:
                    raise ValueError("MCP response is nested too deeply to parse") from None
                if not isinstance(message, dict):
                    raise ValueError("MCP response must be an object")
                if self._server_message(message):
                    continue  # drain notifications even between calls; they never occupy the response queue
                self.messages.put_nowait(message)
        except (ValueError, OSError, ToolError, queue.Full) as exc:
            self.failed.set()
            self.proc.kill()
            try:
                self.messages.put_nowait(ToolError(str(exc)))
            except queue.Full:
                pass

    def _send(self, message):
        data = (json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode()
        if len(data) > MAX_MESSAGE:
            raise ToolError("MCP request exceeded the message limit")
        with self.write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError):
                raise ToolError("MCP server stdin is closed") from None

    def notify(self, method):
        self._send({"method": method})

    @property
    def alive(self):
        return not self.failed.is_set() and self.proc.poll() is None

    def request(self, method, params):
        # Covers blocked stdin writes as well as servers that never send a response.
        with self.lock:
            if self.timed_out:
                # A call queued behind one that timed out; SessionTools starts the server again on the next call.
                raise ToolError("MCP server was stopped after an earlier call timed out")
            stdin = self.proc.stdin
            if stdin is None or stdin.closed:
                raise ToolError("MCP server stdin is closed")  # close() ran
            if self.failed.is_set():
                # Bad output (#1104) or an exit: the server is dying, and a write could sit unanswered until the timer.
                raise ToolError("MCP server was stopped after an earlier failure")
            timeout = RPC_TIMEOUT if self.timeout is None else self.timeout
            timer = threading.Timer(timeout, self._expire)
            timer.daemon = True
            timer.start()
            try:
                return self._request(method, params, timeout)
            except ToolError:
                if self.timed_out:  # the kill may surface first as closed stdout or stdin
                    raise ToolError("MCP server response timed out") from None
                raise
            finally:
                timer.cancel()

    def _expire(self):
        # The server is still busy with the timed-out call and may still act on it; it is never sent again.
        self.timed_out = True
        self.stop()

    def stop(self):
        """Never use this server again; close() still reaps it."""
        self.failed.set()
        self._kill()

    def _kill(self):
        if self.proc.poll() is None:
            self.proc.kill()

    def _request(self, method, params, timeout):
        self.counter += 1
        self._send({"id": self.counter, "method": method, "params": params})
        try:
            message = self.messages.get(timeout=timeout)
        except queue.Empty:
            self._expire()
            raise ToolError("MCP server response timed out") from None
        if isinstance(message, Exception):
            raise message
        return self._result(message)

    def _server_message(self, message):
        if "method" not in message:
            return False
        if "id" in message:
            self._send({"id": message["id"], "error": {"code": -32601, "message": "unsupported"}})
        return True

    def _result(self, message):
        if message.get("id") != self.counter or message.get("jsonrpc") != "2.0":
            raise ToolError("MCP response id or JSON-RPC version mismatch")
        if "error" in message:
            raise ToolError("MCP server returned a protocol error")
        result = message.get("result")
        if not isinstance(result, dict):
            raise ToolError("MCP result must be an object")
        return result

    def close(self):
        self._kill()
        self.proc.wait(timeout=10)
        self.reader.join(timeout=2)
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass  # stdin flushes a request a failed write left in its buffer; the server is already gone


def _tool_signatures(tools):
    """An order-free key for a tool list: MCP does not promise the same order or pages after a restart."""
    return sorted((str(tool.get("name")), str(tool.get("description", "")),
                   json.dumps(tool.get("inputSchema"), sort_keys=True)) for tool in tools)


class SessionTools:
    def __init__(self, session, servers, cfg):
        self.session, self.servers, self.cfg = session, servers, cfg
        self.clients = {}  # server name -> (server, current client)
        self.tools = {}
        self.mutating_tools = set()
        self._signatures = {}  # server name -> the tools it offered at start
        self._restart_locks = {}
        self._stopped = {}  # server name -> why it cannot be started again in this run
        self._closed = False

    @property
    def tool_names(self):
        return tuple(self.tools)

    async def start(self):
        for server in self.servers:
            _, tools = await self._connect(server)
            for tool in tools:
                self._add_tool(server, tool)
            self._signatures[server["name"]] = _tool_signatures(tools)

    async def _connect(self, server):
        """Start the server's container, initialize it and return the client and its tool list."""
        secrets = {key: Path(value["secret_file"]).read_text(encoding="utf-8").strip()
                   for key, value in server.get("env", {}).items()}
        # A daemon crash may have left this session's old sidecar running, and a killed `docker run` client
        # may leave its container behind.
        await run_cmd(["docker", "rm", "-f", container_name(self.session["id"], server)], timeout=30)
        if self._closed:
            # close() ran while the old container was being removed. Start nothing: close() has already removed
            # this name, and no await falls between this check, the start and the registration close() reads.
            raise ToolError("MCP session is closed")
        client = StdioClient(container_argv(self.session, server, self.cfg), secrets,
                             timeout=server.get("timeout_seconds"))
        self.clients[server["name"]] = (server, client)
        try:
            initialized = await asyncio.to_thread(client.request, "initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "agent-harness", "version": "1"}})
            if initialized.get("protocolVersion") != "2024-11-05":
                raise ToolError("unsupported MCP protocol version")
            client.notify("notifications/initialized")
            return client, await self._list_tools(client)
        except BaseException:
            # Never hand out a server that did not finish starting; a later call starts it again.
            client.stop()
            raise

    async def _list_tools(self, client):
        cursor = None
        seen_cursors = set()
        listed = []
        while True:
            page = await asyncio.to_thread(client.request, "tools/list", {"cursor": cursor} if cursor else {})
            tools = page.get("tools")
            if not isinstance(tools, list) or any(not isinstance(tool, dict) for tool in tools):
                raise ToolError("MCP tools must be a list of objects")
            listed += tools
            if len(listed) > MAX_TOOLS:
                raise ToolError("duplicate MCP tool, invalid schema or too many tools")
            cursor = page.get("nextCursor")
            if not cursor:
                return listed
            if not isinstance(cursor, str) or cursor in seen_cursors or len(seen_cursors) >= MAX_TOOLS:
                raise ToolError("invalid MCP tools pagination")
            seen_cursors.add(cursor)

    async def _client(self, name):
        """The server's client, started again first if an earlier call timed out or the server failed (#1173)."""
        lock = self._restart_locks.setdefault(name, asyncio.Lock())
        async with lock:
            if name in self._stopped:
                raise ToolError(self._stopped[name])
            if self._closed or name not in self.clients:
                raise ToolError("MCP session is closed")
            server, client = self.clients[name]
            if client.alive:
                return client
            await asyncio.to_thread(client.close)
            try:
                client, tools = await self._connect(server)
            except Exception as exc:
                if self._closed:
                    raise ToolError("MCP session is closed") from None
                # Stays dead: the next call tries once more.
                raise ToolError(f"MCP server could not be started again: {exc}"[:500]) from None
            if self._closed:
                # close() ran during initialize or tools/list and has already taken this client to close.
                client.stop()
                raise ToolError("MCP session is closed")
            if _tool_signatures(tools) != self._signatures[name]:
                self._stopped[name] = "MCP server offered a different tool list after a restart; it stays stopped"
                await asyncio.to_thread(client.close)
                raise ToolError(self._stopped[name])
            return client

    def _add_tool(self, server, tool):
        name = tool.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ToolError("invalid MCP tool name")
        full = f"mcp__{server['name']}__{name}"
        schema = tool.get("inputSchema")
        if full in self.tools or len(self.tools) >= MAX_TOOLS or not isinstance(schema, dict):
            raise ToolError("duplicate MCP tool, invalid schema or too many tools")
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError:
            raise ToolError("invalid MCP input schema") from None
        if server.get("mount_workspace") == "rw":
            self.mutating_tools.add(full)
        self.tools[full] = (server["name"], name, {"type": "function", "function": {
            "name": full, "description": str(tool.get("description", "")), "parameters": schema}})

    def schemas(self):
        return [value[2] for value in self.tools.values()]

    def validate_args(self, name, args):
        if name not in self.tools:
            raise ToolError("unknown MCP tool")
        schema = self.tools[name][2]["function"]["parameters"]
        try:
            Draft202012Validator(schema, registry=LOCAL_SCHEMAS).validate(args)
        except ValidationError as exc:
            raise ToolError(f"invalid MCP arguments: {exc.message[:300]}") from None
        except Unresolvable:
            raise ToolError("MCP schemas cannot resolve external or missing references") from None
        return args

    async def call(self, name, args):
        if name not in self.tools:
            raise ToolError("unknown MCP tool")
        server, bare, _ = self.tools[name]
        client = await self._client(server)
        result = await asyncio.to_thread(client.request, "tools/call", {"name": bare, "arguments": args})
        if result.get("isError"):
            raise ToolError("MCP tool returned an error")
        return json.dumps(result, ensure_ascii=False)

    async def close(self):
        self._closed = True
        clients, self.clients = list(self.clients.values()), {}
        self.tools.clear()
        self.mutating_tools.clear()
        errors = []
        for server, client in clients:
            try:
                code, out, err = await run_cmd(
                    ["docker", "rm", "-f", container_name(self.session["id"], server)], timeout=30)
                # --rm may already have removed a server that exited on its own. Other failures must be reported.
                if code and "no such container" not in (err or out).lower():
                    raise ToolError("could not remove MCP sidecar")
            except Exception as exc:
                errors.append(exc)
            try:
                await asyncio.to_thread(client.close)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ToolError("MCP sidecar cleanup failed") from errors[0]
