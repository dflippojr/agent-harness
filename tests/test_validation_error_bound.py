"""A validation error is answered with a bounded 422, whatever input it rejects.

The 422 echoes the rejected input back. Each error's `input` is bounded in size (4 KiB, counted in the ASCII
rendering) and in nesting (512 containers), and the whole answer in size (64 KiB) and in the values it looks at
(32,768). A small input is answered exactly as FastAPI answers it; the tests whose docstring says "Guard" pin that.
Synthetic data only.
"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import tracemalloc
from decimal import Decimal

import pytest
from fastapi import UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import Request

from harness import api
from harness.api import create_app
from test_module_runners import runner_manager

MIB = 2**20
INPUT_BOUND = 4096
NESTING_BOUND = 512
ANSWER_BOUND = 64 * 1024
WALK_BOUND = 32 * 1024  # the values one answer looks at
PAIR = "/api/v1/pair/requests"
RESULTS = "/runners/mac/results"
JSON = {"Content-Type": "application/json"}
RUNNER_HEADERS = {**JSON, "Authorization": "Bearer already-paired"}  # the token runner_manager sets up


@pytest.fixture
def server(tmp_path):
    m = runner_manager(tmp_path)
    with TestClient(create_app(m), raise_server_exceptions=False) as client:  # a 500 shows as a status
        yield client, m
    m.db.close()


def answer(errors: list):
    """The app's own handler, given the errors directly."""
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""})
    return asyncio.run(api.validation_error(request, RequestValidationError(errors)))


def error(rejected, **fields) -> dict:
    return {"type": "string_type", "loc": ("body", "name"), "msg": "Input should be a valid string",
            "input": rejected, **fields}


def detail_of(response) -> list[dict]:
    """The detail list of a 422 that keeps the answer's bound and the documented shape."""
    content = response.content if hasattr(response, "content") else bytes(response.body)
    assert response.status_code == 422, content[:300]
    assert len(content) <= ANSWER_BOUND, f"the 422 is {len(content)} bytes long"
    detail = json.loads(content)["detail"]
    for entry in detail:
        assert isinstance(entry["msg"], str) and isinstance(entry["type"], str)
        assert all(isinstance(step, (str, int)) for step in entry["loc"])
        assert isinstance(entry.get("ctx", {}), dict)
    return detail


def nested(depth: int) -> bytes:
    return b"[" * depth + b"0" + b"]" * depth


def deepest_parsed(most: int) -> int:
    """The deepest nesting `json.loads` accepts here, up to `most`."""
    low, high = 1, most
    while low < high:
        middle = (low + high + 1) // 2
        try:
            json.loads(nested(middle))
            low = middle
        except RecursionError:
            high = middle - 1
    return low


# Size

