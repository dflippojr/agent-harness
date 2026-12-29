"""Values at the edge of what a request may hold: who a refused caller's audit row names, what a runner says about
itself, how deep an App's metadata nests, and numbers written as text."""

from __future__ import annotations

import asyncio
import json
import re

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic_core import _pydantic_core

from harness import credential_audit, input_values
from harness.api import create_app, resume_after
from harness.config import GuestAccess
from harness.input_values import ANSWER_LEVELS, METADATA_LEVELS, METADATA_NOT_SHOWN, WINDOWS_ANSWER_LEVELS
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness_modules.runners.routes import RunnerPoll

from test_app_stores import _key
from test_checkpoints import started
from test_daemon import Script, make_cfg
from test_household import ALICE, GUEST, H, OWNER, PREFIX, create_member, household
from test_phase4 import mac_cfg
from host_git import needs_host_git

STRANGER = "stranger@example.com"
RUNNER = {"Authorization": "Bearer s3cret-token", "Content-Type": "application/json"}
SESSIONS = "/api/v1/sessions"


def nested(levels: int, kind=dict):
    """`levels` containers, one inside the other."""
    value = kind()
    for _ in range(levels - 1):
        value = {"a": value} if kind is dict else [value]
    return value


# refused callers

def auth_rows(m) -> list[dict]:
    return [r for r in m.db.accounts.audit_page(500)["items"] if r["action"] == "auth"]


def test_a_login_without_an_account_is_recorded_as_unknown_and_only_so_often(tmp_path, monkeypatch):
    monkeypatch.setattr(credential_audit, "UNKNOWN_DENIAL_HOURLY_CAP", 3)
    client, m = household(tmp_path)
    with client:
        for _ in range(5):
            assert client.get("/", headers=H(STRANGER)).status_code == 403
        rows = auth_rows(m)
        assert len(rows) == 3
        for row in rows:
            assert (row["actor_id"], row["actor_kind"], row["target_id"]) == ("unknown", "unknown", "")
            assert (row["outcome"], row["detail"]) == ("denied", "this tailnet login is not allowed")
        assert STRANGER not in json.dumps(rows)


def test_rows_of_known_people_and_of_unknown_callers_do_not_displace_each_other(tmp_path, monkeypatch):
    monkeypatch.setattr(credential_audit, "UNKNOWN_DENIAL_HOURLY_CAP", 2)
    client, m = household(tmp_path, guests=[GuestAccess(login=GUEST, until="2020-01-01T00:00:00+00:00")])
    with client:
        alice = create_member(client, ALICE, "Alice")["user_id"]
        assert client.patch(f"{PREFIX}/accounts/{alice}", json={"enabled": False}, headers=H(OWNER)).status_code == 200

        def refused(login: str, times: int) -> None:
            for _ in range(times):
                assert client.get("/me", headers=H(login)).status_code == 403

        def count(actor: str) -> int:
            return sum(r["actor_id"] == r["target_id"] == actor for r in auth_rows(m))
        refused(ALICE, 3)
        refused(GUEST, 3)
        refused(STRANGER, 4)
        assert sum(r["actor_id"] == "unknown" for r in auth_rows(m)) == 2   # theirs did not use up the cap
        refused(ALICE, 1)
        refused(GUEST, 1)
        assert count(alice) == 4 and count(f"guest:{GUEST}") == 4           # a full cap does not drop theirs


# what a runner says about itself

@pytest.fixture
def mac(tmp_path, monkeypatch):
    monkeypatch.setattr("harness_modules.runners.service.POLL_HOLD_SECONDS", 0)
    m = Manager(mac_cfg(tmp_path), chat=Script([Completion(content="hi")]))
    with TestClient(create_app(m)) as client:
        yield client, m


def poll(client, info: str, instance: str = "i"):
    return client.post("/runners/macbook/poll", headers=RUNNER,
                       content='{"instance": %s, "info": %s}' % (json.dumps(instance), info))


def pages_answer(client) -> None:
    for page in ("/runners", f"{PREFIX}/runners", "/metrics"):
        assert client.get(page).status_code == 200, page


