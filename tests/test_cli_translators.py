"""Each hosted backend's translator replays a recorded transcript into the neutral events (#991).

A translator is pure: these tests feed it a transcript and compare what it returns, with no Manager, no database and
no Docker. A change in a vendor's stream format shows up here as a fixture diff, not as a runtime surprise.
"""
from __future__ import annotations

import json
from pathlib import Path

from harness.backends.claude import ClaudeTranslator
from harness.backends.codex import ELICITATION, CodexTranslator
from harness.backends.cursor import CursorTranslator
from harness.backends.events import (Assistant, Delta, Error, PermissionRequest, RateLimits, Result, Session, ToolCall,
                                     ToolResult)
from harness.backends.print_mode import PrintModeTranslator
from harness.cli_backends import OpencodeJsonl

FIXTURES = Path(__file__).parent / "fixtures"


def replay(translator, records) -> list:
    return [event for record in records for event in translator.translate(record)]


def jsonl(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in jsonl(path)]


# --- config-declared print mode (#168): OpenCode 1.18.30, recorded from the real CLI ------------------------------

OPENCODE = FIXTURES / "opencode_1.18.30"
OPENCODE_SESSION = "ses_f5f0271e7ffeGkAS0Wj99tPl6U"


def test_print_mode_replays_the_recorded_opencode_turn():
    lines = jsonl(OPENCODE / "opencode_turn.jsonl")
    events = replay(PrintModeTranslator(OpencodeJsonl(), "opencode"),
                    [*lines, "not json at all", {"type": "exit", "code": 0, "stderr": ""}])
    assert {e.id for e in events if isinstance(e, Session)} == {OPENCODE_SESSION}  # every record names it
    glob_input, edit_input = (json.loads(lines[i])["part"]["state"]["input"] for i in (1, 4))
    answer = json.loads(lines[7])["part"]["text"]
    assert [e for e in events if not isinstance(e, Session)] == [
        Assistant(tool_calls=(ToolCall("bG4c73rzW6TxoM3AQVeDJlVpcCu1YA4o", "glob", glob_input),)),
        ToolResult("bG4c73rzW6TxoM3AQVeDJlVpcCu1YA4o", "glob", True, "No files found"),
        Assistant(tool_calls=(ToolCall("S9z9KNPXeemwjsYd1guCsTY0R9HM4fbU", "edit", edit_input),)),
        ToolResult("S9z9KNPXeemwjsYd1guCsTY0R9HM4fbU", "edit", False,
                   json.loads(lines[4])["part"]["state"]["error"]),
        Delta("content", answer),
        Result(answer=answer, turns=3, show_answer=True),  # three model steps; usage is not reported
    ]


def test_print_mode_error_record_and_failed_exit_are_errors():
    translator = PrintModeTranslator(OpencodeJsonl(), "opencode")
    errors = [e for e in replay(translator, jsonl(OPENCODE / "opencode_error.jsonl")) if isinstance(e, Error)]
    assert len(errors) == 1 and errors[0].message.startswith("opencode: ContextOverflowError: ")
    assert translator.translate({"type": "exit", "code": 3, "stderr": "llama-server went away"}) == [
        Error("opencode exited with code 3: llama-server went away")]
    assert translator.translate({"type": "exit", "code": 1, "stderr": ""}) == [Error("opencode exited with code 1")]


# --- Claude Code 2.1.272: stream-json (assembled from the verified protocol; see the fixture's README) --------------

CLAUDE = FIXTURES / "claude_code_2.1.272"


# What the owner reads on the card of each request in the recorded turns.
BASH_CARD = """\
▸ Tool: Bash
▸ Command: python -m pytest -q
▸ Description, written by the model: Run the test suite"""
PATCH_CARD = """\
▸ Update: src/settings.py
▸ Diff (3 lines):
    @@ -1 +1 @@
    -RETRIES = 1
    +RETRIES = 3⏎
▸ Reason from Codex: Raise the retry count"""
SEARCH_CARD = """\
▸ Tool: mcp__harness__web_search
▸ Arguments (3 lines):
    {
      "query": "pytest 9 changelog"
    }
▸ Message from Codex: Allow the harness MCP server to run tool "web_search"?"""


