"""Request bodies the daemon parses by hand get the route's own 4xx, never a 500 (#965, following #930).

Two checks:
- every route that reads its JSON body by hand answers a set of malformed or deeply nested bodies exactly as it answers
  a plain non-JSON body (same status, same error code), with nothing changed;
- an audit of the source finds every request-body JSON parse in `harness/` and `harness_modules/` and requires that it
  catches the #930 failure set (`ValueError` and `RecursionError`), so a new hand-parsed route is held to it too.

Synthetic data only: made-up members, names and verifiers generated here."""
from __future__ import annotations

import ast
import asyncio
import json
import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import pairing_requests as pr
from test_hub_claim import CLAIM, _audit, _host
from test_household import ALICE, H
from harness.mcp_server import McpRelay
from test_mcp_server import _request as _mcp_request, _server as _mcp_server
from test_member_keys import CANARY, KEYS, setup

ROOT = Path(__file__).resolve().parent.parent
DEEP = 100_000   # the #930 shape: deep enough that the parser itself gives up
DEPTHS = (500, 900, 1400, 5000, DEEP)   # some parse fine and reach the route's code; the deepest never parse

HOSTILE_BODIES = {  # the #930 table: each is a body json.loads rejects or that isn't an object
    "nested arrays": b"[" * DEEP + b"]" * DEEP,
    "nested objects": b'{"a":' * DEEP + b"1" + b"}" * DEEP,
    "unterminated nesting": b"[" * DEEP,
    "not JSON": b"invalid",
    "invalid UTF-8": b'{"a": "\xff\xfe"}',
    "huge integer": b'{"a": ' + b"9" * 5000 + b"}",
    "array": b"[1]",
    "string": b'"text"',
    "null": b"null",
}


def _nested(depth: int) -> bytes:
    return b"[" * depth + b"]" * depth


def _hostile(fields: tuple[str, ...], base: bytes) -> dict[str, bytes]:
    """The #930 table plus, for each field the route reads, a value nested at each depth in DEPTHS and a string holding
    an unpaired surrogate (escaped, or as its UTF-8 bytes), and an object key holding one."""
    bodies = dict(HOSTILE_BODIES)
    for field in fields:
        for depth in DEPTHS:
            bodies[f"{field} nested {depth}"] = b"{" + base + b'"' + field.encode() + b'":' + _nested(depth) + b"}"
        bodies[f"{field} unpaired surrogate"] = b"{" + base + b'"' + field.encode() + b'": "x\\ud800"}'
        bodies[f"{field} surrogate bytes"] = b"{" + base + b'"' + field.encode() + b'": "\xed\xa0\x80"}'
    bodies["unpaired surrogate in a key"] = b"{" + base + b'"\\udc00": 1}'
    return bodies


def _answer(response) -> tuple[int, str]:
    try:
        body = response.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    return response.status_code, error.get("code", "") if isinstance(error, dict) else ""


def _app_headers(client) -> dict:
    app = client.post("/keys", json={"name": "planner", "kind": "app", "scopes": ["sessions"]})
    assert app.status_code == 201, app.text
    return {"Authorization": f"Bearer {app.json()['key']}"}


def _pending_hub_request(client) -> str:
    verifier = secrets.token_urlsafe(48)
    asked = client.post("/api/v1/pair/requests", json={"name": "Example Hub", "kind": "hub",
                                                        "code_challenge": pr.challenge_of(verifier)})
    assert asked.status_code == 201, asked.text
    return asked.json()["id"]


def _owner_keys(m) -> int:
    return len(m.db.listed_api_keys())


# Each route: (method, path, headers, the fields it reads, the fixed fields sent beside the nested one, the baseline
# body and what it answers, and a check that nothing changed). Built inside the household so ids and keys are real.
def _member_key_set(client, m, ids):
    return dict(method="PUT", path=f"{KEYS}/claude", headers=H(ALICE), fields=("key",), base=b"",
                baseline=b"invalid", unchanged=lambda: not m.member_keys.has(ids[ALICE], "claude"))


def _end_user_login_code(client, m, _ids):
    return dict(method="POST", path="/api/v1/end-users/dana/logins/claude/no-such-attempt/code",
                headers=_app_headers(client), fields=("code",), base=b"", baseline=b"invalid",
                unchanged=lambda: True)


def _pairing_token(client, m, _ids):
    rid = _pending_hub_request(client)
    return dict(method="POST", path=f"/api/v1/pair/requests/{rid}/token", headers={}, fields=("code_verifier",),
                base=b"", baseline=b"invalid",
                unchanged=lambda: m.db.credentials.get_pairing_request(rid)["state"] == "pending")