@pytest.mark.parametrize("info", [
    '{"protocol": Infinity}', '{"protocol": 1e999}', '{"protocol": 2, "x": NaN}', '{"free_gb": -Infinity}',
    '{"last_update": {"at": [1, {"b": NaN}]}}', '{"free_gb": 1%s}' % ("0" * 400), '{"x": 1e300}',
    json.dumps({"x": nested(300)}), json.dumps({"x": nested(300, list)}),
], ids=["infinity", "overflow", "nan", "minus-infinity", "inner-nan", "long-integer", "large-float", "deep-objects",
        "deep-lists"])
def test_a_poll_with_a_value_no_page_can_show_is_refused_and_changes_nothing(mac, info):
    client, m = mac
    assert poll(client, '{"protocol": 3, "free_gb": 42.5}').status_code == 200
    assert poll(client, info).status_code == 422
    assert m.hub.state["macbook"].info == {"protocol": 3, "free_gb": 42.5}
    pages_answer(client)


def info_of(levels: int) -> str:
    """`levels` containers, `info` itself included, as JSON text."""
    return '{"a":' * (levels - 1) + "{}" + "}" * (levels - 1)


@pytest.mark.parametrize("info, status", [
    (info_of(32), 200), (info_of(33), 422),
    ('{"x": 9223372036854775807}', 200), ('{"x": 9223372036854775808}', 422),
    ('{"x": -9223372036854775808}', 200), ('{"x": -9223372036854775809}', 422),
], ids=["32-levels", "33-levels", "largest", "too-large", "smallest", "too-small"])
def test_the_limits_of_what_a_runner_says(mac, info, status):
    """The plain numbers, as in docs/admin-api.md: 32 levels, and 64 bits."""
    client, m = mac
    assert poll(client, info).status_code == status
    assert m.hub.state["macbook"].info == (json.loads(info) if status == 200 else {})
    pages_answer(client)


@pytest.mark.parametrize("folder", [
    "/Volumes/My\u00a0Disk/ws", "/Volumes/\U0001f469\u200d\U0001f4bb/ws", "/Volumes/a\u3000b\u00ad/ws",
    "/Volumes/\u200f\u05e2\u05d1\u05e8\u05d9\u05ea\u200e/ws", "/Volumes/\u202eabc\u202c\u2066d\u2069/ws",
], ids=["no-break-space", "joined-emoji", "wide-space", "direction-marks", "direction-overrides"])
def test_a_session_is_told_the_folder_that_the_runner_has(mac, folder):
    client, m = mac
    assert poll(client, json.dumps({"protocol": 3, "workspaces": folder})).status_code == 200
    made = client.post("/sessions", json={"prompt": "x", "project": "mac-scratch"})
    assert made.status_code == 201, made.text
    sid = made.json()["id"]
    assert f"{folder}/{sid}" in m.db.sessions.get_session(sid)["context"][0]["content"]
    pages_answer(client)


@pytest.mark.parametrize("character", ["\n", "\r", "\t", "\0", "\x0b", "\x1b", "\x1c", "\x7f", "\x85", "\x9b", "\u2028",
                                       "\u2029"], ids=ascii)
def test_a_folder_that_would_break_the_prompts_line_is_left_out(mac, character):
    client, m = mac
    assert poll(client, json.dumps({"protocol": 3, "workspaces": f"/w{character}More text"})).status_code == 200
    assert m.hub.state["macbook"].info == {"protocol": 3}
    made = client.post("/sessions", json={"prompt": "x", "project": "mac-scratch"})
    assert made.status_code == 201
    assert "More text" not in m.db.sessions.get_session(made.json()["id"])["context"][0]["content"]


@pytest.mark.parametrize("half", ["\ud800", "\udfff"], ids=ascii)
def test_a_folder_with_half_a_surrogate_pair_is_not_taken(mac, half):
    """The reader of request bodies refuses it already; the field's own check does too."""
    client, m = mac
    assert poll(client, json.dumps({"protocol": 3, "workspaces": f"/w{half}"})).status_code == 422
    assert m.hub.state["macbook"].info == {}
    assert RunnerPoll(instance="i", info={"protocol": 3, "workspaces": f"/w{half}"}).info == {"protocol": 3}