def test_claude_replays_a_turn_with_a_permission_request_a_tool_error_and_rate_limits():
    turn = records(CLAUDE / "turn.jsonl")
    sid, bash, read = turn[0]["session_id"], turn[6]["message"]["content"][0], turn[9]["message"]["content"][0]
    limits, result = turn[11]["rate_limit_info"], turn[-1]
    answer = result["result"]
    assert replay(ClaudeTranslator(), turn) == [
        Session(sid),
        # the thinking delta carries `thinking`, not `text`: nothing streams for it (as before #991)
        Delta("content", "I'll run the test suite first."),
        Assistant("I'll run the test suite first."),
        Assistant(tool_calls=(ToolCall(bash["id"], "Bash", bash["input"]),)),
        PermissionRequest(turn[7]["request_id"], "Bash", bash["input"], bash["id"], BASH_CARD, shown=True),
        ToolResult(bash["id"], "Bash", True, turn[8]["message"]["content"][0]["content"]),
        Assistant(tool_calls=(ToolCall(read["id"], "Read", read["input"]),)),
        ToolResult(read["id"], "Read", False, "<tool_use_error>File does not exist.</tool_use_error>"),
        RateLimits(limits, limit_reached=False, resets_at=1795046400.0, billing=True, window=7 * 86400.0),
        Delta("content", "All 3 tests pass."),
        Assistant(answer),
        Result(answer=answer, usage=result["usage"], turns=4, cost=0.1234, subtype="success"),
    ]


def test_claude_rejected_limit_and_rate_limited_result_reach_the_limit():
    limit = records(CLAUDE / "limit.jsonl")
    events = replay(ClaudeTranslator(), limit)
    assert events[0] == Session(limit[0]["session_id"])
    assert events[1] == RateLimits(limit[1]["rate_limit_info"], limit_reached=True, resets_at=1794819600.0,
                                   billing=True, window=5 * 3600.0)
    assert events[2].is_error and events[2].limit_reached and events[2].subtype == "success"
    assert (events[2].resets_at, events[2].window) == (1794819600.0, 5 * 3600.0)
    # A failed result that isn't about a limit fails the run instead
    failed = ClaudeTranslator().translate({"type": "result", "subtype": "error_during_execution", "is_error": True,
                                           "result": "tool crashed", "num_turns": 1})
    assert failed == [Result(answer="tool crashed", turns=1, is_error=True, subtype="error_during_execution")]


def test_claude_skips_what_is_not_a_session_event():
    translator = ClaudeTranslator()
    assert translator.translate({"type": "control_request", "request_id": "r1",
                                 "request": {"subtype": "hook_callback"}}) == []
    assert translator.translate({"type": "system", "subtype": "init"}) == []  # no session id yet
    assert translator.translate({"type": "user", "message": {"content": "a plain user message"}}) == []
    assert translator.translate("not a record") == []


# --- Codex 0.154.0: app-server JSON-RPC (assembled from the protocol notes; see the fixture's README) ---------------

CODEX = FIXTURES / "codex_0.154.0"