def _hub_claim_approve(client, m, _ids):
    rid = _pending_hub_request(client)
    return dict(method="POST", path=f"{CLAIM}/requests/{rid}/approve", headers=_host(m), fields=("match",),
                base=b"", baseline=b"invalid", audited="hub.claim.approve",
                unchanged=lambda: m.db.credentials.get_pairing_request(rid)["state"] == "pending")


def _hub_claim_release(client, m, _ids):
    return dict(method="POST", path=f"{CLAIM}/release", headers=_host(m), fields=("confirm",), base=b"",
                baseline=b"invalid", audited="hub.release", unchanged=lambda: True)


def _create_key(client, m, _ids):
    before = _owner_keys(m)
    # A body that names no key is the spec's own 400 (`invalid_request`); a malformed body gets the same answer.
    return dict(method="POST", path="/keys", headers={}, fields=("name", "scopes", "origins", "catalog_app_id"),
                base=b'"name": "probe", ', baseline=b"{}", audited="key.create",
                unchanged=lambda: _owner_keys(m) == before)


ROUTES = {
    "apps: PUT /api/v1/me/api-keys/{backend}": _member_key_set,
    "apps: POST /api/v1/end-users/{end_user}/logins/{backend}/{attempt_id}/code": _end_user_login_code,
    "pairing_requests: POST /api/v1/pair/requests/{rid}/token": _pairing_token,
    "hub_claim: POST /hub-claim/requests/{rid}/approve": _hub_claim_approve,
    "hub_claim: POST /hub-claim/release": _hub_claim_release,
    "api: POST /keys": _create_key,
}


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_hostile_bodies_get_the_routes_own_4xx(tmp_path, monkeypatch, route):
    """#965: each hand-parsed route answers every hostile body as it answers a plain malformed one, never with a 5xx,
    and changes nothing. Routes that audit a bad body (Hub claim, key creation) write an `invalid_request` row for it."""
    with setup(tmp_path, monkeypatch) as (owner_client, m, ids):
        spec = ROUTES[route](owner_client, m, ids)
        # Not entered: the household's own client already started the app. This one reports a server error as a
        # 500 instead of raising it, so the test sees what a caller would.
        client = TestClient(owner_client.app, raise_server_exceptions=False)
        if "audited" in spec:
            denied_before = len(_audit(owner_client, spec["audited"], outcome="denied"))

        def send(content: bytes):
            return client.request(spec["method"], spec["path"], headers={**spec["headers"],
                                  "Content-Type": "application/json"}, content=content)

        expected = _answer(send(spec["baseline"]))
        assert 400 <= expected[0] < 500 and expected[1], (route, expected)
        bodies = _hostile(spec["fields"], spec["base"])
        wrong = {name: (r.status_code, r.text[:120]) for name, content in bodies.items()
                 if _answer(r := send(content)) != expected}
        assert wrong == {}, f"expected {expected} for every body"
        assert spec["unchanged"]()
        if "audited" in spec:
            rows = _audit(owner_client, spec["audited"], outcome="denied")
            assert len(rows) - denied_before == len(bodies) + 1   # each hostile body, and the baseline
            assert {r["metadata"]["reason"] for r in rows} == {"invalid_request"}


def test_valid_bodies_still_work(tmp_path, monkeypatch):
    """No change for a well-formed body: a member stores a key, the owner mints one, a Hub's request is approved."""
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        assert client.put(f"{KEYS}/claude", json={"key": CANARY}, headers=H(ALICE)).status_code == 200
        assert m.member_keys.has(ids[ALICE], "claude")
        made = client.post("/keys", json={"name": "probe", "scopes": ["inference"]})
        assert made.status_code == 201 and made.json()["key"], made.text
        verifier = secrets.token_urlsafe(48)
        asked = client.post("/api/v1/pair/requests", json={"name": "Example Hub", "kind": "hub",
                                                            "code_challenge": pr.challenge_of(verifier)}).json()
        approved = client.post(f"{CLAIM}/requests/{asked['id']}/approve", headers=_host(m),
                               json={"match": asked["match_code"]})
        assert approved.status_code == 200, approved.text
        assert client.post(f"/api/v1/pair/requests/{asked['id']}/token",
                           json={"code_verifier": verifier}).status_code == 201