def test_a_folder_may_have_1024_characters(mac):
    """The plain number, as in docs/admin-api.md."""
    client, m = mac
    longest = "/" + "w" * 1023
    assert poll(client, json.dumps({"protocol": 3, "workspaces": longest})).status_code == 200
    assert m.hub.state["macbook"].info == {"protocol": 3, "workspaces": longest}
    assert poll(client, json.dumps({"protocol": 3, "workspaces": longest + "w"})).status_code == 200
    assert m.hub.state["macbook"].info == {"protocol": 3}


def test_a_poll_without_a_usable_field_leaves_no_older_information(mac):
    client, m = mac
    assert poll(client, '{"protocol": 3, "free_gb": 42.5, "workspaces": "/old"}').status_code == 200
    assert poll(client, '{"free_gb": "plenty"}').status_code == 200
    assert m.hub.state["macbook"].info == {}
    pages_answer(client)


def test_a_field_of_another_type_is_left_out_and_the_runner_stays_connected(mac):
    client, m = mac
    odd = {"protocol": 3, "version": "4.3", "free_gb": "plenty", "workspaces": ["/w"], "last_update": "yesterday"}
    assert poll(client, json.dumps(odd)).status_code == 200
    assert m.hub.state["macbook"].info == {"protocol": 3, "version": "4.3"}
    for folder in ("/w\nMore text", "/" + "w" * 5000, ""):
        assert poll(client, json.dumps({"protocol": 3, "workspaces": folder})).status_code == 200
        assert m.hub.state["macbook"].info == {"protocol": 3}
    assert poll(client, '{"protocol": 3, "free_gb": true}').status_code == 200
    assert m.hub.state["macbook"].info == {"protocol": 3}
    pages_answer(client)
    for protocol in ("9" * 4000, "three"):          # shown as an invalid protocol
        assert poll(client, json.dumps({"protocol": protocol})).status_code == 200
        pages_answer(client)
    session = client.post("/sessions", json={"prompt": "x", "project": "mac-scratch"})
    assert session.status_code == 201, session.text


_COMMON = {"version": "4.2", "python": "3.9.6", "macos": "15.6", "arch": "arm64", "free_gb": 212.4,
           "workspaces": "/Users/Zoë Example/agent-workspaces", "sandbox": True,
           "repo_roots": ["/Users/Zoë Example/Projects"]}


@pytest.mark.parametrize("info", [
    {k: v for k, v in _COMMON.items() if k not in ("sandbox", "repo_roots")},
    {**_COMMON, "total_gb": 460.4},
    {**_COMMON, "total_gb": 460.4, "protocol": 2, "last_update": None},
    {**_COMMON, "total_gb": 460.4, "protocol": 3, "last_update": {
        "ok": False, "version": "", "at": 1798500000.25, "message": "update failed; " + "line\n" * 20000}},
], ids=["first", "no-protocol", "protocol-2", "protocol-3"])
def test_what_runners_of_each_version_send_is_kept_whole(mac, info):
    client, m = mac
    assert poll(client, json.dumps(info), "0" * 32).status_code == 200
    assert m.hub.state["macbook"].info == info
    pages_answer(client)


def test_a_runners_instance_is_short_and_logged_as_one_line(mac, caplog):
    client, _ = mac
    assert poll(client, "{}", "x" * 201).status_code == 422
    with caplog.at_level("INFO", logger="harness.remote"):
        assert poll(client, "{}", "ab\ncd").status_code == 200
    assert "runner macbook online (ab\\ncd)" in [r.getMessage() for r in caplog.records]
    assert poll(client, "{}", "x" * 200).status_code == 200


# metadata

@pytest.fixture
def app_client(tmp_path):
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    m._spawn = lambda *_args, **_kwargs: None
    with TestClient(create_app(m)) as client:
        app_id, auth = _key(client, "Planner", "sessions")
        yield client, m, app_id, auth


def create(client, auth, metadata, **headers):
    return client.post(SESSIONS, headers={**auth, **headers}, json={"prompt": "x", "metadata": metadata})