def test_codex_replays_a_turn_with_each_kind_of_approval_tool_errors_and_rate_limits():
    turn = records(CODEX / "turn.jsonl")
    thread = turn[0]["params"]["thread"]["id"]
    cmd, patch, mcp = (turn[i]["params"]["item"] for i in (4, 7, 10))
    run = {"command": cmd["command"], "cwd": "/workspace"}
    diff = patch["changes"][0]["diff"]
    edit = {"file_paths": ["/workspace/src/settings.py"], "patch": diff,
            "changes": [{"path": patch["changes"][0]["path"], "kind": "update", "diff_lines": len(diff.split("\n"))}]}
    search = {"query": "pytest 9 changelog"}
    answer = turn[15]["params"]["item"]["text"]
    windows = {"five_hour": {"utilization": 0.34, "resetsAt": 1794819600},
               "seven_day": {"utilization": 0.61, "resetsAt": 1795046400}}
    limits = {**turn[13]["params"]["rateLimits"], "status": "allowed", "unifiedWindows": windows,
              "rateLimitType": "seven_day", "utilization": 0.61, "resetsAt": 1795046400.0}
    assert replay(CodexTranslator(), turn) == [
        Session(thread),
        # the response to the harness's turn/start, and turn/started, are the transport's: no events
        Delta("reasoning", "Running the tests"),
        Assistant(tool_calls=(ToolCall(cmd["id"], "exec_command", run),)),
        PermissionRequest(0, "exec_command", run, cmd["id"], f"▸ Command: {cmd['command']}\n▸ Folder: /workspace\n"
                          "▸ Reason from Codex: Run the test suite", shown=True),
        ToolResult(cmd["id"], "exec_command", True, "...\n3 passed in 0.42s\n", 1.82),
        Assistant(tool_calls=(ToolCall(patch["id"], "apply_patch", edit),)),
        PermissionRequest(1, "apply_patch", edit, patch["id"], PATCH_CARD, shown=True),
        ToolResult(patch["id"], "apply_patch", False, edit["patch"]),  # declined
        Assistant(tool_calls=(ToolCall(mcp["id"], "mcp__harness__web_search", search),)),
        PermissionRequest(2, "mcp__harness__web_search", search, mcp["id"], SEARCH_CARD, shown=True),
        ToolResult(mcp["id"], "mcp__harness__web_search", False, "search backend unavailable", 0.24),
        RateLimits(limits, limit_reached=False, resets_at=1795046400.0, window=7 * 86400.0),  # the longest window decides
        Delta("content", "The 3 tests pass."),
        Assistant(answer),
        Result(answer=answer, turns=1, subtype="success", usage={
            "input_tokens": 9050, "output_tokens": 260, "cached_input_tokens": 8192, "reasoning_output_tokens": 96}),
    ]