def test_hostile_mcp_bodies_get_a_json_rpc_error_not_a_500():
    """The MCP endpoint (`POST /mcp`, relayed to McpServer.handle) parses its body by hand too. A body the parser
    rejects is the same 400 parse error as any non-JSON body. One that parses but nests deeply gets an ordinary JSON-RPC
    answer: handle never raises (the relay would answer 500) and the reply always encodes."""
    async def run():
        tokens, server = _mcp_server([])
        token = tokens.mint("s1")

        async def send(body: str) -> tuple[int, int | str | None]:
            response = await server.handle("s1", _mcp_request(token, body))
            json.dumps({"id": 1, **response})   # what the relay writes back
            reply = json.loads(response["body"]) if response["body"] else None
            first = reply[0] if isinstance(reply, list) and reply else reply
            first = first or {}
            return response["status"], first["error"]["code"] if "error" in first else (
                "result" if "result" in first else None)

        def deep(n: int) -> str:
            return "[" * n + "]" * n

        parse_error = await send("invalid")
        assert parse_error == (400, -32700)
        unparsable = {name: body.decode("utf-8") for name, body in HOSTILE_BODIES.items()
                      if name in ("nested arrays", "nested objects", "unterminated nesting", "huge integer")}
        wrong = {name: got for name, body in unparsable.items() if (got := await send(body)) != parse_error}
        for depth in DEPTHS:
            for name, body in {
                "batch": deep(depth),
                "id": '{"jsonrpc":"2.0","method":"ping","id":' + deep(depth) + "}",
                "method": '{"jsonrpc":"2.0","id":1,"method":' + deep(depth) + "}",
                "params": '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":' + deep(depth) + "}",
            }.items():
                got = await send(body)
                if got[0] >= 500 or got[1] is None:   # an ordinary JSON-RPC reply (error or result), never a 5xx
                    wrong[f"{name} nested {depth}"] = got
        assert wrong == {}
        # JSON-RPC ids are a string, a number or null: a nested id is refused, not echoed back.
        refused = await server.handle("s1", _mcp_request(token, '{"jsonrpc":"2.0","method":"ping","id":[[1]]}'))
        assert json.loads(refused["body"]) == {"jsonrpc": "2.0", "id": None,
                                               "error": {"code": -32600, "message": "invalid request"}}
        ok = await server.handle("s1", _mcp_request(token, {"jsonrpc": "2.0", "id": "a-1", "method": "ping"}))
        assert ok["status"] == 200 and json.loads(ok["body"])["id"] == "a-1"
    asyncio.run(run())


def _python_nested(depth: int) -> list:
    """A list nested `depth` deep, built without recursion: the value a parser that accepts any depth would hand over."""
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize("depth", DEPTHS)
def test_mcp_never_formats_a_nested_value_from_the_request(depth):
    """Whatever depth the JSON parser accepts (newer Pythons parse deeper), a parsed MCP request whose method, tool
    name or call ids hold a nested value gets an ordinary JSON-RPC reply: nothing str()s or formats that value."""
    from harness.mcp_server import CODEX_CALL_META, TOOL_USE_META

    async def run():
        calls: list = []
        tokens, server = _mcp_server(calls)
        deep = _python_nested(depth)
        replies = {
            "method": await server._rpc("s1", {"jsonrpc": "2.0", "id": 1, "method": deep}),
            "tool name": await server._rpc("s1", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                  "params": {"name": deep, "arguments": {}}}),
            "protocol version": await server._rpc("s1", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                         "params": {"protocolVersion": deep}}),
        }
        for key in (TOOL_USE_META, CODEX_CALL_META):
            replies[key] = await server._rpc("s1", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "web_search", "arguments": {"query": "q"}, "_meta": {key: deep}}})
        for reply in replies.values():
            json.dumps(reply)
        assert replies["method"]["error"]["code"] == -32600
        assert replies["tool name"]["result"]["isError"] is True
        assert "result" in replies["protocol version"]
        assert [c[3] for c in calls] == ["", ""]   # a nested call id is dropped, the call itself still runs
    asyncio.run(run())


def test_a_deeply_nested_relay_line_is_dropped():
    """The relay's stdout reader (McpRelay._on_line) drops a line it cannot parse, deep nesting included, rather
    than raising on the relay's reader."""
    relay = McpRelay(session_id="abc", backend=None, server=None)
    for name, line in HOSTILE_BODIES.items():
        assert relay._on_line(line.decode("utf-8", "replace")) is None, name
    assert relay._tasks == set()


# --- class-level check: every request-body JSON parse catches the #930 failure set ---------------------------------