@pytest.mark.parametrize("prefix,suffix,first", [
    (b'{"id": "\\ud800', b'", "ok": true}', ("string_unicode", ["body", "id"])),
    (b'{"id": ["', b'"], "ok": true}', ("string_type", ["body", "id"])),
    (b'{"ok": true, "value": "', b'"}', ("missing", ["body", "id"])),
], ids=["surrogate-string", "type-error", "missing-field"])
def test_a_16_mib_rejected_input_gets_a_small_422(server, prefix, suffix, first):
    client, _ = server
    room = 16 * MIB - len(prefix) - len(suffix)
    filler = "é".encode() * (room // 2) if b"ud800" in prefix else b"a" * room  # é: 2 bytes in the body, 6 as ASCII
    r = client.post(RESULTS, content=prefix + filler + suffix, headers=RUNNER_HEADERS)
    [entry] = detail_of(r)
    assert (entry["type"], entry["loc"]) == first
    assert len(r.content) < 1024
    assert isinstance(entry["input"], str) and "not shown" in entry["input"]


def test_a_large_rejected_key_is_bounded_in_the_path_too(server):
    """An unpaired surrogate in an object key names the key twice: as the input and as the last step of `loc`."""
    client, _ = server
    r = client.post(RESULTS, content=b'{"value": {"\\ud800' + b"k" * MIB + b'": 1}}', headers=RUNNER_HEADERS)
    [entry] = detail_of(r)
    assert entry["type"] == "string_unicode" and entry["loc"][:2] == ["body", "value"]
    assert len(r.content) < 1024


@pytest.mark.parametrize("character", ["a", "é", "\U0001f600", "\x01", "\ud800"],
                         ids=["ascii", "two-byte", "astral", "control", "surrogate"])
def test_the_input_bound_counts_the_ascii_rendering(character):
    """The longest string whose ASCII rendering fits is echoed whole; one more character is not."""
    fits = (INPUT_BOUND - 2) // len(json.dumps(character)[1:-1])
    # Lone surrogates are answered with ASCII escapes, so json joins none of them into a pair: all are high ones.
    assert detail_of(answer([error(character * fits)]))[0]["input"] == character * fits
    assert "not shown" in detail_of(answer([error(character * (fits + 1))]))[0]["input"]


@pytest.mark.parametrize("rejected", [
    ["a" * 100] * 1000, {"k" * 5000: 1}, {str(n): n for n in range(5000)}, [10**4000] * 2, [[]] * 5000,
], ids=["wide-list", "long-key", "wide-dict", "long-integers", "empty-lists"])
def test_a_large_container_is_not_echoed(rejected):
    [entry] = detail_of(answer([error(rejected)]))
    assert isinstance(entry["input"], str) and "not shown" in entry["input"]


def test_a_long_message_and_context_are_bounded():
    """Pydantic quotes the caller's tag in both when no member of a tagged union has it."""
    tag = "t" * MIB
    [entry] = detail_of(answer([error({}, msg=f"Input tag '{tag}' found", ctx={"tag": tag})]))
    assert entry["msg"].startswith("Input tag 'ttt") and len(entry["msg"]) < INPUT_BOUND


def test_many_errors_are_bounded_and_the_rest_are_counted(server):
    client, m = server
    scopes = 1000  # the most the list takes
    body = b'{"name": "x", "code_challenge": "c", "scopes": [' + b",".join([b"0"] * scopes) + b"]}"
    r = client.post(PAIR, content=body, headers=JSON)
    *shown, last = detail_of(r)
    assert [e["loc"] for e in shown] == [["body", "scopes", n] for n in range(len(shown))]
    assert len(shown) > 100
    assert last["loc"] == ["body"] and last["msg"].startswith(f"{scopes - len(shown)} more ")
    assert m.db.credentials.list_pairing_requests() == []


def test_rendering_a_16_mib_input_holds_little_memory():
    """The bound limits the work, not only the answer: the rejected string is never copied to be cut afterwards."""
    errors = [error("é" * (8 * MIB)), error(["a" * (8 * MIB)]), error([0] * MIB)]
    answer([error("warm-up")])
    tracemalloc.start()
    try:
        response = answer(errors)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(detail_of(response)) == 3
    assert peak < MIB, f"rendering held {peak} bytes"


# Work: the bound is on the whole answer, not on each error

def test_many_errors_each_just_over_the_bound_share_one_budget():
    """Each input takes 2,048 items to refuse and little of the answer. The items looked at stay within the budget for
    all of them together, and the errors that are left are counted, small ones too: none is called too large."""
    items = INPUT_BOUND // 2
    large, small = 300, 20
    errors = [error([0] * (items + 1), loc=("body", "inflight", n)) for n in range(large)]
    errors += [error(5, loc=("body", "inflight", large + n)) for n in range(small)]
    *shown, last = detail_of(answer(errors))
    assert 0 < len(shown) * items <= WALK_BOUND
    assert all("not shown" in entry["input"] for entry in shown)
    assert (last["type"], last["loc"], last["input"]) == ("errors_not_shown", ["body"], None)
    assert last["msg"].startswith(f"{large + small - len(shown)} more ")


@pytest.mark.parametrize("rejected", [
    [0] * 2049, {"x": [0] * 2045}, [[]] * 2049, ["\u00e9"] * 1000, [1.5] * 1100, {str(n): None for n in range(700)},
], ids=["integers", "object", "empty-lists", "strings", "floats", "keys"])
def test_the_calls_an_answer_makes_do_not_grow_with_the_errors(rejected):
    """Counts function calls, so the result does not depend on the host's speed."""
    calls = 0

    def count(_frame, event, _arg):
        nonlocal calls
        calls += event in ("call", "c_call")
    errors = [error(rejected, loc=("body", "inflight", n)) for n in range(255)]
    before = sys.getprofile()
    sys.setprofile(count)
    try:
        response = answer(errors)
    finally:
        sys.setprofile(before)
    detail_of(response)
    assert calls < 8 * WALK_BOUND, f"{calls} calls for one answer"


def test_the_budget_never_cuts_an_answer_that_fits():
    """Guard: the densest small inputs, filling most of the answer."""
    errors = [error([0] * 2000, loc=("body", "inflight", n)) for n in range(15)]
    expected = JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)
    assert bytes(answer(errors).body) == bytes(expected.body)


