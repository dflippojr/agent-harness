"""A settings change takes at most 1,000 keys; a refused one names at most 100 settings, and is audited in one short line.

Names and messages are cut to a fixed length. The audit line holds the names of settings that exist, and how many other
names there were. The tests whose docstring says "Guard" pin what an ordinary change gets. Synthetic data only.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from harness.api import create_app
from test_module_runners import runner_manager

APP = "/api/v1/config"
ADMIN = "/api/admin/v1/config"
KEYS = 1000
NAMED = 100
NAME_CHARS = 100
MESSAGE_CHARS = 500
CUT = "... (cut)"
AUDIT_LINE = 64 * 1024
LONG = "k" * 50_000
CAPABILITIES = "app.capabilities"


class Settings:
    def __init__(self, client: TestClient, manager, path: str):
        self.client, self.service, self.path = client, manager.settings, path
        kind = ("sessions", "app") if path == APP else ("admin", "owner")
        self.headers = {"Authorization": "Bearer " + manager.db.credentials.create_api_key("key", *kind)[1]}

    def patch(self, body: dict):
        """The answer, and the audit lines the change added."""
        path = self.service.audit_path
        before = len(path.read_bytes()) if path.exists() else 0
        response = self.client.patch(self.path, json=body, headers=self.headers)
        added = path.read_bytes()[before:].splitlines() if path.exists() else []
        assert all(len(line) <= AUDIT_LINE for line in added), [len(line) for line in added]
        return response, [json.loads(line) for line in added]


@pytest.fixture(params=[APP, ADMIN], ids=["app", "admin"])
def settings(tmp_path, request):
    m = runner_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        yield Settings(client, m, request.param)
    m.db.close()


@pytest.fixture
def app_settings(tmp_path):
    m = runner_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        yield Settings(client, m, APP)
    m.db.close()


def refusal(response, status: int = 400) -> dict:
    assert response.status_code == status, response.text[:300]
    return response.json()["error"]


@pytest.mark.parametrize("field", ["changes", "values"])
def test_a_change_with_too_many_keys_is_one_error(settings, field):
    response, audited = settings.patch({field: {f"k{n}": 0 for n in range(KEYS + 1)}})
    assert response.status_code == 422
    [entry] = response.json()["detail"]
    assert (entry["type"], entry["loc"]) == ("too_long", ["body", field])
    assert audited == []


@pytest.mark.parametrize("body", [
    {"changes": {f"k{n}": 0 for n in range(KEYS)}},
    {"values": {f"k{n}": 0 for n in range(KEYS)}},
    {"reset": [f"k{n}" for n in range(KEYS)]},
], ids=["changes", "values", "reset"])
def test_a_refused_change_names_the_first_hundred_and_counts_the_rest(settings, body):
    response, [line] = settings.patch(body)
    error = refusal(response)
    assert list(error["keys"]) == [f"k{n}" for n in range(NAMED)]
    assert error["details"] == {"keys_not_shown": KEYS - NAMED}
    assert (line["action"], line["result"], line["keys"], line["unknown_keys"]) == ("validate", "failure", [], KEYS)
    assert "k0" not in json.dumps(line["extra"])


@pytest.mark.parametrize("body", [{"changes": {LONG: 0}}, {"reset": [LONG]}], ids=["changes", "reset"])
def test_a_long_name_is_cut(settings, body):
    response, [line] = settings.patch(body)
    name = LONG[:NAME_CHARS] + CUT
    assert refusal(response)["keys"] == {name: {"code": "unknown_key", "message": f"unknown setting {name!r}"}}
    assert line["unknown_keys"] == 1 and "kkk" not in json.dumps(line)


def test_long_names_that_are_cut_to_the_same_text_are_counted(settings):
    response, _ = settings.patch({"changes": {LONG + str(n): 0 for n in range(5)}})
    error = refusal(response)
    assert len(error["keys"]) == 1 and error["details"] == {"keys_not_shown": 4}


def test_a_stale_change_is_audited_without_its_unknown_names(settings):
    known = CAPABILITIES if settings.path == APP else "sessions.max_turns"
    response, [line] = settings.patch({"revision": 99, "changes": {LONG: 0, known: None, "nope": 1}})
    refusal(response, 409)
    assert (line["action"], line["keys"], line["unknown_keys"]) == ("revision_conflict", [known], 2)


@pytest.mark.parametrize("revision,status", [(None, 400), (99, 409)], ids=["refused", "stale"])
def test_an_app_naming_an_owner_setting_is_audited_as_an_unknown_name(app_settings, revision, status):
    response, [line] = app_settings.patch({"revision": revision, "changes": {"sessions.max_turns": 5, CAPABILITIES: 5}})
    refusal(response, status)
    assert (line["keys"], line["unknown_keys"]) == ([CAPABILITIES], 1)
    assert "sessions.max_turns" not in json.dumps(line)


def test_a_message_that_quotes_many_values_is_cut(app_settings):
    response, [line] = app_settings.patch({"changes": {CAPABILITIES: [f"v{n}" for n in range(10_000)]}})
    [(name, entry)] = refusal(response)["keys"].items()
    assert name == CAPABILITIES
    assert "'v0', 'v1'" in entry["message"] and entry["message"].endswith(CUT)
    assert len(entry["message"]) == MESSAGE_CHARS + len(CUT)
    assert line["keys"] == [CAPABILITIES] and line["extra"]["keys"] == {CAPABILITIES: entry}


def test_an_audit_line_has_a_greatest_size_whatever_a_change_holds(app_settings):
    """The names stay, what the change held goes."""
    app_settings.service._audit("owner", "patch", ["sessions.max_turns"], "ok", extra={"changes": [
        {"key": "sessions.max_turns", "from": 1, "to": "é" * AUDIT_LINE, "action": "set", "apply": "live"}]})
    app_settings.service._audit("owner", "patch", [f"name{n}" for n in range(AUDIT_LINE)], "ok")
    lines = app_settings.service.audit_path.read_bytes().splitlines()[-2:]
    assert all(len(line) <= AUDIT_LINE for line in lines)
    named, counted = map(json.loads, lines)
    assert named["keys"] == ["sessions.max_turns"] and "é" not in json.dumps(named, ensure_ascii=False)
    assert "over 65536 bytes" in named["extra"]["not_shown"]
    assert counted["keys"] == [] and (counted["action"], counted["result"]) == ("patch", "ok")


# What stays as it was

def test_a_few_wrong_names_and_values_are_each_reported(settings):
    """Guard."""
    known, wrong = (CAPABILITIES, 5) if settings.path == APP else ("sessions.max_turns", "80")
    response, [line] = settings.patch({"changes": {"nope": 1, known: wrong}, "reset": ["other.name"]})
    error = refusal(response)
    assert list(error["keys"]) == ["nope", known, "other.name"] and "details" not in error
    assert error["keys"]["nope"] == {"code": "unknown_key", "message": "unknown setting 'nope'"}
    assert error["keys"][known]["code"] == "invalid_value"
    assert known in line["keys"]
    assert line["extra"]["keys"][known] == error["keys"][known]


def test_an_ordinary_change_is_audited_with_its_names_and_values(settings):
    """Guard."""
    known, value = ("app.notify.completion", "never") if settings.path == APP else ("sessions.max_turns", 77)
    response, [line] = settings.patch({"changes": {known: value}})
    assert response.status_code == 200, response.text[:300]
    assert set(line) - {"extra"} == {"ts", "actor_kind", "actor_id", "action", "keys", "result", "revision"}
    assert (line["action"], line["keys"], line["result"], line["revision"]) == ("patch", [known], "ok", 1)
    if settings.path == ADMIN:
        [change] = line["extra"]["changes"]
        assert (change["key"], change["to"]) == (known, value)


def test_every_setting_fits_the_limits(app_settings):
    """Guard: a change of all settings at once is within the limits, and no name is cut."""
    names = list(app_settings.service.registry.specs)
    assert len(names) <= NAMED and 5 * len(names) < KEYS
    assert max(map(len, names)) <= NAME_CHARS
