"""An `Idempotency-Key` from every sender (harness/idempotency.py): a message to a session or a chat, a new session and
a new chat, sent again after a lost answer, are done once. tests/test_idempotent_create.py has an App's new session."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import idempotency
from harness.admin import PREFIX
from harness.api import create_app
from harness.app_stores import APP_STORE_FILE, WEB_APP_ID
from harness.config import GuestAccess
from harness.llm import Completion
from harness.manager import Manager

from test_api import wait_for
from test_app_stores import rows
from test_daemon import Script, make_cfg
from test_household import ALICE, BOB, GUEST, OWNER, H, create_member

KEY = "0b7c9a52-made-up"


def _start(tmp_path) -> tuple[TestClient, Manager]:
    """An app whose manager lists in `m.spawned` the runs it started."""
    cfg = make_cfg(tmp_path)
    cfg.allowed_logins = [OWNER]
    cfg.guests = [GuestAccess(login=GUEST, until="2099-01-01T00:00:00Z")]
    m = Manager(cfg, chat=Script([Completion(content="ok")]))
    m.spawned = []
    spawn = m._spawn

    def counting(sid, recovered=False):
        m.spawned.append(sid)
        spawn(sid, recovered)
    m._spawn = counting
    return TestClient(create_app(m)), m


def _post(client, path: str, who: dict, body: dict, key: str | None = KEY):
    return client.post(path, json=body, headers={**who, **({idempotency.HEADER: key} if key is not None else {})})


def _idle(m, sid: str) -> None:
    wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)


def _messages(m, sid: str) -> list[str]:
    return [e["data"]["content"] for e in m.db.sessions.events(sid) if e["type"] == "user_message"]


def _token(client, kind: str, *scopes: str) -> dict:
    made = client.post("/keys", json={"name": f"a {kind}", "kind": kind, "scopes": list(scopes)}, headers=H(OWNER))
    return {"Authorization": f"Bearer {made.json()['key']}"}


def _sender(client, name: str) -> tuple[dict, str]:
    """The headers of a sender, and the address under which it starts its sessions (or chats)."""
    if name == "member":
        create_member(client, ALICE, "Alice")
    return {"the owner's page": lambda: (H(OWNER), "/sessions"),
            "a chat of the owner": lambda: (H(OWNER), "/chats"),
            "member": lambda: (H(ALICE), "/sessions"),
            "owner on /api/v1": lambda: (H(OWNER), "/api/v1/sessions"),
            "owner token": lambda: (_token(client, "owner", "admin", "sessions"), "/api/v1/sessions"),
            "owner token of a client": lambda: (_token(client, "owner", "admin", "sessions"), PREFIX + "/sessions"),
            "app": lambda: (_token(client, "app", "sessions"), "/api/v1/sessions"),
            "device": lambda: (_token(client, "device", "sessions"), "/api/v1/sessions")}[name]()


SENDERS = ["the owner's page", "a chat of the owner", "member", "owner on /api/v1", "owner token",
           "owner token of a client", "app", "device"]


@pytest.mark.parametrize("name", SENDERS)
def test_what_is_sent_again_with_its_key_is_done_once(tmp_path, name):
    client, m = _start(tmp_path)
    with client:
        who, path = _sender(client, name)
        first = _post(client, path, who, {"prompt": "plan dinner"})
        assert first.status_code == 201 and idempotency.REPLAYED_HEADER not in first.headers
        sid = first.json()["id"]
        _idle(m, sid)
        again = _post(client, path, who, {"prompt": "plan dinner"})
        assert again.status_code == 200 and again.headers[idempotency.REPLAYED_HEADER] == "true"
        assert again.json()["id"] == sid and again.json().keys() == client.get(f"{path}/{sid}", headers=who).json().keys()

        sent = _post(client, f"{path}/{sid}/messages", who, {"content": "for two"}, "message-1")
        assert sent.status_code == 200 and idempotency.REPLAYED_HEADER not in sent.headers
        _idle(m, sid)
        events = m.db.sessions.events(sid)
        again = _post(client, f"{path}/{sid}/messages", who, {"content": "for two"}, "message-1")
        assert again.status_code == 200 and again.headers[idempotency.REPLAYED_HEADER] == "true"
        assert again.json()["id"] == sid and again.json()["status"] == "done"
        assert m.db.sessions.events(sid) == events and _messages(m, sid) == ["plan dinner", "for two"]
        assert m.spawned == [sid, sid]  # one run for the session, one for the message

        # Another content under a used key is refused, and the refusal shows nothing of the first.
        for path_, body in ((path, {"prompt": "plan lunch"}), (f"{path}/{sid}/messages", {"content": "for ten"}),
                            (f"{path}/{sid}/messages", {"content": "plan dinner"})):
            refused = _post(client, path_, who, body)
            assert refused.status_code == 409 and refused.json()["error"]["code"] == idempotency.CONFLICT
            assert "dinner" not in refused.text and sid not in refused.text
        assert _messages(m, sid) == ["plan dinner", "for two"]


@pytest.mark.parametrize("name", ["the owner's page", "a chat of the owner", "app"])
def test_without_a_key_everything_is_sent_as_often_as_it_is_asked_for(tmp_path, name):
    client, m = _start(tmp_path)
    with client:
        who, path = _sender(client, name)
        made = [_post(client, path, who, {"prompt": "plan dinner"}, None) for _ in range(2)]
        assert [r.status_code for r in made] == [201, 201] and made[0].json()["id"] != made[1].json()["id"]
        sid = made[0].json()["id"]
        for _ in range(2):
            _idle(m, sid)
            assert _post(client, f"{path}/{sid}/messages", who, {"content": "for two"}, None).status_code == 200
        assert _messages(m, sid) == ["plan dinner", "for two", "for two"]


@pytest.mark.parametrize("path", ["/sessions", "/chats"])
def test_a_message_sent_again_while_the_first_request_is_at_work_is_sent_once(tmp_path, path):
    client, m = _start(tmp_path)
    with client:
        sid = _post(client, path, H(OWNER), {"prompt": "plan dinner"}, None).json()["id"]
        _idle(m, sid)
        ended, send, inside = asyncio.Event(), m.send, []

        async def hold() -> None:  # the last run is still wrapping up: a message waits for that, before its write
            m._spawn_task(sid, ended.wait())
        client.portal.call(hold)

        async def counted(*args, **kwargs):
            inside.append(1)
            if len(inside) == 2:  # the first one waits; the second one does too when this callback runs
                asyncio.get_running_loop().call_soon(ended.set)
            return await send(*args, **kwargs)
        m.send = counted
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(
                lambda _: _post(client, f"{path}/{sid}/messages", H(OWNER), {"content": "for two"}), range(2)))
        assert len(inside) == 2 and [a.status_code for a in answers] == [200, 200]
        assert _messages(m, sid) == ["plan dinner", "for two"]
        assert sorted(a.headers.get(idempotency.REPLAYED_HEADER, "") for a in answers) == ["", "true"]


def test_a_key_is_known_after_a_restart_and_after_the_workspace_is_gone(tmp_path):
    client, m = _start(tmp_path)
    with client:
        sid = _post(client, "/sessions", H(OWNER), {"prompt": "plan dinner"}).json()["id"]
        _idle(m, sid)
        assert _post(client, f"/sessions/{sid}/messages", H(OWNER), {"content": "for two"}, "m").status_code == 200
        _idle(m, sid)
        m.db.sessions.update_session(sid, workspace_removed=1)
    client, m = _start(tmp_path)
    with client:
        assert _post(client, "/sessions", H(OWNER), {"prompt": "plan dinner"}).json()["id"] == sid
        again = _post(client, f"/sessions/{sid}/messages", H(OWNER), {"content": "for two"}, "m")
        assert again.status_code == 200 and again.headers[idempotency.REPLAYED_HEADER] == "true"
        assert _post(client, f"/sessions/{sid}/messages", H(OWNER), {"content": "for two"}, "n").status_code == 409
        assert m.spawned == [] and _messages(m, sid) == ["plan dinner", "for two"]


def test_a_key_belongs_to_one_sender(tmp_path):
    client, m = _start(tmp_path)
    with client:
        create_member(client, ALICE, "Alice")
        create_member(client, BOB, "Bob")
        senders = [(H(OWNER), "/sessions"), (H(ALICE), "/sessions"), (H(BOB), "/api/v1/sessions"), _sender(client, "app"),
                   _sender(client, "app"), _sender(client, "device")]
        made = [_post(client, path, who, {"prompt": f"plan {n}"}) for n, (who, path) in enumerate(senders)]
        assert [r.status_code for r in made] == [201] * len(senders)  # nobody meets a key of another
        ids = [r.json()["id"] for r in made]
        assert len(set(ids)) == len(senders)
        for n, (who, path) in enumerate(senders):
            assert _post(client, path, who, {"prompt": f"plan {n}"}).json()["id"] == ids[n]
        # Somebody else's session is not found, whether the key was used there or not; a guest may not send at all.
        _idle(m, ids[0])
        assert _post(client, f"/sessions/{ids[0]}/messages", H(OWNER), {"content": "secret"}, "m").status_code == 200
        for key in ("m", "never-used"):
            other = _post(client, f"/sessions/{ids[0]}/messages", H(ALICE), {"content": "secret"}, key)
            assert other.status_code == 404 and "secret" not in other.text
            assert _post(client, "/sessions", H(GUEST), {"prompt": "plan 0"}, key).status_code == 403


def test_a_key_used_in_one_session_is_refused_in_another(tmp_path):
    client, m = _start(tmp_path)
    with client:
        first, other = [_post(client, "/sessions", H(OWNER), {"prompt": "plan dinner"}, None).json()["id"] for _ in "ab"]
        _idle(m, first)
        _idle(m, other)
        assert _post(client, f"/sessions/{first}/messages", H(OWNER), {"content": "for two"}).status_code == 200
        refused = _post(client, f"/sessions/{other}/messages", H(OWNER), {"content": "for two"})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == idempotency.CONFLICT
        assert _messages(m, other) == ["plan dinner"]


def test_one_key_on_two_addresses_is_two_requests(tmp_path):
    """`/sessions` and `/api/v1/sessions` fill in different defaults, so the same text may mean another request."""
    client, m = _start(tmp_path)
    with client:
        full = {"prompt": "plan dinner", "project": "scratch", "backend": "local"}
        assert _post(client, "/sessions", H(OWNER), full).status_code == 201
        for body in ({"prompt": "plan dinner"}, full):
            refused = _post(client, "/api/v1/sessions", H(OWNER), body)
            assert refused.status_code == 409 and refused.json()["error"]["code"] == idempotency.CONFLICT
        # The owner API is the same address under another prefix.
        assert _post(client, PREFIX + "/sessions", H(OWNER), full).headers[idempotency.REPLAYED_HEADER] == "true"
        assert len(m.spawned) == 1


@pytest.mark.parametrize("name", ["the owner's page", "a chat of the owner", "app"])
def test_a_new_session_under_the_key_of_a_message_that_is_written_meanwhile_is_refused(tmp_path, name):
    client, m = _start(tmp_path)
    with client:
        who, path = _sender(client, name)
        sid = _post(client, path, who, {"prompt": "plan dinner"}, None).json()["id"]
        _idle(m, sid)
        sender = m.db.app_of(sid) or "owner"
        store, create = m.db.for_app(m.db.app_of(sid)), m.create
        workspaces = sorted(Path(m.cfg.data_dir).rglob("workspaces/*"))

        def late(*args, **kwargs):  # the look found the key free; now the write of a message with it lands
            message = idempotency.new_record(sender, KEY, {"content": "for two"}, f"message:{sid}")
            store.sessions.insert_idempotency_key({**message, "session_id": sid})
            return create(*args, **kwargs)
        m.create = late
        refused = _post(client, path, who, {"prompt": "plan lunch"})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == idempotency.CONFLICT
        assert m.spawned == [sid] and sorted(Path(m.cfg.data_dir).rglob("workspaces/*")) == workspaces


@pytest.mark.parametrize("key", [None, KEY])
def test_a_message_to_a_chat_that_is_deleted_while_it_waits_is_not_found(tmp_path, key):
    client, m = _start(tmp_path)
    with client:
        sid = _post(client, "/chats", H(OWNER), {"prompt": "plan dinner"}, None).json()["id"]
        _idle(m, sid)
        ended, send = asyncio.Event(), m.send

        async def hold() -> None:  # the last run is still wrapping up: a message waits for that
            m._spawn_task(sid, ended.wait())
        client.portal.call(hold)

        def delete() -> None:
            m.delete_chat(sid)
            ended.set()

        async def waiting(*args, **kwargs):
            asyncio.get_running_loop().call_soon(delete)
            return await send(*args, **kwargs)
        m.send = waiting
        gone = _post(client, f"/chats/{sid}/messages", H(OWNER), {"content": "for two"}, key)
        assert gone.status_code == 404 and m.spawned == [sid]
        store = Path(m.cfg.data_dir) / "apps" / WEB_APP_ID / APP_STORE_FILE
        assert rows(store, "SELECT COUNT(*) FROM idempotency_keys") == [(0,)]


def test_a_refused_message_leaves_its_key_free(tmp_path):
    client, m = _start(tmp_path)
    with client:
        sid = _post(client, "/sessions", H(OWNER), {"prompt": "plan dinner"}, None).json()["id"]
        _idle(m, sid)
        url = f"/sessions/{sid}/messages"
        assert _post(client, url, H(OWNER), {"content": "  "}).status_code == 400
        m.operations[sid] = "rewind"
        assert _post(client, url, H(OWNER), {"content": "for two"}).status_code == 409
        del m.operations[sid]
        sent = _post(client, url, H(OWNER), {"content": "for two"})
        assert sent.status_code == 200 and idempotency.REPLAYED_HEADER not in sent.headers
        for bad in ("", "x" * 129, "a/b"):
            refused = _post(client, url, H(OWNER), {"content": "for two"}, bad)
            assert refused.status_code == 400 and refused.json()["error"]["code"] == "invalid_idempotency_key"


def test_an_erased_chat_leaves_no_trace_of_its_content_in_its_keys(tmp_path, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(idempotency, "clock", lambda: now[0])
    client, m = _start(tmp_path)
    with client:
        sid = _post(client, "/chats", H(OWNER), {"prompt": "yes"}, "new").json()["id"]
        _idle(m, sid)
        assert _post(client, f"/chats/{sid}/messages", H(OWNER), {"content": "yes"}, "m-1").status_code == 200
        _idle(m, sid)
        store = Path(m.cfg.data_dir) / "apps" / WEB_APP_ID / APP_STORE_FILE
        kept = dict(rows(store, "SELECT key_hash, request_digest FROM idempotency_keys"))
        assert len(kept) == 2
        assert client.delete(f"/chats/{sid}", headers=H(OWNER)).status_code == 200
        assert rows(store, "SELECT DISTINCT session_id FROM idempotency_keys") == [("",)]
        # A short text can't be guessed from what is left: its digest holds the key, which is kept only as a hash.
        same = idempotency.new_record("owner", "m-2", {"content": "yes"}, f"message:{sid}")
        assert same["request_digest"] not in kept.values()
        assert not {"m-1", "new", "yes"} & {*kept, *kept.values()}

        gone = _post(client, "/chats", H(OWNER), {"prompt": "yes"}, "new")
        assert gone.status_code == 410 and gone.json()["error"]["code"] == idempotency.ERASED
        assert _post(client, f"/chats/{sid}/messages", H(OWNER), {"content": "yes"}, "m-1").status_code == 404
        now[0] += idempotency.WINDOW_SECONDS  # the keys are free again, and the next one removes what was kept
        assert _post(client, "/chats", H(OWNER), {"prompt": "yes"}, "new").status_code == 201
        assert rows(store, "SELECT COUNT(*) FROM idempotency_keys") == [(1,)]


def test_the_api_document_describes_the_key_on_every_address_that_takes_it(tmp_path):
    client, _ = _start(tmp_path)
    with client:
        paths = client.get("/openapi.json", headers=H(OWNER)).json()["paths"]
        features = client.get("/api/v1", headers=H(OWNER)).json()["features"]
    takes = {path for path, item in paths.items()
             if any(p["name"] == idempotency.HEADER for p in item.get("post", {}).get("parameters", []))}
    assert takes == {"/api/v1/sessions", "/api/v1/sessions/{ref}/messages",
                     *(prefix + path for prefix in ("", PREFIX) for path in (
                         "/sessions", "/sessions/{ref}/messages", "/chats", "/chats/{ref}/messages"))}
    for path in takes:
        post = paths[path]["post"]
        assert idempotency.REPLAYED_HEADER in post["responses"]["200"]["headers"]
        assert idempotency.CONFLICT in post["responses"]["409"]["description"]
    assert features["idempotent_create"] is True and features["idempotent_messages"] is True


def test_the_sdk_sends_the_key_of_a_message(tmp_path):
    from sdk.harness_client import Harness

    client, m = _start(tmp_path)
    with client:
        who, _ = _sender(client, "app")
        client.headers.update(who)
        sdk = Harness("http://testserver")
        sdk.client.close()
        sdk.client = client
        sid = sdk.create_session("plan dinner")["id"]
        for _ in range(2):
            _idle(m, sid)
            assert sdk.send(sid, "for two", idempotency_key="m")["id"] == sid
        assert _messages(m, sid) == ["plan dinner", "for two"]