# Nesting

@pytest.mark.parametrize("depth", [2000, None], ids=["2000", "deepest-the-parser-takes"])
def test_a_deeply_nested_rejected_input_gets_a_bounded_422(server, depth):
    client, m = server
    depth = depth or deepest_parsed(32_000) - 100  # the body's own object, and the app's frames, take some of it
    r = client.post(PAIR, content=b'{"code_challenge": "c", "name": ' + nested(depth) + b"}", headers=JSON)
    [entry] = detail_of(r)
    assert (entry["type"], entry["loc"]) == ("string_type", ["body", "name"])
    assert "not shown" in entry["input"] and len(r.content) < 1024
    assert m.db.credentials.list_pairing_requests() == []


def test_a_deep_path_to_an_unpaired_surrogate_is_bounded(server):
    """Long keys, not many levels, take the path past the bound: how deep the parser goes depends on the platform."""
    client, _ = server
    depth, key = 500, "k" * 20
    assert depth * len(key) > 2 * INPUT_BOUND
    body = b'{"name": ' + b'{"%s": ' % key.encode() * depth + b'"\\ud800"' + b"}" * depth + b"}"
    [entry] = detail_of(client.post(PAIR, content=body, headers=JSON))
    assert entry["input"] == "\ud800"
    *steps, last = entry["loc"]
    assert steps == ["body", "name"] + [key] * (len(steps) - 2) and "not shown" in last
    assert INPUT_BOUND - 100 < len(json.dumps(steps, separators=(",", ":"))) <= INPUT_BOUND


def test_nesting_one_past_the_bound_is_not_echoed(server):
    client, _ = server
    body = b'{"code_challenge": "c", "name": %s}'
    r = client.post(PAIR, content=body % nested(NESTING_BOUND + 1), headers=JSON)
    assert "not shown" in detail_of(r)[0]["input"]


@pytest.mark.parametrize("depth", [500, NESTING_BOUND])
def test_nesting_up_to_the_bound_is_echoed_as_it_is(server, depth):
    """Guard."""
    client, _ = server
    r = client.post(PAIR, content=b'{"code_challenge": "c", "name": ' + nested(depth) + b"}", headers=JSON)
    assert r.status_code == 422, r.text[:300]
    assert r.content == (b'{"detail":[{"type":"string_type","loc":["body","name"],"msg":"Input should be a valid '
                         b'string","input":' + nested(depth) + b"}]}")


# Bytes: FastAPI hands a body that is not declared as JSON to the model undecoded

