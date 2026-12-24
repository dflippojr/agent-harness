"""Lists in a request body have a greatest length, and so do the unknown keys of an object that refuses them.

Past a limit there is one `too_long` error; within it each wrong item is reported. The tests count the errors given to
the 422 handler. The tests whose docstring says "Guard" pin what a short list, and a long valid one, are answered with.
Synthetic data only.
"""
from __future__ import annotations

import json
import math
from typing import Annotated, Any, Literal

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, ValidationError, create_model

from harness import api
from harness.api import create_app
from harness.body_fields import BodyList, ClosedBody
from harness_modules.runners import service
from test_module_runners import runner_manager

MOST_ERRORS = 5000  # for one body, whatever it holds
LIST_ITEMS = 1000
TOOLS = 64
UNKNOWN_KEYS = 32
MANY = 6000
SESSIONS = "/api/v1/sessions"
PAIR = "/api/v1/pair/requests"
POLL = "/runners/mac/poll"


class Server:
    def __init__(self, client: TestClient, manager, monkeypatch):
        self.client, self.manager = client, manager
        self.app_token = manager.db.credentials.create_api_key("app", "sessions", "app")[1]
        self.built: list[int] = []
        bounded = api.bounded_errors

        def counted(errors):
            self.built.append(len(errors))
            return bounded(errors)
        monkeypatch.setattr(api, "bounded_errors", counted)

    def post(self, path: str, body: dict):
        token = "already-paired" if path == POLL else self.app_token
        return self.client.post(path, content=json.dumps(body), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token}"})


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "POLL_HOLD_SECONDS", 0)
    m = runner_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        yield Server(client, m, monkeypatch)
    m.db.close()


def unknown_keys(count: int) -> dict:
    return {f"k{n}": 0 for n in range(count)}


# The number of errors

@pytest.mark.parametrize("path,body,loc", [
    (POLL, {"instance": "i", "inflight": [0] * MANY}, ["body", "inflight"]),
    (SESSIONS, {"prompt": "p", "tools": [{}] * MANY}, ["body", "tools"]),
    (SESSIONS, {"prompt": "p", "context": [{}] * MANY}, ["body", "context"]),
    (SESSIONS + "/none/context", {"context": [{}] * MANY}, ["body", "context"]),
    (PAIR, {"name": "n", "code_challenge": "c", "scopes": [0] * MANY}, ["body", "scopes"]),
    (SESSIONS, {"prompt": "p", "tools": [unknown_keys(MANY)]}, ["body", "tools", 0]),
], ids=["inflight", "tools", "context", "added-context", "scopes", "unknown-tool-keys"])
def test_a_body_with_many_wrong_items_builds_one_error(server, path, body, loc):
    response = server.post(path, body)
    assert response.status_code == 422
    assert server.built == [1]
    [entry] = response.json()["detail"]
    assert (entry["type"], entry["loc"]) == ("too_long", loc)


def test_the_limits_on_tools_and_on_their_keys_hold_together(server):
    """Each limit alone would not do: each tool has several fields to report."""
    for tools, keys in [(TOOLS, UNKNOWN_KEYS), (TOOLS, UNKNOWN_KEYS + 4), (TOOLS, 500), (500, UNKNOWN_KEYS)]:
        body = {"prompt": "p", "tools": [unknown_keys(keys)] * tools, "context": [{}] * LIST_ITEMS}
        assert server.post(SESSIONS, body).status_code == 422
    assert len(server.built) == 4 and max(server.built) < MOST_ERRORS, server.built


@pytest.mark.parametrize("item", [0, "a"], ids=["wrong", "valid"])
def test_a_list_over_the_limit_is_not_validated_past_it(item):
    """The one error is not what is left of many: validation stops at the first item past the limit."""
    looked_at = []
    adapter = TypeAdapter(BodyList[Annotated[str, BeforeValidator(lambda value: looked_at.append(value) or value)]])
    with pytest.raises(ValidationError):
        adapter.validate_python([item] * MANY)
    assert len(looked_at) <= LIST_ITEMS + 1


# Every route

def body_adapters(manager) -> list:
    """The adapter that validates each route's body, with the route's path. Hidden routes are in it too."""
    return [(route.path, route.body_field._type_adapter) for route in create_app(manager).routes
            if isinstance(route, APIRoute) and route.body_field is not None]


def containers(schema: dict, defs: dict, steps: tuple = ()):
    """(steps, schema) for each list and object in the body, at any depth; a step None goes into a list."""
    if "$ref" in schema:
        schema = defs[schema["$ref"].rsplit("/", 1)[-1]]
    for choice in (*schema.get("anyOf", ()), *schema.get("oneOf", ()), *schema.get("allOf", ())):
        yield from containers(choice, defs, steps)
    if schema.get("type") in ("array", "object"):
        yield steps, schema
    for name, field in schema.get("properties", {}).items():
        yield from containers(field, defs, (*steps, name))
    if schema.get("type") == "array":
        yield from containers(schema.get("items", {}), defs, (*steps, None))


