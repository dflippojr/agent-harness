"""A batch on the harness MCP endpoint has a greatest number of messages, and its answer a greatest size."""

from __future__ import annotations

import asyncio
import json

import pytest

from harness.mcp_server import McpServer, McpTokens

MESSAGES = 32                 # the most messages in a batch
ANSWER_BYTES = 4 * 2**20      # the most bytes in the answer to a batch


class _Endpoint:
    """The endpoint for one session with one tool, recording what it runs."""

    def __init__(self, description: str = "Search", result: str = "found"):
        self.listed = 0
        self.called: list[str] = []
        self._schema = {"type": "function", "function": {"name": "web_search", "description": description,
                                                         "parameters": {"type": "object"}}}
        self._result = result
        tokens = McpTokens()
        self._token = tokens.mint("s1")
        self._server = McpServer(tokens, self._tools, self._call)

    def _tools(self, sid: str) -> list[dict]:
        self.listed += 1
        return [self._schema]

    async def _call(self, sid: str, name: str, args: dict, tool_use_id: str) -> tuple[str, bool]:
        self.called.append(tool_use_id)
        return self._result, True

    def post(self, message) -> tuple[int, str]:
        return self.post_text(json.dumps(message, ensure_ascii=False))

    def post_text(self, body: str) -> tuple[int, str]:
        response = asyncio.run(self._server.handle("s1", {
            "method": "POST", "path": "/mcp", "headers": {"Authorization": f"Bearer {self._token}"}, "body": body}))
        return response["status"], response["body"]

    def batch(self, messages: list) -> tuple[int, str]:
        """The answer to a batch that is already decoded, past the endpoint's own check of its strings."""
        response = asyncio.run(self._server._batch("s1", messages))
        return response["status"], response["body"]


def _rpc(id_, method: str = "ping", **params) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params}


def _call(n: int) -> dict:
    return _rpc(n, "tools/call", name="web_search", arguments={}, _meta={"callId": f"call-{n}"})


@pytest.mark.parametrize("item", [_call(1), _rpc(1, "tools/list"), 0, {"jsonrpc": "2.0", "method": "notifications/x"}],
                         ids=["tools/call", "tools/list", "not a message", "notification"])
def test_a_batch_over_the_limit_gets_one_error_and_runs_nothing(item):
    endpoint = _Endpoint()
    status, body = endpoint.post([item] * (MESSAGES + 1))
    answer = json.loads(body) if body else None
    assert isinstance(answer, dict), f"{len(answer or [])} replies"
    assert (status, answer["id"], answer["error"]["code"]) == (400, None, -32600)
    assert str(MESSAGES) in answer["error"]["message"]
    assert endpoint.called == [] and endpoint.listed == 0


def test_a_batch_at_the_limit_is_answered_message_by_message():
    endpoint = _Endpoint(result="gefunden: \u00fc")
    batch = [_rpc(0, "tools/list"), {"jsonrpc": "2.0", "method": "notifications/x"}, 0, _rpc(3, "nothing/here"),
             *(_call(n) for n in range(4, MESSAGES))]
    status, body = endpoint.post(batch)
    result = {"content": [{"type": "text", "text": "gefunden: \u00fc"}], "isError": False}
    expected = [
        {"jsonrpc": "2.0", "id": 0, "result": {"tools": [
            {"name": "web_search", "description": "Search", "inputSchema": {"type": "object"}}]}},
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}},
        {"jsonrpc": "2.0", "id": 3, "error": {"code": -32601, "message": "method not found: nothing/here"}},
        *({"jsonrpc": "2.0", "id": n, "result": result} for n in range(4, MESSAGES))]
    assert (status, body) == (200, json.dumps(expected, ensure_ascii=False))
    assert endpoint.called == [f"call-{n}" for n in range(4, MESSAGES)]


