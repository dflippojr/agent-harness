"""Local stdio fixture. No Docker, external server, model or network."""

import json
import sys
import time
from pathlib import Path

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if "id" not in request or method is None:
        continue
    result = {}
    if method == "initialize":
        result = {"protocolVersion": "bad" if mode == "version" else "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        tool = {"name": "echo", "description": "Echo arguments", "inputSchema": {
            "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}
        result = {"tools": [tool]}
        if mode == "invalid_tool":
            tool["name"] = "bad/name"
        elif mode == "schema":
            tool["inputSchema"] = None
        elif mode == "bad_schema":
            tool["inputSchema"] = {"type": "not-a-type"}
        elif mode == "noargs":
            tool["inputSchema"] = {"type": "object"}
        elif mode == "duplicate":
            result["tools"] *= 2
        elif mode == "empty_pages":
            result = {"tools": [], "nextCursor": "same"}
        elif mode == "pagination" and "cursor" not in request["params"]:
            result = {"tools": [], "nextCursor": "next"}
        elif mode == "invalid_list":
            result = {"tools": ["bad"]}
        elif mode == "slow_once_retool" and (Path(sys.argv[2]) / "calls.log").exists():
            tool["name"] = "renamed"
        elif mode == "slow_once_reorder":
            result["tools"] = [tool, tool | {"name": "echo_too"}]
            if (Path(sys.argv[2]) / "calls.log").exists():
                result["tools"].reverse()  # the same tools, in another order after a restart
    elif method == "tools/call" and mode == "bad_once":
        # Record every call; the first one in this workspace gets output that is not a message, after a pause.
        log = Path(sys.argv[2]) / "calls.log"
        first = not log.exists()
        with log.open("a", encoding="utf-8") as calls:
            calls.write(request["params"]["arguments"]["text"] + "\n")
        if first:
            time.sleep(0.3)
            print("not json", flush=True)
            continue
        result = {"content": [{"type": "text", "text": request["params"]["arguments"]["text"]}]}
    elif method == "tools/call" and mode.startswith("slow_once"):
        # #1173: record every call it receives; the first one in this workspace never gets an answer.
        log = Path(sys.argv[2]) / "calls.log"
        first = not log.exists()
        if first and mode == "slow_once_slow_read":
            time.sleep(1)  # slow to read: the first call is not logged, so not answered, for a second
        with log.open("a", encoding="utf-8") as calls:
            calls.write(request["params"]["arguments"]["text"] + "\n")
        if first:
            time.sleep(10)
            continue
        result = {"content": [{"type": "text", "text": request["params"]["arguments"]["text"]}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": request["params"]["arguments"].get("text", "")}],
                  "isError": mode == "tool_error"}
        if mode in ("write", "large_write"):
            text = request["params"]["arguments"]["text"]
            (Path(sys.argv[2]) / "mcp.txt").write_text(text if mode == "write" else "x" * 2**21)
        if mode == "env":
            import os
            result["content"][0]["text"] = os.environ.get("TOKEN", "") + ":" + os.environ.get("DAEMON_SECRET", "")
    elif mode == "timeout":
        time.sleep(10)
        continue
    if mode in ("notification", "noisy"):
        for _ in range(32 if mode == "noisy" else 1):
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": "server", "method": "roots/list"}), flush=True)
    response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
    if mode == "protocol_error":
        response = {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -1, "message": "bad"}}
    elif mode == "id":
        response["id"] = -1
    elif mode == "result":
        response["result"] = []
    elif mode == "malformed":
        print("not json", flush=True)
        continue
    elif mode == "oversize":
        print("x" * 1_000_001, flush=True)
        continue
    elif mode == "nonobject":
        response = []
    print(json.dumps(response), flush=True)
    if mode == "noisy":
        for _ in range(32):
            print(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}), flush=True)