FAILURE_SET = {"ValueError", "RecursionError"}
SHARED_GUARD = "BODY_PARSE_ERRORS"   # harness.request_body's tuple of the failure set
HELPER = "json_body"                 # harness.request_body's guarded `await request.json()`
CHECKED_LOADS = "loads_body"         # harness.request_body's `json.loads` that refuses unpaired surrogates
DECODES = ("json.loads", CHECKED_LOADS)   # what parses a raw body read, as far as the failure-set guard goes
# Request bodies a function may still decode with a plain `json.loads`: none. (`McpRelay._on_line` decodes the relay's
# own stdout framing, not a request body; it takes no request, so the audit does not count it.)
RAW_LOADS_ALLOWED: set[tuple[str, str]] = set()
# Every hand-parsed request body known when #965 landed. The audit must find each one (directly or through the
# shared helper), so a refactor that hides a parse from it fails here instead of passing by finding nothing.
KNOWN_SITES = {
    ("harness/apps.py", "api_member_key_set"),
    ("harness/apps.py", "submit_end_user_login_code"),
    ("harness/pairing_requests.py", "redeem_pairing_request"),
    ("harness/hub_claim.py", "_parse"),
    ("harness/api.py", "create_key"),
    ("harness_modules/endpoint/service.py", "_parse_body"),
    ("harness/mcp_server.py", "handle"),   # the relayed `POST /mcp` body, a dict named `request`
}


def _is_request_annotation(node) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "Request"
    if isinstance(node, ast.Attribute):
        return node.attr == "Request"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split(".")[-1] == "Request"
    return False


def _caught(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"BaseException"}
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    nodes = [n.value if isinstance(n, ast.Starred) else n for n in nodes]   # (*BODY_PARSE_ERRORS, Other)
    names = {n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else "" for n in nodes}
    return names | (FAILURE_SET if SHARED_GUARD in names else set())


class _BodyParses(ast.NodeVisitor):
    """Finds, per function with a `Request` parameter: `<request>.json()`, `json.loads(...)`, `<request>.body()` and
    calls to the shared helper, each with whether an enclosing `try` catches the whole failure set."""

    def __init__(self, path: str):
        self.path = path
        self.functions: list[tuple[str, set[str]]] = []   # (name, request parameter names)
        self.tries: list[set[str]] = []                   # handler names of each enclosing try body
        self.parses: list[tuple[str, str, int, bool]] = []   # (function, kind, line, guarded)
        self.reads: list[tuple[str, int]] = []                # raw body reads: (function, line)

    def _function(self, node):
        args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
        # A `Request`, or anything named `request`/`req` (an unannotated helper, the MCP relay's request dict).
        params = {a.arg for a in args if a.arg in ("request", "req")
                  or (a.annotation is not None and _is_request_annotation(a.annotation))}
        self.functions.append((node.name, params))
        saved, self.tries = self.tries, []
        self.generic_visit(node)
        self.tries = saved
        self.functions.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def visit_Try(self, node):
        caught = set().union(*(_caught(h) for h in node.handlers))
        self.tries.append(caught)
        for child in node.body:
            self.visit(child)
        self.tries.pop()
        for child in [*node.handlers, *node.orelse, *node.finalbody]:
            self.visit(child)

    visit_TryStar = visit_Try

    def _guarded(self) -> bool:
        caught = set().union(*self.tries) if self.tries else set()
        return FAILURE_SET <= caught or bool(caught & {"Exception", "BaseException"})

    def visit_Call(self, node):
        if self.functions and (params := self.functions[-1][1]):
            name = self.functions[-1][0]
            func = node.func
            on_request = (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                          and func.value.id in params)
            if on_request and func.attr == "json":
                self.parses.append((name, "request.json()", node.lineno, self._guarded()))
            elif on_request and func.attr == "body":
                self.reads.append((name, node.lineno))
            elif (isinstance(func, ast.Attribute) and func.attr in ("loads", "load")
                  and isinstance(func.value, ast.Name) and func.value.id == "json"):
                self.parses.append((name, "json.loads", node.lineno, self._guarded()))
            elif (isinstance(func, ast.Name) and func.id == CHECKED_LOADS) or (
                    isinstance(func, ast.Attribute) and func.attr == CHECKED_LOADS):
                self.parses.append((name, CHECKED_LOADS, node.lineno, self._guarded()))
            elif (isinstance(func, ast.Name) and func.id == HELPER) or (
                    isinstance(func, ast.Attribute) and func.attr == HELPER):
                self.parses.append((name, HELPER, node.lineno, True))
        self.generic_visit(node)


def _scan() -> tuple[list[tuple[str, str, str, int, bool]], list[tuple[str, str, int]]]:
    parses, reads = [], []
    for top in ("harness", "harness_modules"):
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            visitor = _BodyParses(rel)
            visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=rel))
            parses += [(rel, *p) for p in visitor.parses]
            reads += [(rel, *r) for r in visitor.reads]
    return parses, reads