def every_container(manager):
    for path, adapter in body_adapters(manager):
        schema = adapter.json_schema()
        for steps, container in containers(schema, schema.get("$defs", {})):
            yield path, adapter, steps, container


def errors_built(adapter, body) -> int:
    try:
        adapter.validate_python(body)
    except (ValidationError, RequestValidationError) as e:
        return len(e.errors())
    return 0


def test_no_list_or_object_of_any_route_builds_many_errors(server):
    """A new body model with a list, a typed map or a closed object is covered the day a route takes it."""
    seen, over = set(), []
    for path, adapter, steps, container in every_container(server.manager):
        seen.add((path, steps))
        for wrong in (0, "x", {}, None):
            full = [wrong] * MANY if container["type"] == "array" else {f"k{n}": wrong for n in range(MANY)}
            for step in reversed(steps):
                full = [full] if step is None else {step: full}
            built = errors_built(adapter, full)
            if built > MOST_ERRORS:
                over.append(f"{path} {steps}: {built}")
                break
    assert {(POLL.replace("mac", "{name}"), ("inflight",)), (SESSIONS, ("tools",)), (SESSIONS, ("tools", None)),
            (SESSIONS, ("context",)), (PAIR, ("scopes",)), ("/sessions", ("skills",))} <= seen
    assert not over, "\n".join(over)