@pytest.mark.parametrize("kind", [dict, list])
def test_metadata_nested_too_deep_is_refused_before_anything_exists(app_client, tmp_path, kind):
    client, _, _, auth = app_client
    folders = sorted(tmp_path.rglob("workspaces/*"))
    for levels in (METADATA_LEVELS, 400, 900):   # inside the metadata object, which is a level itself
        answer = create(client, auth, {"a": nested(levels, kind)}, **{"Idempotency-Key": f"key-{levels}"})
        assert answer.status_code == 422, levels
        assert f"at most {METADATA_LEVELS} levels" in answer.text
    assert client.get(SESSIONS, headers=auth).json() == []
    assert sorted(tmp_path.rglob("workspaces/*")) == folders


@pytest.mark.parametrize("kind", [dict, list])
def test_metadata_may_nest_64_levels(app_client, kind):
    """The plain number, as in docs/app-api.md, with the metadata object itself."""
    client, _, _, auth = app_client
    assert create(client, auth, {"a": nested(63, kind)}).status_code == 201
    assert create(client, auth, {"a": nested(64, kind)}).status_code == 422


@pytest.mark.parametrize("kind", [dict, list])
def test_metadata_up_to_the_limit_is_stored_and_read_everywhere(app_client, kind):
    client, _, _, auth = app_client
    for levels in (30, METADATA_LEVELS - 1):
        metadata = {"a": nested(levels, kind)}
        answer = create(client, auth, metadata)
        assert answer.status_code == 201 and answer.json()["metadata"] == metadata
        sid = answer.json()["id"]
        assert client.get(f"{SESSIONS}/{sid}", headers=auth).json()["metadata"] == metadata
        assert client.patch(f"{SESSIONS}/{sid}", headers=auth, json={"title": "t"}).json()["metadata"] == metadata
        again = client.post(f"{SESSIONS}/{sid}/rerun", headers=auth)
        assert again.status_code == 201 and again.json()["metadata"] == metadata
    listed = client.get(SESSIONS, headers=auth)
    assert listed.status_code == 200 and len(listed.json()) == 4
    key = client.post("/keys", json={"name": "o", "kind": "owner", "scopes": ["admin"]}).json()["key"]
    owner = {"Authorization": f"Bearer {key}"}
    sid = create(client, owner, metadata).json()["id"]
    assert client.get(f"/sessions/{sid}").json()["app_metadata"] == metadata
    for path, headers in (("/sessions", {}), (SESSIONS, owner)):
        assert [s["id"] for s in client.get(path, headers=headers).json()] == [sid], path


def stored_deep(client, m, app_id, auth, levels: int, inside: str = "") -> str:
    """A stored session whose metadata nests `levels` levels, the innermost with the JSON text `inside`."""
    sid = create(client, auth, {"ticket": 991}).json()["id"]
    text = json.dumps({"ticket": 991, "a": 0}).replace("0}", '{"b":' * (levels - 2) + "{" + inside + "}" * levels)
    store = m.db.for_app(app_id)
    store.write(lambda: store.conn.execute("UPDATE sessions SET app_metadata = ?, status = 'done' WHERE id = ?",
                                           (text, sid)))
    return sid


@pytest.mark.parametrize("levels", [256, 400, 900])
def test_a_stored_session_with_deeper_metadata_is_readable(app_client, levels):
    client, m, app_id, auth = app_client
    sid = stored_deep(client, m, app_id, auth, levels)
    answer = client.get(f"{SESSIONS}/{sid}", headers=auth)
    assert answer.status_code == 200
    assert answer.json()["metadata"]["ticket"] == 991
    assert answer.json()["metadata"]["a"] == METADATA_NOT_SHOWN
    assert [s["id"] for s in client.get(SESSIONS, headers=auth).json()] == [sid]


def test_this_system_answers_as_deep_as_the_constant_says():
    """On Windows in CI this checks the 99 that the tests below imitate elsewhere."""
    assert ANSWER_LEVELS == _pydantic_core._recursion_limit


def metadata_answers(client, sid, auth) -> list[dict]:
    """The stored metadata in each answer that shows one session: read and renamed."""
    answers = [client.get(f"{SESSIONS}/{sid}", headers=auth),
               client.patch(f"{SESSIONS}/{sid}", headers=auth, json={"title": "t"})]
    assert [a.status_code for a in answers] == [200, 200]
    return [a.json()["metadata"] for a in answers]