NOT_JSON = [{"Content-Type": "text/plain"}, {}, {"Content-Type": "application/x-www-form-urlencoded"}]
NOT_JSON_IDS = ["text", "no-content-type", "form"]


@pytest.mark.parametrize("path", [PAIR, "/sessions"])
@pytest.mark.parametrize("headers", NOT_JSON, ids=NOT_JSON_IDS)
@pytest.mark.parametrize("body,echoed", [
    (b"\xff", "\\xff"),
    (b'{"name": "\xed\xa0\x80"}', '{"name": "\\xed\\xa0\\x80"}'),
    (b"caf\xc3\xa9 \xff", "café \\xff"),
], ids=["one-byte", "surrogate-bytes", "partly-valid"])
def test_a_body_that_is_not_utf8_gets_a_422(server, path, headers, body, echoed):
    client, m = server
    r = client.post(path, content=body, headers=headers)
    [entry] = detail_of(r)
    assert entry["loc"] == ["body"] and entry["input"] == echoed
    assert m.db.credentials.list_pairing_requests() == [] and m.db.sessions.list_sessions() == []


@pytest.mark.parametrize("filler", [b"a", b"\xff"], ids=["valid", "invalid"])
def test_a_large_body_that_is_not_json_is_not_echoed(server, filler):
    client, _ = server
    [entry] = detail_of(client.post(PAIR, content=filler * 60_000, headers=NOT_JSON[0]))
    assert "not shown" in entry["input"]


@pytest.mark.parametrize("rejected", [
    object(), [object()], [b"\xff"], {1, 2}, ("a", 1), Decimal("1E+300"), {float("nan"): 1}, {("a", 1): 1}, {1: 1},
], ids=["object", "in-a-list", "bytes-in-a-list", "set", "tuple", "decimal", "nan-key", "tuple-key", "integer-key"])
def test_an_input_that_decoding_json_never_gives_is_not_echoed(rejected):
    assert "not shown" in detail_of(answer([error(rejected)]))[0]["input"]


def test_an_uploaded_file_is_not_read_to_be_echoed():
    file = io.BytesIO(b"line\n" * 100)
    [entry] = detail_of(answer([error(UploadFile(file))]))
    assert "not shown" in entry["input"] and file.tell() == 0


def test_the_last_entry_does_not_repeat_a_long_first_step():
    errors = [error("x", loc=("s" * 4000, n)) for n in range(40)]
    assert "not shown" in detail_of(answer(errors))[-1]["loc"][0]


# A small input is answered as FastAPI answers it

SMALL = [
    None, True, 5, -1.5, 10**300, "", "text", "é ✓ \U0001f600", 'a "quoted" \\ \n line', [], {}, [[], {}],
    {"a": [1, {"b": None}]}, {"_sa_key": 1, "kept": 2}, b"", b"caf\xc3\xa9", ["x" * 1000] * 4,
]


@pytest.mark.parametrize("rejected", SMALL, ids=[str(n) for n in range(len(SMALL))])
def test_a_small_input_is_answered_byte_for_byte_as_fastapi_does(rejected):
    """Guard. Two errors have a `ctx` with an exception, as after a validator's ValueError."""
    coded = ValueError("no")
    coded.code = 5  # type: ignore[attr-defined]
    errors = [error(rejected), error(rejected, ctx={"error": ValueError("no"), "max_length": 60}),
              error(rejected, ctx={"error": coded})]
    expected = JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)
    got = answer(errors)
    assert (got.status_code, bytes(got.body), got.raw_headers) == (422, bytes(expected.body), expected.raw_headers)


def test_several_small_errors_are_all_answered(server):
    """Guard."""
    client, _ = server
    r = client.post(PAIR, json={"name": "x" * 61, "scopes": [1] * 50})
    assert [e["loc"] for e in detail_of(r)] == [["body", "name"], *(["body", "scopes", n] for n in range(50)),
                                               ["body", "code_challenge"]]