def test_a_batch_of_notifications_has_no_answer():
    assert _Endpoint().post([{"jsonrpc": "2.0", "method": "notifications/x"}] * MESSAGES) == (202, "")


def _refused(reply: dict) -> bool:
    return "error" in reply and reply["error"]["code"] == -32000


@pytest.mark.parametrize("letter", ["x", "\u20ac", "\x01"], ids=["ascii", "three bytes", "escaped"])
def test_the_answer_to_a_batch_of_tool_lists_has_a_greatest_size(letter):
    endpoint = _Endpoint(description=letter * 300_000)
    status, body = endpoint.post([_rpc(n, "tools/list") for n in range(MESSAGES)])
    assert status == 200 and len(body.encode()) <= ANSWER_BYTES
    replies = json.loads(body)
    assert [r["id"] for r in replies] == list(range(MESSAGES))     # every request is still answered, in order
    whole = [r for r in replies if "result" in r]
    assert whole and all(r["result"]["tools"][0]["description"] == letter * 300_000 for r in whole)
    assert replies[:len(whole)] == whole and all(_refused(r) for r in replies[len(whole):])
    assert endpoint.listed == len(whole) + 1    # nothing is built after the first reply that does not fit


def test_no_tool_runs_once_the_answer_to_a_batch_is_full():
    endpoint = _Endpoint(result="x" * 1_000_000)
    _, body = endpoint.post([_call(n) for n in range(MESSAGES)])
    assert len(body.encode()) <= ANSWER_BYTES
    replies = json.loads(body)
    whole = [r["id"] for r in replies if "result" in r]
    assert whole == [0, 1, 2, 3][:len(whole)] and len(whole) >= 3
    dropped, *rest = replies[len(whole):]
    assert endpoint.called == [f"call-{n}" for n in range(len(whole) + 1)]
    # The call whose result did not fit has run, and its error says so; the others did not run.
    assert _refused(dropped) and "may have run" in dropped["error"]["message"]
    assert all(_refused(r) and "was not run" in r["error"]["message"] for r in rest)


def test_long_ids_do_not_take_the_answer_past_its_size():
    endpoint = _Endpoint(description="x" * 3_900_000)
    long_id = "i" * 100_000
    _, body = endpoint.post([_rpc(0, "tools/list"), *(_rpc(long_id) for _ in range(MESSAGES - 1))])
    assert len(body.encode()) <= ANSWER_BYTES
    replies = json.loads(body)
    assert len(replies) == MESSAGES and "result" in replies[0]
    assert _refused(replies[-1]) and replies[-1]["id"] is None    # an id too long to repeat in an error is left out


@pytest.mark.parametrize("before", [2, 1], ids=["after the answer is full", "its own reply does not fit"])
def test_an_id_that_is_not_utf_8_does_not_lose_the_answer(before):
    endpoint = _Endpoint(result="x" * 3_000_000)
    status, body = endpoint.batch([*(_call(n) for n in range(before)), {**_call(before), "id": "\ud800"}])
    assert status == 200 and len(body.encode()) <= ANSWER_BYTES
    replies = json.loads(body)
    assert [r["id"] for r in replies] == [*range(before), None]
    assert "result" in replies[0] and all(_refused(r) for r in replies[1:])
    assert endpoint.called == ["call-0", "call-1"]


def test_the_endpoint_refuses_such_an_id_before_any_message_runs():
    endpoint = _Endpoint()
    status, body = endpoint.post_text(json.dumps([_call(0), {**_call(1), "id": "\ud800"}]))
    assert (status, json.loads(body)["error"]["code"]) == (400, -32700)
    assert endpoint.called == []


def test_a_message_sent_on_its_own_is_answered_whole():
    description = "x" * (ANSWER_BYTES + 1)
    endpoint = _Endpoint(description=description)
    status, body = endpoint.post(_rpc(1, "tools/list"))
    assert status == 200 and json.loads(body)["result"]["tools"][0]["description"] == description