@pytest.mark.parametrize("system", [WINDOWS_ANSWER_LEVELS, ANSWER_LEVELS], ids=["windows", "this-system"])
def test_a_stored_session_is_shown_whole_as_far_as_the_system_can_answer(app_client, monkeypatch, system):
    """Metadata over the limit for new sessions; the lower depth of Windows is imitated elsewhere."""
    client, m, app_id, auth = app_client
    monkeypatch.setattr(input_values, "ANSWER_LEVELS", system)
    for levels, inside, whole in ((METADATA_LEVELS + 1, '"c": 1', True), (system - 1, '"c": 1', True), (system, "", True),
                                  (system, '"c": 1', False), (system + 1, "", False)):
        sid = stored_deep(client, m, app_id, auth, levels, inside)
        stored = m.db.for_app(app_id).sessions.get_session(sid)["app_metadata"]
        shown = stored if whole else {"ticket": 991, "a": METADATA_NOT_SHOWN}
        assert metadata_answers(client, sid, auth) == [shown, shown], (levels, inside)


@pytest.mark.parametrize("kind", [dict, list])
@pytest.mark.parametrize("system", [WINDOWS_ANSWER_LEVELS, ANSWER_LEVELS], ids=["windows", "this-system"])
def test_each_top_level_value_of_stored_metadata_is_shown_whole_or_replaced_whole(app_client, monkeypatch, system, kind):
    """Values one level too deep beside values exactly at the limit, with objects and with lists. The metadata object
    is a level itself, and so is a number inside the innermost object or list."""
    client, m, app_id, auth = app_client
    monkeypatch.setattr(input_values, "ANSWER_LEVELS", system)

    def with_a_number_inside(levels: int):
        value = {"n": 1} if kind is dict else [1]
        for _ in range(levels - 1):
            value = {"a": value} if kind is dict else [value]
        return value
    fits = {"ticket": 991, "empty": nested(system - 1, kind), "number": with_a_number_inside(system - 2)}
    too_deep = {"empty too deep": nested(system, kind), "number too deep": with_a_number_inside(system - 1),
                "partly too deep": {"x": 1, "deep": nested(system - 1, kind)}}
    sid = create(client, auth, {}).json()["id"]
    m.db.for_app(app_id).sessions.update_session(sid, app_metadata={**too_deep, **fits}, status="done")
    shown = {**dict.fromkeys(too_deep, METADATA_NOT_SHOWN), **fits}
    assert metadata_answers(client, sid, auth) == [shown, shown]


def test_new_metadata_leaves_room_for_what_a_server_on_windows_can_answer(app_client, monkeypatch):
    """The deepest new metadata, with a value inside and with all that an answer puts around it, in as many levels as
    Windows has: the levels that this system has more are filled up. Fails everywhere if METADATA_LEVELS is too high."""
    client, m, app_id, auth = app_client
    monkeypatch.setattr("harness.manager.shown_metadata", lambda metadata: metadata)
    more_here = _pydantic_core._recursion_limit - WINDOWS_ANSWER_LEVELS
    sid = stored_deep(client, m, app_id, auth, METADATA_LEVELS + more_here, '"c": 1')
    stored = m.db.for_app(app_id).sessions.get_session(sid)["app_metadata"]
    assert metadata_answers(client, sid, auth) == [stored, stored]


@pytest.mark.parametrize("levels", [METADATA_LEVELS + 1, 400])
def test_a_rerun_of_a_stored_session_with_deeper_metadata_is_refused(app_client, levels):
    client, m, app_id, auth = app_client
    sid = stored_deep(client, m, app_id, auth, levels)
    answer = client.post(f"{SESSIONS}/{sid}/rerun", headers=auth)
    assert answer.status_code == 422 and f"at most {METADATA_LEVELS} levels" in answer.json()["detail"]
    assert [s["id"] for s in client.get(SESSIONS, headers=auth).json()] == [sid]


@needs_host_git
@pytest.mark.parametrize("levels", [METADATA_LEVELS + 1, 400])
def test_a_fork_of_a_stored_session_with_deeper_metadata_is_refused(tmp_path, levels):
    async def body():
        m, s = await started(tmp_path)
        m.db.sessions.update_session(s["id"], app_metadata={"a": nested(levels - 1)})
        folders = sorted(tmp_path.rglob("workspaces/*"))
        rows = len(m.db.accounts.audit_page(500)["items"])
        with pytest.raises(HarnessError) as refused:
            await m.fork(s["id"], 1, "carry on")
        assert refused.value.status == 422
        assert sorted(tmp_path.rglob("workspaces/*")) == folders
        assert len(m.db.sessions.list_sessions()) == 1 and len(m.db.accounts.audit_page(500)["items"]) == rows
        await m.stop()
    asyncio.run(body())