def test_every_request_body_parse_catches_the_930_failure_set():
    """Escaped-defect class check (#965): a request-body JSON parse that catches only `ValueError` lets a deeply nested
    body's `RecursionError` become a 500. Every parse in a function that takes a `Request` must sit in a `try` that
    catches `ValueError` and `RecursionError` (or use the shared helper), and every raw body read must be parsed
    under that guard in the same function."""
    from harness.request_body import BODY_PARSE_ERRORS   # the audit trusts this name, so check what it holds
    assert {e.__name__ for e in BODY_PARSE_ERRORS} == FAILURE_SET
    parses, reads = _scan()
    unguarded = [f"{path}:{line} {fn}: {kind}" for path, fn, kind, line, guarded in parses if not guarded]
    assert unguarded == [], "request-body parses that don't catch ValueError and RecursionError"
    guarded_in = {(path, fn) for path, fn, kind, _line, guarded in parses if kind in DECODES and guarded}
    unparsed = [f"{path}:{line} {fn}" for path, fn, line in reads if (path, fn) not in guarded_in]
    assert unparsed == [], "raw request-body reads with no guarded decode in the same function"
    found = {(path, fn) for path, fn, *_ in parses}
    assert KNOWN_SITES <= found, f"the audit no longer sees {sorted(KNOWN_SITES - found)}"


def test_every_request_body_is_decoded_with_loads_body():
    """A request body decoded with a plain `json.loads` lets a string holding an unpaired surrogate through to be stored
    or forwarded: every hand-read body decodes with `loads_body` (or `json_body`, which uses it). `<request>.json()`
    counts too, because every route's request decodes with `loads_body` (harness/body_limit.py)."""
    parses, _reads = _scan()
    raw = {(path, fn) for path, fn, kind, *_ in parses if kind == "json.loads"}
    assert raw == RAW_LOADS_ALLOWED, "request bodies decoded with json.loads instead of loads_body"
    found = {(path, fn) for path, fn, *_ in parses}
    assert KNOWN_SITES <= found, f"the audit no longer sees {sorted(KNOWN_SITES - found)}"


def test_the_audit_flags_a_parse_that_catches_only_value_error():
    """The audit itself: the #930 shape is flagged, the fixed shapes pass."""
    def scan(source: str) -> list[bool]:
        visitor = _BodyParses("example.py")
        visitor.visit(ast.parse(source))
        return [guarded for *_rest, guarded in visitor.parses]

    old = "async def f(request: Request):\n    try:\n        return await request.json()\n    except ValueError:\n        pass\n"
    assert scan(old) == [False]
    assert scan(old.replace("except ValueError", "except (ValueError, RecursionError)")) == [True]
    assert scan(old.replace("except ValueError", "except BODY_PARSE_ERRORS")) == [True]
    assert scan(old.replace("except ValueError", "except (*BODY_PARSE_ERRORS, ValidationError)")) == [True]
    assert scan(old.replace("except ValueError", "except (ValueError, ValidationError)")) == [False]
    assert scan("async def f(request: Request):\n    return json.loads(await request.body())\n") == [False]
    assert scan("async def f(request: Request):\n    return await json_body(request)\n") == [True]
    assert scan("def f(text):\n    return json.loads(text)\n") == []   # not a request body
    assert scan("async def _read(request):\n    return json.loads(await request.body())\n") == [False]
    assert scan("async def handle(sid, request: dict):\n    return json.loads(request['body'])\n") == [False]


def test_the_audit_tells_loads_body_from_a_plain_json_loads():
    def kinds(source: str) -> list[tuple[str, bool]]:
        visitor = _BodyParses("example.py")
        visitor.visit(ast.parse(source))
        return [(kind, guarded) for _fn, kind, _line, guarded in visitor.parses]

    guarded = ("async def f(request: Request):\n    try:\n        return {call}(await request.body())\n"
               "    except BODY_PARSE_ERRORS:\n        return None\n")
    assert kinds(guarded.format(call="json.loads")) == [("json.loads", True)]
    assert kinds(guarded.format(call="loads_body")) == [(CHECKED_LOADS, True)]
    assert kinds(guarded.format(call="request_body.loads_body")) == [(CHECKED_LOADS, True)]
    assert kinds("async def f(request: Request):\n    return loads_body(await request.body())\n") == [
        (CHECKED_LOADS, False)]   # still held to the failure-set guard


# --- the one decoding step: a string holding an unpaired surrogate is refused, wherever it is ---------------------

