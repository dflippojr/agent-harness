"""Per-member API keys for hosted Claude Code and Codex (#393): storage, routing, isolation and the canary.

No provider is contacted (the key check is a stub) and no container starts (sessions are built, not run)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import sqlite3

import pytest

from harness import cli_domains, credential_sources, member_keys
from harness.cli_backends import ClaudeSession, CliBackendError
from harness.config import BackendConfig
from harness.admin import PREFIX
from harness.app_stores import WEB_APP_ID
from harness.manager import HarnessError
from harness.member_keys import MemberKeys
from test_household import ALICE, BOB, OWNER, H, create_member, household

CANARY = "sk-ant-api03-CANARYcanary7f3a9c1e2b4d5d6e7f"
OTHER = "sk-ant-api03-OTHERother0a1b2c3d4e5f6a7b8c"
OAI = "sk-proj-CANARYopenai0a1b2c3d4e5f6a7b8c9d"
OWNER_TOKEN = "owner-token-must-never-reach-a-member"
OWNER_KEY = "owner-key-must-never-reach-a-member"
KEYS = "/api/v1/me/api-keys"


@contextlib.contextmanager
def setup(tmp_path, monkeypatch):
    client, m = household(tmp_path)
    token, key = tmp_path / "owner.token", tmp_path / "owner.key"
    token.write_text(OWNER_TOKEN, encoding="utf-8")
    key.write_text(OWNER_KEY, encoding="utf-8")
    m.cfg.backends["claude"] = BackendConfig(enabled=True, model="claude-opus-5", max_sessions=3, auth="api_key",
                                              api_key_file=str(key), oauth_token_file=str(token))
    m.cfg.backends["codex"] = BackendConfig(enabled=True, model="gpt-5.6-sol", max_sessions=3)
    m.member_keys._probe = lambda _backend, k: (k == CANARY, "the provider rejected this key")
    monkeypatch.setattr(m, "_spawn", lambda sid: None)   # sessions are created, not run
    client.__enter__()
    try:
        ids = {login: create_member(client, login, login.split("@")[0].title())["user_id"] for login in (ALICE, BOB)}
        yield client, m, ids
    finally:
        client.__exit__(None, None, None)


def put(client, login, backend, key):
    return client.put(f"{KEYS}/{backend}", json={"key": key}, headers=H(login))


# --- storage -----------------------------------------------------------------------------------------------------

def test_the_key_is_sealed_in_the_database_and_bound_to_its_member(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        a, b = ids[ALICE], ids[BOB]
        assert put(client, ALICE, "claude", CANARY).status_code == 200
        raw = sqlite3.connect(m.cfg.db_path).execute("SELECT ciphertext, last4 FROM member_api_keys").fetchall()
        assert len(raw) == 1 and CANARY.encode() not in bytes(raw[0][0]) and raw[0][1] == CANARY[-4:]
        assert m.member_keys.get(a, "claude") == CANARY
        assert m.member_keys.get(b, "claude") == ""
        # The row moved to another member does not open: the ciphertext is bound to (member, backend).
        row = m.db.accounts.member_api_key(a, "claude")
        m.db.accounts.set_member_api_key(b, "claude", bytes(row["ciphertext"]), "xxxx")
        assert m.member_keys.get(b, "claude") == ""
        # A lost or replaced master key leaves the member without a key rather than with a wrong one.
        (m.cfg.data_dir / member_keys.KEY_FILE).unlink()
        fresh = MemberKeys(m.cfg, m.db)
        assert fresh.get(a, "claude") == ""


def test_a_canary_key_never_reaches_responses_logs_events_or_the_database_in_clear(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        seen = [put(client, ALICE, "claude", CANARY), client.get(KEYS, headers=H(ALICE)),
                client.post(f"{KEYS}/claude/test", headers=H(ALICE)),
                put(client, ALICE, "claude", "x"), client.put(f"{KEYS}/claude", content=CANARY, headers=H(ALICE))]
        s = client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "claude"}, headers=H(ALICE)).json()
        seen += [client.get(f"/api/v1/sessions/{s['id']}", headers=H(ALICE))]
        for r in seen:
            assert CANARY not in r.text and CANARY not in json.dumps(dict(r.headers))
        body = client.get(KEYS, headers=H(ALICE)).json()
        claude = next(k for k in body["keys"] if k["backend"] == "claude")
        assert claude["configured"] and claude["last4"] == CANARY[-4:]
        assert "may incur provider API charges" in body["billing_warning"]
        assert CANARY not in caplog.text
        # The main store has the accounts and their audit; the owner's and members' sessions are in Web's.
        web = m.db.store_path(WEB_APP_ID)
        found = {}
        for store in (m.cfg.db_path, web):
            for table in ("sessions", "events", "account_audit", "usage"):
                with contextlib.closing(sqlite3.connect(store)) as conn:
                    found[store, table] = conn.execute(f"SELECT * FROM {table}").fetchall()
                assert CANARY not in repr(found[store, table]), (store, table)
            for file in (store, store.with_name(store.name + "-wal")):
                assert not file.exists() or CANARY.encode() not in file.read_bytes(), file
        # Rows were there to read, in the store that holds each.
        assert found[m.cfg.db_path, "account_audit"] and s["id"] in repr(found[web, "sessions"])


def test_the_key_endpoints_are_for_the_signed_in_member_alone(tmp_path, monkeypatch):
    async def no_volumes(*_args, **_kwargs):  # removing a member's CLI state never reaches Docker here
        return None
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", no_volumes)
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        # The owner is refused these member routes: tests/test_authz_matrix.py
        assert client.put(f"{KEYS}/cursor", json={"key": CANARY}, headers=H(ALICE)).status_code == 400
        assert put(client, ALICE, "claude", "short").status_code == 400
        assert put(client, ALICE, "claude", CANARY).status_code == 200
        # Bob sees nothing of Alice's key, and cannot test or delete it.
        bob = client.get(KEYS, headers=H(BOB)).json()
        assert not any(k["configured"] for k in bob["keys"])
        assert client.post(f"{KEYS}/claude/test", headers=H(BOB)).status_code == 409
        assert client.delete(f"{KEYS}/claude", headers=H(BOB)).status_code == 200
        assert m.member_keys.has(ids[ALICE], "claude")
        ok = client.post(f"{KEYS}/claude/test", headers=H(ALICE)).json()
        assert ok["ok"] is True
        assert put(client, ALICE, "claude", OTHER).status_code == 200
        bad = client.post(f"{KEYS}/claude/test", headers=H(ALICE)).json()
        assert bad["ok"] is False and OTHER not in json.dumps(bad)


# --- sessions ----------------------------------------------------------------------------------------------------

def test_a_member_without_a_key_has_hosted_backends_unavailable_and_never_the_owners_credentials(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        r = client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "claude"}, headers=H(ALICE))
        assert r.status_code == 403 and r.json()["error"]["code"] == "member_api_key_required"
        assert "API key" in r.json()["error"]["message"]
        assert client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "cursor"}, headers=H(ALICE)).status_code == 403
        # A session that somehow reaches the runner has a denied credential, whatever the owner configured.
        s = {"backend": "claude", "app_id": "", "end_user": member_keys.end_user_id(ids[ALICE]), "run": {}}
        credential = m.runner._backend_credential(s)
        assert credential["policy"] == "denied" and credential["key"] == "" and credential["source"] == "member_api_key"
        with pytest.raises(CliBackendError) as e:
            m.runner._cli_credentials("sid", s, "claude")
        assert e.value.code == member_keys.REQUIRED
        # The source refuses before a container exists.
        source = credential_sources.select("", s["end_user"])
        assert source is member_keys.SOURCE
        with pytest.raises(credential_sources.CredentialRefused) as refused:
            asyncio.run(source.ready("claude", m.cfg.backends["claude"], "", s["end_user"]))
        assert refused.value.code == member_keys.REQUIRED
        # The local model still works.
        assert client.post("/api/v1/sessions", json={"prompt": "hi"}, headers=H(ALICE)).status_code == 201


def test_a_member_with_a_key_runs_on_that_key_alone(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        assert put(client, ALICE, "claude", CANARY).status_code == 200
        assert put(client, BOB, "claude", OTHER).status_code == 200
        r = client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "claude"}, headers=H(ALICE))
        assert r.status_code == 201, r.text
        row = m.db.sessions.get_session(r.json()["id"])
        assert row["end_user"] == member_keys.end_user_id(ids[ALICE]) and row["app_id"] == ""
        # The key the runner uses is proved through the runner in the next test.
        # Codex needs its own key.
        assert client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "codex"},
                           headers=H(ALICE)).status_code == 403
        assert put(client, ALICE, "codex", OAI).status_code == 200
        assert client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "codex"},
                           headers=H(ALICE)).status_code == 201


def test_an_app_cannot_name_a_member_as_its_end_user(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        assert not cli_domains.valid_end_user(member_keys.end_user_id(ids[ALICE]))
        assert cli_domains.valid_end_user("dana")
        app = {"id": "app-1", "name": "x"}
        with pytest.raises(HarnessError) as e:
            m.check_end_user(member_keys.end_user_id(ids[ALICE]), app, "claude")
        assert e.value.code == "invalid_end_user"
        # And the member source never selects an App's request, nor does the end-user source select a member.
        assert credential_sources.select("", member_keys.end_user_id(ids[ALICE])) is member_keys.SOURCE
        assert credential_sources.select("app-1", "dana") is not member_keys.SOURCE


# --- removal -----------------------------------------------------------------------------------------------------

def test_deleting_the_key_stops_new_sessions_and_removes_it(tmp_path, monkeypatch):
    removed = []

    async def fake_drop(end_users_app, users, backends=()):
        removed.append((end_users_app, users, tuple(backends)))
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", fake_drop)
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        assert put(client, ALICE, "claude", CANARY).status_code == 200
        assert client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "claude"},
                           headers=H(ALICE)).status_code == 201
        assert client.delete(f"{KEYS}/claude", headers=H(ALICE)).status_code == 200
        assert m.db.accounts.member_api_keys(ids[ALICE]) == []
        assert removed == [("", [member_keys.end_user_id(ids[ALICE])], ("claude",))]
        r = client.post("/api/v1/sessions", json={"prompt": "hi", "backend": "claude"}, headers=H(ALICE))
        assert r.status_code == 403 and r.json()["error"]["code"] == "member_api_key_required"


def test_disabling_a_member_deletes_their_keys(tmp_path, monkeypatch):
    async def fake_drop(*_a, **_k):
        return None
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", fake_drop)
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        assert put(client, ALICE, "claude", CANARY).status_code == 200
        assert put(client, BOB, "claude", OTHER).status_code == 200
        r = client.patch(f"{PREFIX}/accounts/{ids[ALICE]}", json={"enabled": False}, headers=H(OWNER))
        assert r.status_code == 200, r.text
        assert m.db.accounts.member_api_keys(ids[ALICE]) == []
        assert m.member_keys.get(ids[BOB], "claude") == OTHER


# --- accounting --------------------------------------------------------------------------------------------------

def test_a_members_usage_is_tallied_on_their_own_id(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        mine = member_keys.end_user_id(ids[ALICE])
        m.db.usage.record_usage("claude", "s1", "", 100, 20, 0.5, "api_key", "member_api_key", mine)
        m.db.usage.record_usage("claude", "s2", "", 7, 3, 0.1, "api_key", "member_api_key", member_keys.end_user_id(ids[BOB]))
        body = client.get(KEYS, headers=H(ALICE)).json()
        assert body["usage"]["claude"] == {"sessions": 1, "prompt_tokens": 100, "completion_tokens": 20}
        assert body["usage"]["codex"]["sessions"] == 0


def test_a_members_hosted_session_runs_through_the_runner_on_their_key(tmp_path, monkeypatch):
    import sys
    from test_daemon import wait_status
    from test_phase8 import FAKE_CLAUDE
    fake = tmp_path / "fake_claude.py"
    fake.write_text(FAKE_CLAUDE, encoding="utf-8")
    started = {}

    with setup(tmp_path, monkeypatch) as (client, m, ids):
        monkeypatch.undo()                      # sessions run for real this time (the stubs above are not needed)
        m.member_keys._probe = lambda *_a: (True, "")

        def factory(**kwargs):
            session = ClaudeSession(**kwargs, command=[sys.executable, "-u", str(fake), "echo", str(tmp_path / "s.jsonl")])
            started.update(api_key=session.api_key, end_user=kwargs.get("end_user"), app_id=kwargs.get("app_id"))
            return session
        m.runner.cli_factory = factory
        m.runner._backend_slots = {"claude": asyncio.Semaphore(3)}
        assert put(client, ALICE, "claude", CANARY).status_code == 200

        async def run():
            sid = m.create("hi", backend="claude", owner_id=ids[ALICE])["id"]
            await wait_status(m, sid, "done", "failed", "cancelled")
            return sid
        sid = asyncio.run(run())
        assert started == {"api_key": CANARY, "end_user": member_keys.end_user_id(ids[ALICE]), "app_id": ""}
        run_row = m.db.sessions.get_session(sid)["run"]
        assert run_row["credential_source"] == "member_api_key" and run_row["billing_mode"] == "api_key"


def test_a_partial_master_key_file_is_replaced_not_trusted(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        path = m.cfg.data_dir / member_keys.KEY_FILE
        path.write_bytes(b"")                       # a crash between create and write
        fresh = MemberKeys(m.cfg, m.db)
        fresh.set(ids[ALICE], "claude", CANARY)
        assert fresh.get(ids[ALICE], "claude") == CANARY
        assert len(base64.b64decode(path.read_bytes())) == 32
        assert not list(path.parent.glob(f"{member_keys.KEY_FILE}.*.tmp"))
        assert MemberKeys(m.cfg, m.db).get(ids[ALICE], "claude") == CANARY
