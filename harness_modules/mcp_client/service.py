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
    def __init__(self, argv, secrets=None):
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

    def request(self, method, params):
        # Covers blocked stdin writes as well as servers that never send a response.
        with self.lock:
            timer = threading.Timer(RPC_TIMEOUT, self._kill)
            timer.daemon = True
            timer.start()
            try:
                return self._request(method, params)
            finally:
                timer.cancel()

    def _kill(self):
        if self.proc.poll() is None:
            self.proc.kill()

    def _request(self, method, params):
        self.counter += 1
        self._send({"id": self.counter, "method": method, "params": params})
        try:
            message = self.messages.get(timeout=RPC_TIMEOUT)
        except queue.Empty:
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
        self.proc.stdin.close()
        self.proc.stdout.close()


class SessionTools:
    def __init__(self, session, servers, cfg):
        self.session, self.servers, self.cfg = session, servers, cfg
        self.clients = []
        self.tools = {}
        self.mutating_tools = set()

    @property
    def tool_names(self):
        return tuple(self.tools)

    async def start(self):
        for server in self.servers:
            secrets = {key: Path(value["secret_file"]).read_text(encoding="utf-8").strip()
                       for key, value in server.get("env", {}).items()}
            # A daemon crash may have left this session's old sidecar running.
            await run_cmd(["docker", "rm", "-f", container_name(self.session["id"], server)], timeout=30)
            client = StdioClient(container_argv(self.session, server, self.cfg), secrets)
            self.clients.append((server, client))
            initialized = await asyncio.to_thread(client.request, "initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "agent-harness", "version": "1"}})
            if initialized.get("protocolVersion") != "2024-11-05":
                raise ToolError("unsupported MCP protocol version")
            client.notify("notifications/initialized")
            await self._list_tools(server, client)

    async def _list_tools(self, server, client):
        cursor = None
        seen_cursors = set()
        while True:
            page = await asyncio.to_thread(client.request, "tools/list", {"cursor": cursor} if cursor else {})
            tools = page.get("tools")
            if not isinstance(tools, list) or any(not isinstance(tool, dict) for tool in tools):
                raise ToolError("MCP tools must be a list of objects")
            for tool in tools:
                self._add_tool(server, client, tool)
            cursor = page.get("nextCursor")
            if not cursor:
                return
            if not isinstance(cursor, str) or cursor in seen_cursors or len(seen_cursors) >= MAX_TOOLS:
                raise ToolError("invalid MCP tools pagination")
            seen_cursors.add(cursor)

    def _add_tool(self, server, client, tool):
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
        self.tools[full] = (client, name, {"type": "function", "function": {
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
        client, bare, _ = self.tools[name]
        result = await asyncio.to_thread(client.request, "tools/call", {"name": bare, "arguments": args})
        if result.get("isError"):
            raise ToolError("MCP tool returned an error")
        return json.dumps(result, ensure_ascii=False)

    async def close(self):
        clients, self.clients = self.clients, []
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