def test_codex_reached_limit_and_usage_limit_failure_reach_the_limit():
    limit = records(CODEX / "limit.jsonl")
    events = replay(CodexTranslator(), limit)
    assert events[0] == Session(limit[0]["params"]["thread"]["id"])
    assert isinstance(events[1], RateLimits) and events[1].limit_reached and events[1].info["status"] == "rejected"
    five_hours = {"resets_at": 1794819600.0, "window": 5 * 3600.0}      # used up, and the week is not
    assert {"resets_at": events[1].resets_at, "window": events[1].window} == five_hours
    error = json.dumps(limit[3]["params"]["turn"]["error"], ensure_ascii=False)
    assert events[2] == Result(answer=error, turns=1, is_error=True, subtype="failed", limit_reached=True, **five_hours, usage={
        "input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0, "reasoning_output_tokens": 0})


def test_codex_without_an_environment_stops_on_a_built_in_tool():
    command = {"method": "item/started", "params": {"item": {"type": "commandExecution", "id": "c1", "command": "ls"}}}
    assert CodexTranslator().translate(command) == [
        Assistant(tool_calls=(ToolCall("c1", "exec_command", {"command": "ls", "cwd": ""}),))]
    assert CodexTranslator("tools_only").translate(command) == [
        Error("Codex used a built-in tool (commandExecution) in an App-tools-only session; stopped")]
    other_server = {"method": "item/completed", "params": {"item": {
        "type": "mcpToolCall", "id": "c2", "server": "github", "tool": "list_issues", "status": "completed"}}}
    assert CodexTranslator("split").translate(other_server) == [
        Error("Codex used a built-in tool (mcpToolCall) in a split-mode session; stopped")]


def test_codex_elicitation_binds_once_and_a_form_is_not_decidable():
    translator = CodexTranslator()
    started = {"method": "item/started", "params": {"item": {
        "type": "mcpToolCall", "id": "c1", "server": "harness", "tool": "web_search", "status": "inProgress",
        "arguments": {"query": "q"}}}}
    ask = {"id": 5, "method": ELICITATION, "params": {"serverName": "harness", "message": "Allow?", "_meta": {
        "codex_approval_kind": "mcp_tool_call", "tool_params": {"query": "q"}}}}
    translator.translate(started)
    assert translator.translate(ask) == [
        PermissionRequest(5, "mcp__harness__web_search", {"query": "q"}, "c1", "▸ Tool: mcp__harness__web_search\n"
                          '▸ Arguments (3 lines):\n    {\n      "query": "q"\n    }\n▸ Message from Codex: Allow?',
                          shown=True)]
    assert translator.translate({**ask, "id": 6}) == [PermissionRequest(6, "", {}, decidable=False)]  # asked already
    form = {"id": 7, "method": ELICITATION, "params": {"serverName": "harness", "mode": "form", "_meta": {}}}
    assert translator.translate(form) == [PermissionRequest(7, "", {}, decidable=False)]


# --- Cursor Agent 2026.10.01: print-mode stream-json (assembled; see the fixture's README) -----------------------
# Cursor asks the host nothing (it runs with --force) and reports no rate limits: a limit is a failed result.

CURSOR = FIXTURES / "cursor_agent_2026.10.01"


def test_cursor_replays_a_turn_with_a_tool_error_and_the_aggregate_answer():
    turn = records(CURSOR / "turn.jsonl")
    shell, read = turn[6]["call_id"], turn[8]["call_id"]
    shell_args, read_args = turn[6]["tool_call"]["shellToolCall"]["args"], turn[8]["tool_call"]["readToolCall"]["args"]
    success = turn[7]["tool_call"]["shellToolCall"]["result"]["success"]
    error = turn[9]["tool_call"]["readToolCall"]["result"]["error"]
    answer = turn[-1]["result"]
    assert replay(CursorTranslator(), turn) == [
        Session(turn[0]["session_id"]),
        Delta("reasoning", "Run the tests first."),
        Delta("content", "I'll run "),
        Delta("content", "the tests."),
        Assistant(tool_calls=(ToolCall(shell, "shellToolCall", shell_args),)),
        ToolResult(shell, "shellToolCall", True, json.dumps(success, ensure_ascii=False)),
        Assistant(tool_calls=(ToolCall(read, "readToolCall", read_args),)),
        ToolResult(read, "readToolCall", False, json.dumps(error, ensure_ascii=False)),
        Delta("content", "All 3 tests pass."),
        # the untimestamped aggregate is kept as the answer, not streamed twice; the result shows it
        Result(answer=answer, turns=1, subtype="success", show_answer=True, usage={
            "input_tokens": 512, "cache_read_input_tokens": 4096, "cache_creation_input_tokens": 512,
            "output_tokens": 240}),
    ]


def test_cursor_adds_up_usage_turns_and_cost_over_the_session_turns():
    translator = CursorTranslator()
    first = translator.translate(records(CURSOR / "turn.jsonl")[-1])[0]
    second = translator.translate({"type": "result", "subtype": "success", "is_error": False, "result": "",
                                   "usage": {"inputTokens": 10, "outputTokens": 1}, "total_cost_usd": 0.5})[0]
    assert (second.turns, second.usage["output_tokens"], second.usage["input_tokens"], second.cost) == (2, 241, 522, 0.5)
    assert second.answer == first.answer  # a result without text keeps the answer so far


def test_cursor_usage_limit_result_reaches_the_limit():
    limit = records(CURSOR / "limit.jsonl")
    events = replay(CursorTranslator(), limit)
    assert events[0] == Session(limit[0]["session_id"])
    assert events[1].is_error and events[1].limit_reached and events[1].answer == limit[1]["result"]
    assert not CursorTranslator().translate({"type": "result", "is_error": True, "result": "model crashed"})[0].limit_reached