@pytest.mark.parametrize("raw,loc,text", [
    (b'"\\ud800"', (), "\ud800"),
    (b'{"a": [1, "ok", {"b": "x\\udc00"}]}', ("a", 2, "b"), "x\udc00"),
    (b'{"a": {"\\ud83d": 1}}', ("a", "\ud83d"), "\ud83d"),
    (b'{"a": "\\ud800", "b": "\\udc00"}', ("a",), "\ud800"),        # the first in document order
    (b'[["\\udfff"], "\\ud800"]', (0, 0), "\udfff"),
    (b'{"\\ud800": "\\udc00"}', ("\ud800",), "\ud800"),             # a key before its own value
    (b'"\xed\xa0\xbd\xed\xb8\x80"', (), "\ud83d\ude00"),           # a pair as two 3-byte sequences is not UTF-8
], ids=["top-level", "nested-value", "nested-key", "document-order", "list-order", "key-first", "cesu-8"])
def test_loads_body_refuses_the_first_string_holding_an_unpaired_surrogate(raw, loc, text):
    from harness.request_body import BODY_PARSE_ERRORS, UnpairedSurrogate, loads_body
    with pytest.raises(UnpairedSurrogate) as refused:
        loads_body(raw)
    assert (refused.value.loc, refused.value.text) == (loc, text)
    assert isinstance(refused.value, BODY_PARSE_ERRORS) and isinstance(refused.value, json.JSONDecodeError)


@pytest.mark.parametrize("raw", [
    b'{"a": "\\ud83d\\ude00", "\\uD83D\\uDE00": ["\xf0\x9f\x98\x80"]}',
    '{"a": "é ✓ \U0001F600", "b": [1, 2.5, null, true, {"c": "plain"}]}'.encode("utf-8"),
    b'{"a": "\\\\ud800"}',                      # an escaped backslash: the text \ud800, not a surrogate
    b'[]', b'{}', b'"text"', b'12', b'NaN',
])
def test_loads_body_decodes_every_other_body_as_json_loads_does(raw):
    from harness.request_body import loads_body
    assert json.dumps(loads_body(raw)) == json.dumps(json.loads(raw))


def test_loads_body_walks_a_body_as_deep_as_the_parser_allows_without_recursing():
    from harness.request_body import UnpairedSurrogate, loads_body, unpaired_surrogate
    deepest = 0
    for depth in (500, 900, 1400, 5000):  # the deepest the parser accepts here, without guessing its limit
        try:
            json.loads(b"[" * depth + b"]" * depth)
        except RecursionError:
            break
        deepest = depth
    nested = b"[" * deepest + b'"\\ud800"' + b"]" * deepest
    with pytest.raises(UnpairedSurrogate) as refused:
        loads_body(nested)
    assert refused.value.loc == (0,) * deepest
    flat = b'{"a":' * deepest + b'"ok"' + b"}" * deepest
    assert unpaired_surrogate(json.loads(flat)) is None
    assert loads_body(flat) == json.loads(flat)


def test_loads_body_walks_the_body_when_the_encoder_check_cannot_run(monkeypatch):
    """Should encoding the value back fail for want of depth, the walk decides alone: a surrogate is still refused
    and named, and a body without one is still taken."""
    from harness import request_body
    from harness.request_body import UnpairedSurrogate, loads_body

    def too_deep(*_args, **_kwargs):
        raise RecursionError
    monkeypatch.setattr(request_body.json, "dumps", too_deep)
    with pytest.raises(UnpairedSurrogate) as refused:
        loads_body(b'{"a": [{"b": "x\\ud800"}]}')
    assert refused.value.loc == ("a", 0, "b")
    assert loads_body(b'{"a": ["\\ud83d\\ude00"]}') == {"a": ["\U0001F600"]}



WALK_BUDGET = 2**16   # the most items the walk looks at; a body of more is refused without naming the string


def _count_walk(monkeypatch) -> list[int]:
    """Counts the items the walk looks at: every (step, child) it takes from an open container."""
    from harness import request_body
    seen = [0]
    children = request_body._children

    def counted(item):
        for pair in children(item):
            seen[0] += 1
            yield pair
    monkeypatch.setattr(request_body, "_children", counted)
    return seen


def test_loads_body_walks_no_more_than_its_budget_to_name_a_surrogate(monkeypatch):
    """A body with a surrogate placed last makes the walk run. It looks at a bounded number of items, however wide the
    body: past the budget the body is still refused, but for the body as a whole (an empty path, no string)."""
    from harness.request_body import UnpairedSurrogate, loads_body
    seen = _count_walk(monkeypatch)
    with pytest.raises(UnpairedSurrogate) as refused:
        loads_body(b"[" + b"0," * (4 * WALK_BUDGET) + b'"\\ud800"]')
    assert (refused.value.loc, refused.value.text) == ((), None)
    assert seen[0] == WALK_BUDGET + 1, f"the walk took {seen[0]} items"   # the last only to learn it is there
    assert "unpaired surrogate" in str(refused.value)