# What the walk below can bound. A tuple (`prefixItems`), a union with a discriminator (`oneOf`), a set or a pattern of
# keys has a keyword that is not here, and fails it: teach the walk that shape before a body model takes it.
KEYWORDS = {"$defs", "title", "description", "default", "type", "properties", "required", "additionalProperties",
            "maxProperties", "items", "maxItems", "anyOf", "enum", "const", "format", "pattern", "minLength",
            "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "contentMediaType"}


def most_errors(schema: dict, defs: dict) -> float:
    """The most errors a value can get by its schema, at least one. Fails on a schema it cannot bound."""
    if "$ref" in schema:
        schema = defs[schema["$ref"].rsplit("/", 1)[-1]]
    assert schema.keys() <= KEYWORDS, f"cannot bound {sorted(schema.keys() - KEYWORDS)}"
    extra = schema.get("additionalProperties", True)
    assert isinstance(extra, bool), "cannot bound a map with typed values: each value is validated"
    if "anyOf" in schema:
        return sum(most_errors(choice, defs) for choice in schema["anyOf"] if choice.get("type") != "null")
    if schema.get("type") == "array":
        return max(1, schema.get("maxItems", math.inf) * most_errors(schema.get("items", {}), defs))
    fields = schema.get("properties", {})
    inside = sum(most_errors(field, defs) for field in fields.values())
    if not extra:
        assert schema["title"] in {model.__name__ for model in ClosedBody.__subclasses__()}, \
            f"{schema['title']} refuses unknown keys, but is not a ClosedBody"
        inside += UNKNOWN_KEYS + len(fields)
    return max(1, inside)


def test_the_documented_limits_of_every_route_multiply_to_a_bounded_number(server):
    most = {}
    for path, adapter in body_adapters(server.manager):
        schema = adapter.json_schema()
        try:
            most[path] = most_errors(schema, schema.get("$defs", {}))
        except AssertionError as e:
            pytest.fail(f"{path}: {e}")
    assert {path: count for path, count in most.items() if count > MOST_ERRORS} == {}
    assert most[SESSIONS] > 2 * LIST_ITEMS  # the walk went into the lists


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["closed"] = "closed"


class Open(BaseModel):
    kind: Literal["open"] = "open"


@pytest.mark.parametrize("shape", [
    tuple[list[int], int], dict[str, int], Annotated[dict[str, int], Field(max_length=5)], dict[str, Open], set[int],
    Closed, list[Closed], Closed | None, Annotated[Closed | Open, Field(discriminator="kind")],
], ids=["tuple", "typed-map", "typed-map-with-a-length", "map-of-models", "set", "closed", "list-of-closed",
        "optional-closed", "discriminator"])
def test_the_walk_fails_on_a_shape_it_cannot_bound(shape):
    schema = create_model("Body", field=(shape, ...)).model_json_schema()
    with pytest.raises(AssertionError, match="cannot bound|not a ClosedBody"):
        most_errors(schema, schema["$defs"] if "$defs" in schema else {})


class Mixed(BaseModel):
    values: BodyList[Literal[1, "a"]]  # its schema has no `type`


@pytest.mark.parametrize("shape,most", [
    (list[Any], math.inf), (BodyList[Any], LIST_ITEMS), (BodyList[Mixed], LIST_ITEMS**2),
], ids=["any-without-a-length", "any", "mixed-literal"])
def test_the_walk_counts_at_least_one_error_for_each_item(shape, most):
    schema = TypeAdapter(shape).json_schema()
    assert most_errors(schema, schema.get("$defs", {})) == most


def test_the_walk_counts_a_list_without_a_length_as_unbounded():
    assert most_errors(TypeAdapter(list[int]).json_schema(), {}) == math.inf
    assert most_errors(TypeAdapter(BodyList[int]).json_schema(), {}) == LIST_ITEMS


# What stays as it was

def test_a_short_list_reports_each_wrong_item(server):
    """Guard."""
    response = server.post(POLL, {"instance": "i", "inflight": [1, "a", None, {"b": 2}]})
    assert response.status_code == 422
    assert response.json() == {"detail": [
        {"type": "string_type", "loc": ["body", "inflight", n], "msg": "Input should be a valid string", "input": wrong}
        for n, wrong in [(0, 1), (2, None), (3, {"b": 2})]]}


def test_each_unknown_key_and_missing_field_of_a_few_tools_is_reported(server):
    """Guard."""
    tools = [{"name": "one", "descripton": "typo", "params": {}}, {"name": "two", "description": "d"}, unknown_keys(3)]
    response = server.post(SESSIONS, {"prompt": "p", "tools": tools, "context": [{"title": "t"}, {}]})
    missing = {"type": "missing", "msg": "Field required"}
    extra = {"type": "extra_forbidden", "msg": "Extra inputs are not permitted"}
    assert response.status_code == 422
    assert response.json() == {"detail": [
        {**missing, "loc": ["body", "context", 0, "content"], "input": {"title": "t"}},
        {**missing, "loc": ["body", "context", 1, "title"], "input": {}},
        {**missing, "loc": ["body", "context", 1, "content"], "input": {}},
        {**missing, "loc": ["body", "tools", 0, "description"], "input": tools[0]},
        {**extra, "loc": ["body", "tools", 0, "descripton"], "input": "typo"},
        {**extra, "loc": ["body", "tools", 0, "params"], "input": {}},
        {**missing, "loc": ["body", "tools", 2, "name"], "input": tools[2]},
        {**missing, "loc": ["body", "tools", 2, "description"], "input": tools[2]},
        *({**extra, "loc": ["body", "tools", 2, f"k{n}"], "input": 0} for n in range(3))]}


def test_a_list_of_wrong_items_at_the_limit_reports_each(server):
    """Guard."""
    assert server.post(POLL, {"instance": "i", "inflight": [0] * LIST_ITEMS}).status_code == 422
    assert server.post(SESSIONS, {"prompt": "p", "tools": [{}] * TOOLS}).status_code == 422
    assert server.post(SESSIONS, {"prompt": "p", "tools": [unknown_keys(UNKNOWN_KEYS)]}).status_code == 422
    assert server.built == [LIST_ITEMS, 2 * TOOLS, UNKNOWN_KEYS + 2]


def test_the_edge_of_the_unknown_key_limit_counts_all_keys(server):
    """A tool has 4 fields, so it may hold 36 keys, whichever they are."""
    fields = {"name": "one", "description": "d", "parameters": {}, "timeout_seconds": 60}
    for tool, built in [(unknown_keys(36), 36 + 2), (unknown_keys(37), 1),
                        ({**fields, **unknown_keys(32)}, 32), ({**fields, **unknown_keys(33)}, 1)]:
        assert server.post(SESSIONS, {"prompt": "p", "tools": [tool]}).status_code == 422
        assert server.built.pop() == built


def test_a_poll_with_a_long_valid_list_is_answered(server):
    """Guard."""
    response = server.post(POLL, {"instance": "i", "inflight": [f"{n:012x}" for n in range(LIST_ITEMS)]})
    assert response.status_code == 200 and response.json()["requests"] == []


def test_long_valid_lists_reach_the_handler(server):
    """Guard. The handlers keep their own, lower limits and answer them in their own words."""
    blocks = [{"title": "t", "content": "c"}] * LIST_ITEMS
    assert server.post(SESSIONS + "/none/context", {"context": blocks}).status_code == 404
    tools = [{"name": f"tool_{n}", "description": "d"} for n in range(TOOLS)]
    response = server.post(SESSIONS, {"prompt": "p", "tools": tools})
    assert response.status_code == 400 and "at most 16 tools" in response.json()["detail"]


def test_free_form_data_has_no_limit_on_its_keys_or_items(server):
    """Guard. What a runner says about itself builds no errors, so only the body's size limits it."""
    response = server.post(POLL, {"instance": "i", "info": {**unknown_keys(MANY), "list": [0] * MANY}})
    assert response.status_code == 200