# numbers written as text

LONG = "9" * 5000


@pytest.mark.parametrize("limit", ["9" * 20, "-" + "9" * 20, str(2**63 // 5 + 1)])
def test_a_session_list_limit_out_of_range_is_refused(app_client, limit):
    client, _, _, auth = app_client
    assert client.get(f"{SESSIONS}?limit={limit}", headers=auth).status_code == 422
    assert client.get(f"{SESSIONS}?limit=100000", headers=auth).status_code == 200


def test_an_audit_position_out_of_range_is_refused(app_client):
    client, _, _, auth = app_client
    for path, headers in (("/api/v1/audit", auth), (f"{PREFIX}/audit", {})):
        assert client.get(f"{path}?before_id={'9' * 20}", headers=headers).status_code == 422, path
        assert client.get(f"{path}?before_id=5", headers=headers).status_code == 200, path


def test_event_positions_that_are_no_plain_number_are_refused(app_client):
    client, _, _, auth = app_client
    sid = create(client, auth, {}).json()["id"]
    own = client.post("/sessions", json={"prompt": "x"}).json()["id"]
    chat = client.post("/chats", json={"prompt": "x"}).json()["id"]
    for path, headers in ((f"{SESSIONS}/{sid}/events", auth), (f"/sessions/{own}/events", {}),
                          (f"/chats/{chat}/events", {})):
        def read(value: str | bytes | None = None, after: str = "0", path=path, headers=headers):
            sent = {**headers, **({"Last-Event-ID": value} if value is not None else {})}
            return client.get(f"{path}?follow=false&after={after}", headers=sent)
        everything = read().text
        first = re.search(r"^id: (\d+)$", everything, re.M)[1]
        for value in ("9" * 30, LONG):
            answer = read(value)
            assert answer.status_code == 400 and "Last-Event-ID" in answer.json()["detail"], (path, value[:9])
        assert f"id: {first}\n" not in read(first).text              # resumes after it
        assert read("9" * 18).text == ": connected\n\n"
        assert read("abc").text == read("").text == everything      # no position of this server's: ignored, as before
        for after in ("9" * 20, "-" + "9" * 20):
            assert read(after=after).status_code == 422


def test_a_superscript_digit_is_no_event_position():
    """On its own: the test client can't send the one byte that a header decodes to this."""
    request = Request({"type": "http", "headers": [(b"last-event-id", b"\xb2")]})
    with pytest.raises(HarnessError) as refused:
        resume_after(request, 0)
    assert refused.value.status == 400


@pytest.mark.parametrize("cron", ["*/² * * * *", "² * * * *", "1-² * * * *", f"{LONG} * * * *", f"*/{LONG} * * * *",
                                  "*/٣ * * * *"])
def test_a_schedule_with_a_number_that_is_not_plain_is_refused_in_words(tmp_path, cron):
    cfg = make_cfg(tmp_path)
    cfg.jobs.enabled = True
    with TestClient(create_app(Manager(cfg, chat=Script([])))) as client:
        preview = client.get("/jobs/preview", params={"cron": cron})
        assert preview.status_code == 200 and preview.json()["ok"] is False      # as for every other bad schedule
        made = client.post("/jobs", json={"name": "j", "prompt": "p", "cron": cron})
        assert made.status_code == 400 and client.get("/jobs").json() == []
        for text in (preview.json()["error"], made.json()["detail"]):
            assert ("isn't a number" in text or "bad step" in text) and len(text) < 200


@pytest.mark.parametrize("header", [f"web/{LONG}", "web/٣".encode()])
def test_a_client_version_that_is_not_plain_is_an_invalid_identity(app_client, header):
    client, _, _, auth = app_client
    answer = client.get(SESSIONS, headers={**auth, "X-Agent-Harness-Client": header})
    assert answer.status_code == 400 and answer.json()["error"]["code"] == "invalid_client_identity"