def test_loads_body_still_names_a_surrogate_within_the_budget(monkeypatch):
    from harness.request_body import UnpairedSurrogate, loads_body
    seen = _count_walk(monkeypatch)
    with pytest.raises(UnpairedSurrogate) as refused:
        loads_body(b"[" + b"0," * (WALK_BUDGET - 1) + b'"\\ud800"]')
    assert (refused.value.loc, refused.value.text) == ((WALK_BUDGET - 1,), "\ud800")
    assert seen[0] == WALK_BUDGET


@pytest.mark.parametrize("items,named", [
    (WALK_BUDGET - 1, True), (WALK_BUDGET, True), (WALK_BUDGET + 1, False),
], ids=["one-under", "exactly", "one-over"])
def test_loads_body_names_a_surrogate_in_a_body_of_up_to_the_budget_and_no_more(items, named):
    """The one rule: a body of at most WALK_ITEMS items is walked to the end; only one of more is refused as a whole."""
    from harness.request_body import UnpairedSurrogate, loads_body
    with pytest.raises(UnpairedSurrogate) as refused:
        loads_body(b"[" + b"0," * (items - 1) + b'"\\ud800"]')
    assert (refused.value.loc, refused.value.text) == (((items - 1,), "\ud800") if named else ((), None))


@pytest.mark.parametrize("items", [WALK_BUDGET - 1, WALK_BUDGET, WALK_BUDGET + 1],
                         ids=["one-under", "exactly", "one-over"])
def test_the_walk_decides_a_body_without_a_surrogate_of_up_to_the_budget_and_no_more(items):
    """With no surrogate the walk must reach the end: a body of exactly WALK_ITEMS items is decided, one more is not."""
    from harness import request_body
    value = [0] * items
    if items > WALK_BUDGET:
        with pytest.raises(request_body._OverBudget):
            request_body.unpaired_surrogate(value)
    else:
        assert request_body.unpaired_surrogate(value) is None


@pytest.mark.parametrize("width,taken", [(-1, True), (0, True), (1, False)], ids=["one-under", "exactly", "one-over"])
def test_loads_body_takes_a_body_too_deep_for_the_encoder_of_up_to_the_budget_and_no_more(width, taken):
    """The same rule where the walk alone decides a body without a surrogate (Python 3.14): `depth` nested objects
    and then a list, `depth` items for the objects and the list together, the rest for the list's entries."""
    depth = _deeper_than_the_encoder()
    if not depth:
        pytest.skip("the C encoder and decoder share one nesting limit on this interpreter (Python 3.12)")
    from harness.request_body import UncheckedBody, loads_body
    entries = WALK_BUDGET - depth + width
    raw = b'{"a":' * (depth - 1) + b'{"a":[' + b",".join([b"0"] * entries) + b"]}" + b"}" * (depth - 1)
    if taken:
        assert loads_body(raw) == json.loads(raw)
    else:
        with pytest.raises(UncheckedBody):
            loads_body(raw)


def test_loads_body_never_walks_a_body_without_a_surrogate_that_the_encoder_check_takes(monkeypatch):
    """The check at C speed decides a body that holds no unpaired surrogate: the walk is not run at all."""
    from harness import request_body
    walked: list[object] = []
    monkeypatch.setattr(request_body, "unpaired_surrogate", lambda *args, **kwargs: walked.append(args))
    for raw in (WIDE_BODIES["zeros"], WIDE_BODIES["empty lists"], b'{"a": ["\\ud83d\\ude00", {"\xc3\xa9": 1}]}'):
        assert request_body.loads_body(raw) == json.loads(raw)
    assert walked == []


def _deeper_than_the_encoder() -> int:
    """A depth the parser accepts and the C encoder does not; 0 where the two limits are equal (Python 3.12: both
    stop near 10,000), so no body without a surrogate reaches the walk there."""
    for depth in (20_000, 35_000, 45_000, 55_000):
        try:
            value = json.loads(b'{"a":' * depth + b"1" + b"}" * depth)
        except RecursionError:
            return 0
        try:
            json.dumps(value, ensure_ascii=False)
        except RecursionError:
            return depth
    return 0


def test_loads_body_bounds_the_walk_for_a_body_too_deep_for_the_encoder_check(monkeypatch):
    """Where the encoder's stack limit is below the parser's (Python 3.14), a body nested between the two holds no
    surrogate and still makes the walk run. A narrow one is walked to the end (with the default 8 MiB C stack the
    budget is above the deepest nesting the parser accepts) and taken; one that is also wide is refused at the budget,
    never walked to the end."""
    depth = _deeper_than_the_encoder()
    if not depth:
        pytest.skip("the C encoder and decoder share one nesting limit on this interpreter (Python 3.12)")
    from harness.request_body import UnpairedSurrogate, loads_body
    seen = _count_walk(monkeypatch)
    narrow = b'{"a":' * depth + b'"ok"' + b"}" * depth
    assert loads_body(narrow) == json.loads(narrow)
    assert seen[0] == depth
    seen[0] = 0
    with pytest.raises(json.JSONDecodeError) as refused:
        loads_body(b'{"a":' * depth + b"[" + b"0," * (2 * WALK_BUDGET) + b"0]" + b"}" * depth)
    assert not isinstance(refused.value, UnpairedSurrogate), "no string in it holds an unpaired surrogate"
    assert (refused.value.loc, refused.value.text) == ((), None)
    assert seen[0] == WALK_BUDGET + 1, f"the walk took {seen[0]} items"   # the last only to learn it is there
    seen[0] = 0
    with pytest.raises(UnpairedSurrogate) as named:
        loads_body(b'{"a":' * depth + b'"\\ud800"' + b"}" * depth)
    assert named.value.loc == ("a",) * depth


WIDE = 2**19   # a list this long, of one-byte items, is a 1 MiB body: the default body limit
WIDE_BODIES = {
    "zeros": b"[" + b"0," * (WIDE - 1) + b"0]",
    "zeros, a surrogate last": b"[" + b"0," * (WIDE - 1) + b'"\\ud800"]',
    "empty lists": b"[" + b"[]," * (WIDE // 2 - 1) + b"[]]",
    "small objects, a surrogate last": b"[" + b'{"a":1},' * (WIDE // 4 - 1) + b'{"a":"\\ud800"}]',
}


def _decode(raw: bytes, decoder) -> None:
    from harness.request_body import UnpairedSurrogate
    try:
        decoder(raw)
    except UnpairedSurrogate:
        pass


@pytest.mark.parametrize("name", WIDE_BODIES)
def test_loads_body_on_a_wide_body_holds_little_more_memory_than_json_loads(name):
    """The surrogate check costs a small part of what decoding the body costs, whether or not the body holds one: a
    wide body is not walked with a frame kept for every item before any is looked at."""
    import tracemalloc
    from harness.request_body import loads_body
    raw = WIDE_BODIES[name]

    def peak(decoder) -> int:
        tracemalloc.start()
        try:
            _decode(raw, decoder)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    alone, checked = peak(json.loads), peak(loads_body)
    assert checked <= 3 * alone, f"loads_body peaked at {checked >> 10} KiB, json.loads alone at {alone >> 10} KiB"


def test_loads_body_on_a_wide_body_without_a_surrogate_takes_little_more_time_than_json_loads():
    """Timed as a ratio to json.loads on the same body, in the same process, so the host's speed and load cancel out;
    each side's best of several interleaved runs drops the runs another process slowed. The check on a body with no
    surrogate runs at C speed (about json.loads's own time, so about 2x in all); 6x leaves room for a busy host and a
    coverage tracer, and the walk it replaces took about 12x."""
    import time
    from harness.request_body import loads_body
    raw = WIDE_BODIES["zeros"]
    best = {json.loads: float("inf"), loads_body: float("inf")}
    for _ in range(7):
        for decoder in best:
            start = time.perf_counter()
            decoder(raw)
            best[decoder] = min(best[decoder], time.perf_counter() - start)
    assert best[loads_body] <= 6 * best[json.loads], f"{best[loads_body]:.3f}s against {best[json.loads]:.3f}s"


@pytest.mark.parametrize("body", [
    '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"read_file","arguments":{"path":"a\\ud800"}}}',
    '{"jsonrpc":"2.0","id":1,"method":"ping","\\udc00":1}',
    '[{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}]',
    '{"jsonrpc":"2.0","id":1,"method":"ping","pad":[' + "0," * 2**17 + '"\\ud800"]}',
], ids=["argument", "key", "batch-id", "too-wide-to-name"])
def test_an_mcp_body_holding_an_unpaired_surrogate_is_the_parse_error(body):
    """The relayed `POST /mcp` body is decoded like every other request body: a string holding an unpaired surrogate
    is the same 400 parse error as a body that is not JSON, and no call runs."""
    async def run():
        tokens, server = _mcp_server([])
        response = await server.handle("s1", _mcp_request(tokens.mint("s1"), body))
        assert (response["status"], json.loads(response["body"])["error"]["code"]) == (400, -32700), response
    asyncio.run(run())
