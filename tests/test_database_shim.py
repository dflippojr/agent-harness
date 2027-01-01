"""The core's domain stores, and `Database` without the forwarding shim (#992).

`Database` is infrastructure (the writer thread, pooled readers, transactions, migrations and `meta`) and exposes each
core store as an attribute (`db.credentials`, `db.sessions`, `db.accounts`, `db.apps`, `db.usage`). Stage 5 added a
forwarding shim so old `db.<method>` calls kept working while their call sites moved; stage 6 moved the last of them
and deleted it. This file checks that `Database` forwards nothing, that every production call of a store method is
made on its store (or, for sessions, a routing proxy), and that each route hands out the right Database's store.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import inspect
import os
import sqlite3
import time
from pathlib import Path

import pytest

import harness.app_stores as app_stores
import harness.db as core_db
from harness.account_store import AccountStore
from harness.app_store import AppStore
from harness.app_stores import WEB_APP_ID, SessionStores
from harness.credential_store import CredentialStore
from harness.db import CoreStore, Database
from harness.manager import Manager
from harness.session_store import SessionStore
from harness.usage_store import UsageStore

STORES: dict[str, type[CoreStore]] = {"credentials": CredentialStore, "sessions": SessionStore,
                                      "accounts": AccountStore, "apps": AppStore, "usage": UsageStore}

# Everything public on the `Database` class: the infrastructure, and `meta`, which stays here (#992 decision 3). A
# query belongs on a store; a name added here needs a reason it is infrastructure.
INFRASTRUCTURE = frozenset({
    "conn", "lock", "reading", "read", "aread", "write", "awrite", "in_transaction", "after_commit", "after_rollback",
    "close", "for_session", "for_app", "get_meta", "set_meta",
    "check_place", "copy_to",   # the file itself: whether it is in its place, and a copy of it for a backup
})
# The six names the shim forwarded last (credentials, #992 stage 6 part 4).
LAST_FORWARDED = ("create_api_key", "api_key_by_secret", "get_api_key", "list_api_keys", "get_api_key_listing",
                  "restore_api_key")
# A store class stays below this many lines (#992's "no store class exceeds about 800 lines").
STORE_CLASS_LINES = 800


def _store_methods(cls: type) -> set[str]:
    return {n for n, v in vars(cls).items() if callable(v) and not n.startswith("_")}


def test_database_is_infrastructure_plus_store_attributes(tmp_path):
    """`Database` forwards nothing (#992 stage 6): the shim class is gone, its class has only the infrastructure, no
    store method is reachable on it, and an instance's public attributes are the core stores, `aio` and `path`."""
    assert not hasattr(core_db, "_Forwarded") and not hasattr(core_db, "_store_class")
    assert {n for n in vars(Database) if not n.startswith("_")} == INFRASTRUCTURE
    assert set(core_db.CORE_STORES) == set(STORES)
    db = Database(tmp_path / "state.sqlite")
    try:
        assert {k for k in vars(db) if not k.startswith("_")} == set(STORES) | {"aio", "path"}
        for name, cls in STORES.items():
            store = getattr(db, name)
            assert type(store) is cls and store.core is db, name
            for method in _store_methods(cls):
                assert not hasattr(Database, method) and not hasattr(db, method), f"Database.{method}"
                with pytest.raises(AttributeError):
                    getattr(db.aio, method)
    finally:
        db.close()


def test_no_core_store_class_exceeds_about_800_lines():
    sizes = {cls.__name__: len(inspect.getsourcelines(cls)[0]) for cls in STORES.values()}
    assert all(lines <= STORE_CLASS_LINES for lines in sizes.values()), sizes


def test_credential_queries_left_the_database_class():
    source = inspect.getsource(Database)
    for table in ("api_keys", "pairing_codes", "pairing_requests", "hub_claim", "stream_tickets",
                  "app_provider_credentials"):
        assert f"INTO {table} " not in source, table
    assert not hasattr(core_db, "_API_KEY_LISTING")
    assert "_insert_api_key" not in vars(Database)


# The rows each App keeps in its own store beside its sessions, and their `SessionStore` methods (#992 stage 6,
# decisions 1 and 3). They were never forwarded: every caller reaches them through a `sessions` routing proxy.
APP_STORE_TABLES = ("app_tool_calls", "end_users", "idempotency_keys", "namespace_audit")
APP_STORE_NAMES = frozenset({"insert_app_tool_call", "get_app_tool_call", "app_tool_calls", "finish_app_tool_call",
                             "register_end_user", "end_users", "forget_end_user", "insert_idempotency_key",
                             "drop_expired_idempotency_keys", "find_idempotency_key", "insert_namespace_audit",
                             "prune_namespace_audit", "namespace_audit_page"})


def test_session_queries_left_the_database_class():
    source = inspect.getsource(Database)
    for table in ("sessions", "events", "artifacts", "approvals", "checkpoints", "review_comments",
                  "secret_dismissals", "smart_reviews"):
        assert f"INTO {table} " not in source and f"UPDATE {table} " not in source, table
    for table in APP_STORE_TABLES:
        for verb in ("INTO", "UPDATE", "FROM"):
            assert f"{verb} {table} " not in source, (verb, table)
    assert APP_STORE_NAMES <= _store_methods(SessionStore)
    for name in APP_STORE_NAMES:
        assert not hasattr(Database, name), f"Database.{name}: call db.sessions.{name} (or for_app(app_id).sessions)"
    for private in ("_index_event", "_session_user_id", "_count_sessions", "_active_sessions", "_build_search_index"):
        assert private not in vars(Database), private
    assert not hasattr(core_db, "_session_filter") and not hasattr(core_db, "_SESSION_LIST_COLUMNS")


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "state.sqlite")
    try:
        yield database
    finally:
        database.close()


def test_a_credential_call_runs_on_the_databases_credential_store(db):
    """The six names the shim forwarded last are the store's only (#992 stage 6, part 4): on `db.credentials`, sync
    and `aio`, and not on the Database or its `aio`."""
    assert isinstance(db.credentials, CredentialStore) and db.credentials.core is db
    row, secret = db.credentials.create_api_key("Device", "inference")
    assert db.credentials.api_key_by_secret(secret)["id"] == row["id"]
    assert db.credentials.get_api_key(row["id"])["id"] == row["id"]
    assert [k["id"] for k in db.credentials.list_api_keys()] == [row["id"]]
    assert db.credentials.get_api_key_listing(row["id"])["id"] == row["id"]
    for name in LAST_FORWARDED:
        assert not hasattr(db, name) and not hasattr(Database, name), name
        with pytest.raises(AttributeError):
            getattr(db.aio, name)


def test_the_credential_stores_aio_runs_a_write_on_the_writer(db, monkeypatch):
    """`await db.credentials.aio.<write>(...)` runs the store's method with the store as `self`, on the writer
    queue."""
    seen: list[tuple] = []
    inner = vars(CredentialStore)["create_api_key"].__wrapped__

    def create_api_key(self, *args, **kwargs):
        seen.append((self, *args))
        return inner(self, *args, **kwargs)

    # The store's aio looks a write up on its class and sends the unwrapped function to the writer: patch the class.
    monkeypatch.setattr(CredentialStore, "create_api_key", core_db._writes(create_api_key))
    row, secret = asyncio.run(db.credentials.aio.create_api_key("App", "sessions", kind="app"))
    assert len(seen) == 1 and seen[0][0] is db.credentials and seen[0][1:] == ("App", "sessions")
    assert row["kind"] == "app" and db.credentials.api_key_by_secret(secret)["id"] == row["id"]


def test_the_credential_stores_aio_reads_and_writes(db):
    async def run():
        row, secret = await db.credentials.aio.create_api_key("Owner", "admin", kind="owner")
        assert await db.credentials.aio.api_key_by_secret(secret) == db.credentials.api_key_by_secret(secret)
        assert (await db.credentials.aio.get_api_key(row["id"]))["id"] == row["id"]
        assert await db.credentials.aio.revoke_api_key(row["id"]) is True
        return row
    row = asyncio.run(run())
    assert db.credentials.get_api_key(row["id"])["revoked_at"] is not None


def test_a_store_write_joins_the_callers_transaction(db):
    """A store write inside `db.write` is part of that transaction: it rolls back with it."""
    def mint_then_fail():
        db.credentials.create_api_key("Rolled back", "inference")
        raise RuntimeError("abort")

    with pytest.raises(RuntimeError):
        db.write(mint_then_fail)
    assert [k["name"] for k in db.credentials.list_api_keys()] == []


def test_session_stores_hand_out_the_main_databases_credential_store(tmp_path):
    """Every SessionStores route hands out the main store's `credentials`. Its own key listings, which add each key's
    request count (and an App's store metadata), have names of their own (`listed_api_keys`, `listed_api_key`,
    `restore_listed_api_key`), so a credential name asked of a wrapper is never answered by them."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        assert stores.credentials is main.credentials
        row, _ = stores.credentials.create_api_key("App", "sessions", kind="app")
        listed = {k["id"]: k for k in stores.listed_api_keys()}
        assert listed[row["id"]]["requests"] == 0  # SessionStores' own listing adds the count
        assert stores.listed_api_key(row["id"])["requests"] == 0
        assert "requests" not in {k["id"]: k for k in main.credentials.list_api_keys()}[row["id"]]
        for wrapper in (stores, stores.scope(""), stores.scope("k-aaaa"), stores.for_app("k-aaaa")):
            assert wrapper.credentials is main.credentials
            for name in LAST_FORWARDED:
                assert not hasattr(wrapper, name), name
    finally:
        stores.close()


def _session(sid: str, app_id: str = "") -> dict:
    now = time.time()
    return {"id": sid, "project": "scratch", "target": "tower", "model": "fake", "title": sid, "status": "done",
            "workspace": "", "created_at": now, "updated_at": now, "context": [], "app_id": app_id,
            "owner_id": "owner"}


def test_a_session_call_runs_on_the_databases_session_store(db):
    assert isinstance(db.sessions, SessionStore) and db.sessions.core is db
    db.sessions.insert_session(_session("s1"))
    event = db.sessions.insert_event("s1", "user_message", {"content": "find the walrus"})
    assert db.sessions.events("s1")[0]["seq"] == event["seq"]
    assert db.sessions.get_session.__self__ is db.sessions
    # The search index is the store's: an event is indexed in the same write.
    assert [r["session_id"] for r in db.sessions.search_events('"walrus"')] == ["s1"]
    assert asyncio.run(db.sessions.aio.get_session("s1"))["id"] == "s1"
    assert asyncio.run(db.sessions.aio.update_session("s1", status="failed")) is None
    assert db.sessions.get_session("s1")["status"] == "failed"


def test_each_store_keeps_its_own_sessions_behind_session_stores(tmp_path):
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_session("own"))
        stores.sessions.insert_session(_session("a1", "k-aaaa"))
        stores.sessions.insert_event("a1", "user_message", {"content": "hello"})
        app_db = stores._open["k-aaaa"].db
        assert app_db.sessions is not main.sessions and app_db.sessions.core is app_db
        assert app_db.sessions.get_session("a1")["app_id"] == "k-aaaa"
        assert [e["type"] for e in app_db.sessions.events("a1")] == ["user_message"]
        assert main.sessions.get_session("a1") is None and main.sessions.events("a1") == []
        assert stores.sessions.get_session("a1")["id"] == "a1" and stores.sessions.get_session("own")["id"] == "own"
    finally:
        stores.close()


def test_every_core_store_is_declared_and_says_where_its_rows_live():
    assert set(core_db.CORE_STORES) == set(STORES) == set(app_stores._STORE_HOME)
    assert all(issubclass(cls, CoreStore) for cls in STORES.values())


def test_no_route_hands_out_the_wrong_databases_store(tmp_path):
    """Driven by `app_stores._STORE_HOME`, so each new store is covered: a store whose rows live in the main store
    (credentials, accounts, apps, usage) is the main store's on every route, an App's raw Database included. A store whose rows
    are routed per session (sessions) is never one Database's on a routing wrapper (it would miss the sessions routed
    to another, and an App's would outlive the wrapper's hold on it): each wrapper hands out its own routing proxy,
    and `core_store` refuses it, so a wrapper without one fails instead of misrouting. A Web route is Web's Database,
    whose `sessions` holds the owner's and members' sessions."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        key, _ = stores.credentials.create_api_key("Owner", "admin", kind="owner")
        now = time.time()
        main.accounts.insert_account({"user_id": "u-1", "login": "alice@example.com", "role": "member",
                                      "display_name": "Alice", "enabled": 1, "disk_quota_bytes": 1,
                                      "max_running": 1, "max_queued": 2, "created_at": now, "updated_at": now})
        app, _ = stores.credentials.create_api_key("An App", kind="app")
        assert main.apps.set_app_limits(app["id"], {"max_running": 2})
        main.apps.set_app_settings(app["id"], 3, {"app.notify.completion": "never"})
        main.usage.record_usage("fake", "a1", app["id"], 10, 5, 0.0, "subscription")
        stores.sessions.insert_session(_session("a1", "k-aaaa"))
        stores.sessions.insert_session(_session("own"))
        assert stores.web is not main  # the owner's sessions are in Web's own store
        wrappers = {"stores": stores, "scope(app)": stores.scope("k-aaaa"), "scope(owner)": stores.scope(""),
                    "for_app(app)": stores.for_app("k-aaaa"), "for_session(app sid)": stores.for_session("a1")}
        web_routes = {"for_app('')": stores.for_app(""), "for_app(WEB_APP_ID)": stores.for_app(WEB_APP_ID),
                      "for_session(owner sid)": stores.for_session("own")}
        databases = {"App Database": stores._open["k-aaaa"].db, "Web Database": stores.web}
        main_homed = [name for name, home in app_stores._STORE_HOME.items() if home == "main"]
        routed = [name for name, home in app_stores._STORE_HOME.items() if home is None]
        assert set(main_homed) == {"credentials", "accounts", "apps", "usage"} and routed == ["sessions"]
        for label, route in {**wrappers, **web_routes, **databases}.items():
            for name in main_homed:
                assert getattr(route, name) is getattr(main, name), (label, name)
            assert key["id"] in {k["id"] for k in route.credentials.list_api_keys()}, label
            assert route.credentials.get_api_key(key["id"])["id"] == key["id"], label
            assert route.accounts.account_by_login("alice@example.com")["user_id"] == "u-1", label
            assert route.apps.app_limits(app["id"])["max_running"] == 2, label
            assert route.apps.get_app_settings(app["id"])["revision"] == 3, label
            assert route.usage.usage_tally("fake", 0, app["id"])["prompt_tokens"] == 10, label
        for label, wrapper in wrappers.items():
            for name in routed:
                assert isinstance(getattr(wrapper, name), app_stores._RoutedSessions), (label, name)
                with pytest.raises(AttributeError, match="routes each session"):
                    stores.core_store(name)
        # A Web route is Web's Database itself: its `sessions` is the store that holds the owner's sessions.
        for label, wrapper in web_routes.items():
            assert wrapper.sessions is stores.web.sessions, label
            assert wrapper.sessions.get_session("own")["id"] == "own", label
        # The wrappers' own session calls still route: the App's session is read from its store.
        assert stores.for_app("k-aaaa").sessions.get_session("a1")["id"] == "a1"
        assert stores.scope("k-aaaa").sessions.get_session("a1")["id"] == "a1"
    finally:
        stores.close()


def _count(db: Database, table: str) -> int:
    return db.read(lambda: db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _agent_session(sid: str, app_id: str = "") -> dict:
    return {**_session(sid, app_id), "kind": "agent"}


def test_the_routing_proxy_keeps_each_apps_rows_in_its_own_store(tmp_path):
    """#992 stage 6, decision 1: the rows an App keeps in its own store (tool calls, end users, idempotency keys and
    the namespace audit) are `SessionStore`'s, reached through each wrapper's `sessions` proxy. They land in the App's
    store, never the main store's or Web's, and the proxies read them back (sync and `aio`)."""
    from harness import audit_context, idempotency
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_agent_session("a1", "k-aaaa"))
        stores.sessions.insert_session(_agent_session("own"))
        app = stores.for_app("k-aaaa").sessions
        stores.for_session("a1").sessions.register_end_user("dana")
        app.register_end_user("dana")  # the same App's store on both routes: registering twice is harmless
        app.insert_namespace_audit("k-aaaa", "a1", audit_context.SYSTEM, "a1", "session", "session.create", "ok", {})
        app.insert_idempotency_key({"key_hash": "h1", "request_digest": "d1", "session_id": "a1"})
        stores.sessions.insert_app_tool_call("a1", "c1", "lookup", {"x": 1})  # by session id
        stores.sessions.insert_app_tool_call("own", "c1", "lookup", {"x": 2})
        assert stores.sessions.finish_app_tool_call("a1", "c1", "done", "42", True)

        app_db = stores._open["k-aaaa"].db
        for table in APP_STORE_TABLES:
            assert _count(app_db, table) == 1, table
            assert _count(main, table) == 0, table
            assert _count(stores.web, table) == (table == "app_tool_calls"), table  # only the owner's tool call
        assert app.end_users() == ["dana"]
        assert app.find_idempotency_key("h1", idempotency.clock())["session_id"] == "a1"
        assert asyncio.run(app.aio.namespace_audit_page("k-aaaa"))["items"][0]["action"] == "session.create"
        assert stores.sessions.get_app_tool_call("a1", "c1")["output"] == "42"
        assert asyncio.run(stores.sessions.aio.app_tool_calls("own"))[0]["args"] == {"x": 2}
        assert stores.for_app("").sessions is stores.web.sessions  # a Web route is Web's own store
        # A scope's proxy narrows lists and searches as the scope does.
        assert {s["id"] for s in stores.scope("k-aaaa").sessions.list_sessions()} == {"a1", "own"}
        assert {s["id"] for s in stores.scope("").sessions.list_sessions()} == {"own"}
        assert {s["id"] for s in stores.sessions.list_sessions()} == {"own"}
        assert stores.scope("").sessions.find_session_ids("a") == []
        assert stores.sessions.find_session_ids("a") == ["a1"]  # the daemon's own lookup reaches every App
    finally:
        stores.close()


def test_the_routing_proxy_refuses_what_it_cannot_route(tmp_path):
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_agent_session("a1", "k-aaaa"))
        with pytest.raises(AttributeError, match="SessionStore has no method 'create_api_key'"):
            stores.sessions.create_api_key  # noqa: B018 - the attribute access is what is refused
        # An App's own rows take no session id: the unscoped proxy (and a scope's) cannot tell whose they are.
        for proxy in (stores.sessions, stores.scope("k-aaaa").sessions):
            for name in ("end_users", "insert_namespace_audit", "find_idempotency_key"):
                with pytest.raises(AttributeError, match=r"for_app\(app_id\)\.sessions"):
                    getattr(proxy, name)
        # The stage 6 names were never forwarded: no wrapper hands them out, only its `sessions` proxy.
        for wrapper in (stores, stores.scope("k-aaaa"), stores.for_app("k-aaaa")):
            for name in ("get_app_tool_call", "end_users", "namespace_audit_page"):
                with pytest.raises(AttributeError):
                    getattr(wrapper, name)
        # A write about an erased App session is refused through the proxy too: its id now routes to Web's store.
        stores.sessions.delete_session("a1")
        with pytest.raises(sqlite3.ProgrammingError, match="was erased"):
            stores.sessions.insert_app_tool_call("a1", "c1", "lookup", {})
        assert _count(stores.web, "app_tool_calls") == 0
    finally:
        stores.close()


def test_the_proxys_routing_tables_cover_every_session_method():
    """Every `SessionStore` method that takes a session id first routes by it (or is one of SessionStores' own),
    since the main store holds no sessions once they are in Web's store; every such write is refused for an erased
    App session; and the App's own rows the proxy refuses unscoped are exactly the stage 6 names without a session id."""
    for name in sorted(app_stores._SESSION_METHODS - app_stores._OWN_SESSION_METHODS):
        method = getattr(SessionStore, name)
        params = list(inspect.signature(method).parameters)
        if params[1:2] == ["sid"]:
            assert name in app_stores._BY_SESSION, f"{name} takes a session id: add it to _BY_SESSION"
        if name in app_stores._BY_SESSION and getattr(method, "db_kind", None) == "write":
            assert name in app_stores._SESSION_WRITES, f"{name} writes: add it to _SESSION_WRITES"
    assert app_stores._BY_SESSION <= app_stores._SESSION_METHODS
    assert app_stores._SESSION_WRITES <= app_stores._BY_SESSION
    assert app_stores._APP_ROWS | {"insert_app_tool_call", "get_app_tool_call", "app_tool_calls",
                                   "finish_app_tool_call"} == APP_STORE_NAMES


def test_the_unscoped_proxy_runs_every_other_session_method_on_webs_store(tmp_path):
    """Once the sessions are in Web's store, the main store holds none: a session method that is neither
    SessionStores' own, by session id nor an App's row runs on Web's store (review r1: `active_sessions`)."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        assert stores.web is not main
        rest = app_stores._SESSION_METHODS - app_stores._OWN_SESSION_METHODS - app_stores._BY_SESSION \
            - app_stores._APP_ROWS
        assert {"active_sessions", "build_search_index", "group_sessions"} <= rest
        for name in sorted(rest):
            assert getattr(stores.sessions, name).__self__ is stores.web.sessions, name
        stores.sessions.insert_session({**_agent_session("own"), "status": "running"})
        assert [s["id"] for s in stores.sessions.active_sessions("owner")] == ["own"]
    finally:
        stores.close()


def test_the_proxy_counts_keep_the_stores_holding_filter(tmp_path):
    """SessionStores' index counts take SessionStore's `holding` too (review r1): it needs the rows, so it counts
    them as `count_stored_*` does."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session({**_agent_session("own"), "status": "running"})
        stores.sessions.insert_session({**_agent_session("a1", "k-aaaa"), "status": "running"})
        stores.sessions.insert_session({**_agent_session("a2", "k-aaaa"), "status": "queued"})
        assert stores.sessions.count_sessions("owner", "running", "queued") == 3
        assert stores.sessions.count_sessions("owner", "running", "queued", holding=True) == 2
        assert stores.sessions.count_sessions("owner", "running", "queued", holding=True) == \
            stores.sessions.count_stored_sessions("owner", "running", "queued", holding=True)
        assert stores.sessions.count_app_sessions("k-aaaa", "running", "queued") == 2
        assert stores.sessions.count_app_sessions("k-aaaa", "running", "queued", holding=True) == 1
        assert stores.for_app("k-aaaa").sessions.count_app_sessions("k-aaaa", "running", "queued", holding=True) == 1
    finally:
        stores.close()


def test_an_approval_inserted_on_an_apps_route_is_indexed(tmp_path):
    """`for_app(app_id).sessions.insert_approval` runs SessionStores' own insert, which indexes the approval, so the
    unscoped proxy finds and decides it (review r1). An App's approval gets no one-tap link."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_agent_session("a1", "k-aaaa"))
        stores.for_app("k-aaaa").sessions.insert_approval(
            {"id": "ap-1", "session_id": "a1", "tool_call_id": "c1", "tool": "write_file", "args": {"path": "x"},
             "reason": "ask"})
        approval = stores.sessions.get_approval("ap-1")
        assert approval is not None and approval["session_id"] == "a1"
        assert approval["token"] == "" and stores.sessions.issue_approval_link("ap-1") is None
        assert stores.sessions.decide_approval("ap-1", "approved")
        assert stores.for_app("k-aaaa").sessions.get_approval("ap-1")["status"] == "approved"
        assert stores.web.sessions.get_approval("ap-1") is None
    finally:
        stores.close()


def test_an_app_approvals_decision_holds_its_store_as_a_write(tmp_path):
    """SessionStores decides an App approval on that App's store as a write, its kind read from `SessionStore` (the
    forwarders on `Database` go, #992 stage 6): from the main store's transaction it raises instead of writing past
    the hold, and the approval stays pending."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_agent_session("a1", "k-aaaa"))
        stores.sessions.insert_approval({"id": "ap-1", "session_id": "a1", "tool_call_id": "c1", "tool": "write_file",
                                         "args": {"path": "x"}, "reason": "ask"})
        with pytest.raises(RuntimeError, match="another store's transaction"):
            main.write(lambda: stores.sessions.decide_approval("ap-1", "approved"))
        assert stores.sessions.get_approval("ap-1")["status"] == "pending"
        assert stores.sessions.decide_approval("ap-1", "approved")
        assert stores.sessions.get_approval("ap-1")["status"] == "approved"
    finally:
        stores.close()


def test_a_session_method_asked_of_a_wrapper_itself_is_refused(tmp_path):
    """With the session forwarders gone (#992 stage 6, batch 3), a `SessionStore` method asked of a Database (the main
    store, or Web's from a Web route) has no attribute, and one asked of a wrapper itself rather than its `sessions`
    proxy raises, pointing at the proxy: `SessionStores` (`m.db`) for the methods it doesn't define, `for_app` and
    `for_session` for an App, `scope`, and the `aio` of each of those, for every name, so `scope(app).aio` never
    reads unnarrowed through SessionStores. SessionStores' own overrides, which its proxy runs, still answer on it
    directly (`stores.list_sessions`); `test_every_call_of_a_moved_session_method_goes_through_a_sessions_proxy`
    refuses those in production code. Through each proxy, the same names answer, narrowed as before."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_agent_session("own", ""))
        stores.sessions.insert_session(_agent_session("a1", "k-aaaa"))
        for db in (main, stores.for_session("own")):
            for name in ("get_session", "list_sessions", "patch_run"):
                assert not hasattr(db, name), name
        routes = {
            "SessionStores": (stores, ("get_session", "get_session_for_user", "patch_run", "unset_run", "bump_run",
                                       "active_sessions", "group_sessions", "job_sessions", "session_activity")),
            "SessionStores.aio": (stores.aio, ("get_session", "list_sessions", "count_sessions", "insert_session")),
            "for_app": (stores.for_app("k-aaaa"), ("insert_session", "update_session", "delete_session", "get_session",
                                                   "list_sessions", "count_sessions")),
            "for_app.aio": (stores.for_app("k-aaaa").aio, ("get_session", "insert_session", "list_sessions")),
            "for_session": (stores.for_session("a1"), ("get_session", "patch_run")),
            "scope": (stores.scope("k-aaaa"), ("list_sessions", "session_page", "find_session_ids", "get_session",
                                               "insert_session")),
            "scope.aio": (stores.scope("k-aaaa").aio, ("list_sessions", "session_page", "find_session_ids",
                                                       "get_session")),
        }
        for route, (wrapper, names) in routes.items():
            for name in names:
                try:
                    getattr(wrapper, name)
                except AttributeError as e:
                    assert "sessions` routing proxy" in str(e), (route, name, str(e))
                else:
                    pytest.fail(f"{route}.{name} answered")
        assert callable(stores.list_sessions)  # an override: the scan, not this route, refuses it
        assert stores.sessions.get_session("a1")["app_id"] == "k-aaaa"
        assert stores.for_app("k-aaaa").sessions.get_session("a1")["id"] == "a1"
        assert {s["id"] for s in stores.scope("k-aaaa").sessions.list_sessions()} == {"own", "a1"}
        assert {s["id"] for s in stores.scope("").sessions.list_sessions()} == {"own"}
        assert {s["id"] for s in asyncio.run(stores.scope("").sessions.aio.list_sessions())} == {"own"}
    finally:
        stores.close()


def test_has_tool_result_reads_the_sessions_own_store(tmp_path):
    """`has_tool_result` (whether a session's sandbox ran a tool before, for the "environment recreated" notice) once
    read the main store, which holds no sessions after the move into Web's store: it routes by session id now."""
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        assert stores.web is not main
        for sid, app_id in (("own", ""), ("a1", "k-aaaa")):
            stores.sessions.insert_session(_agent_session(sid, app_id))
            assert not stores.sessions.has_tool_result(sid) and not stores.for_session(sid).sessions.has_tool_result(sid)
            stores.sessions.insert_event(sid, "tool_result", {"id": "t1", "output": "ok"})
            assert stores.sessions.has_tool_result(sid) and stores.for_session(sid).sessions.has_tool_result(sid), sid
    finally:
        stores.close()


def test_cloned_from_reads_the_sessions_own_store(tmp_path):
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        for sid, app_id in (("own", ""), ("a1", "k-aaaa")):
            stores.sessions.insert_session(_agent_session(sid, app_id))
            assert stores.sessions.cloned_from(sid) is None
            for repo in (f"/{sid}/first", f"/{sid}/second"):
                stores.sessions.insert_event(sid, "workspace_ready", {"repo": repo})
            assert stores.sessions.cloned_from(sid) == f"/{sid}/first"
    finally:
        stores.close()


def test_an_app_route_holds_its_store_per_call_and_writes_only_from_its_own_writer(tmp_path):
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_agent_session("a1", "k-aaaa"))
        register = stores.for_app("k-aaaa").sessions.register_end_user  # kept past any hold, as `to_thread` does
        assert stores.close_idle(time.monotonic() + 10_000) == ["k-aaaa"]
        register("dana")  # reopens the App's store for this call, then lets it go
        assert stores._open["k-aaaa"].users == 0
        assert stores.for_app("k-aaaa").sessions.end_users() == ["dana"]
        # A write to the App's store from the main store's transaction raises instead of waiting on its writer.
        with pytest.raises(RuntimeError, match="another store's transaction"):
            main.write(lambda: register("erin"))
        assert stores.for_app("k-aaaa").sessions.end_users() == ["dana"]
    finally:
        stores.close()


def _moved_session_names() -> frozenset[str]:
    """Every `SessionStore` method: `Database` forwards none (#992 stage 6). The scan grew as the `sessions` pin shrank
    from 51, and the pin and the shim are gone."""
    return frozenset(_store_methods(SessionStore))


def test_every_call_of_a_moved_session_method_goes_through_a_sessions_proxy():
    """No production code calls or passes a `SessionStore` name that `Database` no longer forwards on anything but a
    `sessions` store or proxy (`<x>.sessions.<name>` or `<x>.sessions.aio.<name>`). Six of them (the approval reads
    and decision, `insert_approval`, `insert_smart_review` and `pending_approvals`) are also SessionStores' own
    overrides, so a call left on `m.db` would still run: only this scan refuses it."""
    moved = _moved_session_names()
    assert APP_STORE_NAMES <= moved
    for package in _production_packages():
        assert _uses_off_the_store(package, "sessions", moved) == [], package.name


def test_the_session_scan_allows_the_store_and_its_aio_only(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "x.py").write_text(
        "from . import end_users\n"
        "async def f(db, store, sid):\n"
        "    db.sessions.app_tool_calls(sid)\n"                # on the proxy: fine
        "    await store.sessions.aio.namespace_audit_page('k')\n"  # its aio: fine
        "    end_users.LoginError\n"                          # the module of that name: fine
        "    db.app_tool_calls(sid)\n"                        # line 6: on the Database
        "    await store.aio.namespace_audit_page('k')\n"     # line 7: the wrapper's aio
        "    return db.for_app('k').end_users\n",             # line 8: a bound method of the wrapper
        encoding="utf-8")
    assert sorted(_uses_off_the_store(tmp_path / "pkg", "sessions", APP_STORE_NAMES)) == [
        "pkg/x.py:6 .app_tool_calls", "pkg/x.py:7 .namespace_audit_page", "pkg/x.py:8 .end_users"]


def test_the_session_scan_allows_a_managers_and_a_classs_own_methods(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "x.py").write_text(
        "class Stores:\n"
        "    def get_approval(self, aid):\n"
        "        return self.web.sessions.get_approval(aid)\n"
        "    def decide(self, aid):\n"
        "        return self.get_approval(aid)\n"          # the class's own override: fine
        "def f(m, sid):\n"
        "    m.checkpoints(sid)\n"                         # Manager.checkpoints, the listing: fine
        "    m.db.sessions.checkpoints(sid)\n"             # on the proxy: fine
        "    m.db.checkpoints(sid)\n"                      # line 9: on the wrapper
        "    m.get_approval('ap-1')\n"                     # line 10: Manager has no get_approval
        "    return m.db.get_approval('ap-1')\n"           # line 11: SessionStores' override, off the proxy
        "async def g(m, sid):\n"
        "    await m.aio.checkpoints(sid)\n"               # line 13: a Manager's name, through `.aio`
        "class Async:\n"
        "    def get_approval(self, aid):\n"
        "        return self.aio.get_approval(aid)\n",     # line 16: a class's own name, through `.aio`
        encoding="utf-8")
    assert sorted(_uses_off_the_store(tmp_path / "pkg", "sessions", frozenset({"checkpoints", "get_approval"}))) == [
        "pkg/x.py:10 .get_approval", "pkg/x.py:11 .get_approval", "pkg/x.py:13 .checkpoints",
        "pkg/x.py:16 .get_approval", "pkg/x.py:9 .checkpoints"]


def test_the_session_scan_allows_only_the_listed_data_reads(tmp_path):
    """Only the reads `DATA_READS` lists pass, by file, receiver and name: a Database or store of any name (`m.db`,
    `self._db`), another receiver in the same file, the same read in another file, and a listed receiver's name when
    it is called, handed to `to_thread` or `awrite`, or reached through `.aio` are reported."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "real_env_lane.py").write_text(
        "import asyncio\n"
        "class SessionRun:\n"
        "    events: list[dict]\n"
        "    pending_approvals: list[dict]\n"             # a field of that name gives no pass
        "    def text(self):\n"
        "        return [e for e in self.events]\n"       # listed: fine
        "def f(run, m, sid, result):\n"
        "    [e for e in run.events]\n"                   # listed: fine
        "    asyncio.to_thread(m.db.events, sid)\n"       # line 9: a Database's bound method
        "    asyncio.to_thread(m.db.pending_approvals, sid)\n"  # line 10
        "    result.events\n"                             # line 11: not listed for this file
        "class Lane:\n"
        "    def g(self, sid):\n"
        "        return asyncio.to_thread(self._db.pending_approvals, sid)\n"  # line 14: a Database of any name
        "async def k(run, sid, db):\n"
        "    run.events(sid)\n"                           # line 16: a listed receiver, called
        "    await run.aio.events(sid)\n"                 # line 17: a listed receiver, through .aio
        "    run.aio.events\n"                            # line 18: through .aio, uncalled
        "    await asyncio.to_thread(run.events, sid)\n"  # line 19: a listed receiver's bound method, handed off
        "    await db.awrite(run.events, sid)\n",         # line 20: the same, handed to awrite
        encoding="utf-8")
    (tmp_path / "scripts" / "other.py").write_text(
        "def h(run):\n"
        "    return run.events\n",                        # line 2: listed only for real_env_lane.py
        encoding="utf-8")
    allowed: set[tuple[str, str, str]] = set()
    found = _uses_off_the_store(tmp_path / "scripts", "sessions", frozenset({"events", "pending_approvals"}), allowed)
    assert sorted(found) == ["scripts/other.py:2 .events", "scripts/real_env_lane.py:10 .pending_approvals",
                             "scripts/real_env_lane.py:11 .events", "scripts/real_env_lane.py:14 .pending_approvals",
                             "scripts/real_env_lane.py:16 .events", "scripts/real_env_lane.py:17 .events",
                             "scripts/real_env_lane.py:18 .events", "scripts/real_env_lane.py:19 .events",
                             "scripts/real_env_lane.py:20 .events", "scripts/real_env_lane.py:9 .events"]
    assert allowed == {("scripts/real_env_lane.py", "run", "events"), ("scripts/real_env_lane.py", "self", "events")}


def test_every_allowed_data_read_is_still_there():
    """Each `DATA_READS` entry matches a read in the production code, so the list can only shrink to what is used."""
    allowed: set[tuple[str, str, str]] = set()
    for package in _production_packages():
        _uses_off_the_store(package, "sessions", _moved_session_names(), allowed)
    assert allowed == DATA_READS


ACCOUNT_TABLES = ("accounts", "account_audit", "member_projects", "github_connections", "member_api_keys",
                  "google_identities", "google_link_invitations", "web_sessions")


def test_account_queries_left_the_database_class():
    source = inspect.getsource(Database)
    for table in ACCOUNT_TABLES:
        assert f"INTO {table} " not in source and f"UPDATE {table} " not in source, table
        assert f"FROM {table} " not in source, table
    for name in _store_methods(AccountStore):
        assert not hasattr(Database, name), f"Database.{name}: call db.accounts.{name}"


_NOT_PRODUCTION = frozenset({"tests", "node_modules", "build", "dist", "__pycache__"})


def _py_files(root: Path):
    """The Python files under `root`, never walking into installed or generated trees (`node_modules`, a hidden
    `.venv`)."""
    for folder, subfolders, files in os.walk(root):
        subfolders[:] = sorted(d for d in subfolders if d not in _NOT_PRODUCTION and not d.startswith("."))
        yield from (Path(folder) / f for f in sorted(files) if f.endswith(".py"))


def _production_packages() -> list[Path]:
    """Every top-level folder of the checkout with Python in it, except the tests: `harness`, `harness_modules` and
    `scripts`, and also `bakeoff`, `ops`, `tools`, `sdk`, `.claude` and the rest. Stage 6 batch 2 (#992) found
    `bakeoff` calls that a scan of the first three missed."""
    repo = Path(core_db.__file__).resolve().parent.parent
    return [p for p in sorted(repo.iterdir()) if p.is_dir() and p.name not in _NOT_PRODUCTION
            and (p.name == ".claude" or not p.name.startswith(".")) and next(_py_files(p), None) is not None]


def test_the_scans_cover_every_package_with_python_in_it():
    names = {p.name for p in _production_packages()}
    assert {"harness", "harness_modules", "scripts", "bakeoff", "sdk", ".claude"} <= names
    assert not names & {"tests", ".venv", ".git"}


# Reads of a data attribute that shares a session method's name, each by file, receiver and name: the scan allows these
# and nothing else (#992 Decisions, PR #1039, option 1). Add one only after review, one line each; a stale one fails
# `test_every_allowed_data_read_is_still_there`.
DATA_READS = frozenset({
    ("scripts/real_env_lane.py", "run", "events"),     # SessionRun.events, a dataclass field: the streamed events
    ("scripts/real_env_lane.py", "self", "events"),    # the same field, inside SessionRun
    ("sdk/harness_client.py", "self", "events"),       # the SDK run result's events field, inside that class
    ("sdk/harness_client.py", "result", "events"),     # the same field, filled while the client follows a run
})


# Calls of a Manager method that shares a `CredentialStore` method's name, each by file, receiver and name: the
# Manager's method (it checks the App and the backend, then calls `db.credentials`) is the API there. The scan allows
# these calls and no other (#992 stage 6, part 4, as `DATA_READS`); add one only after review, one line each. A stale
# entry, or one that is not a Manager method, fails `test_every_allowed_manager_call_is_still_there`.
MANAGER_CALLS = frozenset({
    ("harness/admin.py", "manager", "set_app_provider_credential"),
    ("harness/admin.py", "manager", "revoke_app_provider_credential"),
})


@functools.cache
def _attributes(source: str) -> list[tuple[ast.Attribute, set[str], bool]]:
    """Each attribute access in `source`, in `ast.walk` order, with the methods its innermost enclosing class defines, and
    whether it is called, or handed as a bound method to `to_thread` or `awrite` (so never a data read). Every scan below
    reads the same files, so each is parsed and walked once (#1238); no scan changes what it gets."""
    tree = ast.parse(source)
    own_methods: dict[int, set[str]] = {}
    for cls_node in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):  # outer classes first
        methods = {n.name for n in cls_node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for inner in ast.walk(cls_node):
            own_methods[id(inner)] = methods
    used = set()
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        used.add(id(call.func))
        if getattr(call.func, "attr", getattr(call.func, "id", None)) in ("to_thread", "awrite"):
            used.update(id(a) for a in call.args)
    return [(n, own_methods.get(id(n), set()), id(n) in used) for n in ast.walk(tree) if isinstance(n, ast.Attribute)]


def _uses_off_the_store(root, store: str, names: frozenset[str] | None = None,
                        allowed: set[tuple[str, str, str]] | None = None) -> list[str]:
    """Each use of a method name of core store `store` (or of `names`, some of them: a call, or a bound method handed
    to `to_thread` or `awrite`) not made on that store: `<x>.<store>.<name>` or `<x>.<store>.aio.<name>`. Also
    allowed, each on the receiver itself, never through its `.aio`: for apps and sessions, `self.<name>` inside a
    class that defines `<name>` itself (`Manager.app_limits`,
    the effective caps; SessionStores' own overrides); for sessions, `m.<name>` for a method of the Manager (`m`) of
    that name (`checkpoints`, the listing, and `add_review_comment`), and the data reads `DATA_READS` names (file,
    receiver and name: `run.events` in `scripts/real_env_lane.py`), only as a plain read: not called, not handed to
    `to_thread` or `awrite`, and not through `.aio`; for credentials, the Manager calls `MANAGER_CALLS` names (file,
    receiver and name: `manager.set_app_provider_credential` in `harness/admin.py`), not through `.aio`; for accounts, an `accounts`
    stand-in (`principal.resolve_human`'s) or `operation_audit`'s `_audit_store(db)`. Each allowed data read or
    Manager call is added to `allowed`, when given."""
    cls = STORES[store]
    names = _store_methods(cls) if names is None else names
    own_file = Path(inspect.getsourcefile(cls)).name
    found = []
    for path in _py_files(root):
        if path.name == own_file:
            continue
        rel = path.relative_to(root.parent).as_posix()
        for node, own_methods, used in _attributes(path.read_text(encoding="utf-8")):
            if node.attr not in names:
                continue
            on = node.value
            if isinstance(on, ast.Attribute) and on.attr == "aio":
                on = on.value
            if isinstance(on, ast.Attribute) and on.attr == store:
                continue
            # Each allowance below names the receiver itself, never one reached through `.aio` (only the store's own
            # `aio` passes, above).
            direct = on is node.value
            if store in ("apps", "sessions") and direct and isinstance(on, ast.Name) and on.id == "self" and \
                    node.attr in own_methods:
                continue
            if store == "sessions" and direct and isinstance(on, ast.Name) and on.id == "m" and \
                    node.attr in vars(Manager):
                continue
            if store == "sessions" and direct and not used and \
                    (read := (rel, ast.unparse(on), node.attr)) in DATA_READS:
                if allowed is not None:
                    allowed.add(read)
                continue
            if store == "credentials" and direct and isinstance(on, ast.Name) and \
                    node.attr in vars(Manager) and (call := (rel, on.id, node.attr)) in MANAGER_CALLS:
                if allowed is not None:
                    allowed.add(call)
                continue
            if store == "accounts" and direct and ((isinstance(on, ast.Name) and on.id == "accounts") or (
                    isinstance(on, ast.Call) and isinstance(on.func, ast.Name) and on.func.id == "_audit_store")):
                continue
            found.append(f"{rel}:{node.lineno} .{node.attr}")
    return found


def _account_uses_off_the_store(root) -> list[str]:
    return _uses_off_the_store(root, "accounts")


def test_every_account_call_goes_through_the_account_store():
    """No production code calls or passes an account method of a Database (it has none): only of `db.accounts`."""
    for package in _production_packages():
        assert _account_uses_off_the_store(package) == [], package.name


def test_the_scan_finds_calls_and_bound_methods(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "x.py").write_text(
        "import asyncio\n"
        "def f(db, m, accounts):\n"
        "    db.accounts.list_audit(5)\n"          # on the store: fine
        "    accounts.member_count()\n"            # a stand-in named accounts: fine
        "    db.list_audit(5)\n"                   # line 5: a call on the Database
        "    asyncio.to_thread(m.db.audit_page, 5)\n"  # line 6: a bound method
        "    return accounts.aio.member_count()\n",  # line 7: the stand-in's name, through `.aio`
        encoding="utf-8")
    assert _account_uses_off_the_store(tmp_path / "pkg") == ["pkg/x.py:5 .list_audit", "pkg/x.py:6 .audit_page",
                                                             "pkg/x.py:7 .member_count"]


def test_every_app_call_goes_through_the_app_store():
    """No production code calls or passes an App-store method of a Database (it has none): only of `db.apps`."""
    for package in _production_packages():
        assert _uses_off_the_store(package, "apps") == [], package.name


def test_the_app_scan_allows_a_method_of_the_same_name_only_where_it_is_defined(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "manager.py").write_text(
        "class Manager:\n"
        "    def app_limits(self, app_id):\n"
        "        return self.db.apps.app_limits(app_id)\n"   # on the store: fine
        "    def cap(self, app_id):\n"
        "        return self.app_limits(app_id)\n"           # the Manager's own method: fine
        "    def stored(self, app_id):\n"
        "        return self.db.app_limits(app_id)\n"        # line 7: on the Database
        "    async def later(self, app_id):\n"
        "        return await self.aio.app_limits(app_id)\n",  # line 9: its own name, through `.aio`
        encoding="utf-8")
    (tmp_path / "pkg" / "other.py").write_text(
        "class Other:\n"
        "    def go(self, kid):\n"
        "        return self.mark_app_erased(kid)\n"         # line 3: no such method in this class
        "class Erasing:\n"
        "    def mark_app_erased(self, kid):\n"              # another class's method of that name
        "        return kid\n",
        encoding="utf-8")
    assert _uses_off_the_store(tmp_path / "pkg", "apps") == ["pkg/manager.py:7 .app_limits",
                                                             "pkg/manager.py:9 .app_limits",
                                                             "pkg/other.py:3 .mark_app_erased"]


def test_the_account_scan_has_no_own_method_allowance(tmp_path):
    """Only the App scan allows `self.<name>`: a class defining `member_count` hides nothing from the account scan."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "x.py").write_text(
        "class Counter:\n"
        "    def member_count(self):\n"
        "        return 0\n"
        "class Other:\n"
        "    def go(self):\n"
        "        return self.member_count()\n",              # line 6
        encoding="utf-8")
    assert _account_uses_off_the_store(tmp_path / "pkg") == ["pkg/x.py:6 .member_count"]


def test_every_credential_call_goes_through_the_credential_store():
    """No production code calls or passes a `CredentialStore` method on anything but `db.credentials` (or its `aio`):
    `Database` forwards none (#992 stage 6, part 4), and SessionStores' key listings have names of their own."""
    for package in _production_packages():
        assert _uses_off_the_store(package, "credentials") == [], package.name


def test_the_credential_scan_allows_the_store_and_only_the_listed_manager_calls(tmp_path):
    """The store and its `aio` pass, and a SessionStores listing (not a store method) is not looked at. Everything
    else is reported: a Database or wrapper of any name (`m.db`, `self.db.main`, `stores`), its `aio`, a bound
    method handed to `to_thread`, a credential name on the listed receiver that the list does not name, a listed name
    on another receiver or reached through the listed receiver's `.aio`, and a listed call in another file."""
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "admin.py").write_text(
        "import asyncio\n"
        "async def f(m, manager, stores, sid, t):\n"
        "    m.db.credentials.get_api_key(sid)\n"                    # on the store: fine
        "    await m.db.credentials.aio.create_api_key('a')\n"       # its aio: fine
        "    stores.listed_api_keys()\n"                             # SessionStores' own listing: not a store name
        "    manager.set_app_provider_credential(sid, 'b', 'r', 'p', [])\n"  # listed: fine
        "    m.db.get_api_key(sid)\n"                                # line 7
        "    m.db.main.create_api_key('a')\n"                        # line 8
        "    await m.db.aio.api_key_by_secret(t)\n"                  # line 9
        "    await asyncio.to_thread(m.db.api_key_by_secret, t)\n"   # line 10
        "    stores.list_api_keys()\n"                               # line 11
        "    manager.get_api_key(sid)\n"                             # line 12: not listed for this receiver
        "    m.set_app_provider_credential(sid, 'b', 'r', 'p', [])\n"  # line 13: listed only for `manager`
        "    manager.db.revoke_app_provider_credential(sid)\n"       # line 14: a Database's, not the Manager's
        "    manager.aio.set_app_provider_credential(sid, 'b', 'r', 'p', [])\n"  # line 15: through `.aio`
        "    await manager.aio.revoke_app_provider_credential(sid)\n",  # line 16: the same
        encoding="utf-8")
    (tmp_path / "harness" / "other.py").write_text(
        "def g(manager, cid):\n"
        "    return manager.revoke_app_provider_credential(cid)\n",  # line 2: listed only for admin.py
        encoding="utf-8")
    allowed: set[tuple[str, str, str]] = set()
    found = _uses_off_the_store(tmp_path / "harness", "credentials", None, allowed)
    assert sorted(found) == sorted([
        "harness/admin.py:7 .get_api_key", "harness/admin.py:8 .create_api_key", "harness/admin.py:9 .api_key_by_secret",
        "harness/admin.py:10 .api_key_by_secret", "harness/admin.py:11 .list_api_keys",
        "harness/admin.py:12 .get_api_key", "harness/admin.py:13 .set_app_provider_credential",
        "harness/admin.py:14 .revoke_app_provider_credential", "harness/admin.py:15 .set_app_provider_credential",
        "harness/admin.py:16 .revoke_app_provider_credential", "harness/other.py:2 .revoke_app_provider_credential"])
    assert allowed == {("harness/admin.py", "manager", "set_app_provider_credential")}


def test_every_allowed_manager_call_is_still_there():
    """Each `MANAGER_CALLS` entry is a Manager method and matches a call in the production code, so the list can only
    shrink to what is used."""
    assert all(callable(vars(Manager).get(name)) for _, _, name in MANAGER_CALLS)
    allowed: set[tuple[str, str, str]] = set()
    for package in _production_packages():
        _uses_off_the_store(package, "credentials", None, allowed)
    assert allowed == MANAGER_CALLS


def test_every_usage_call_goes_through_the_usage_store():
    """No production code calls or passes a usage method of a Database (it has none): only of `db.usage`."""
    for package in _production_packages():
        assert _uses_off_the_store(package, "usage") == [], package.name


def test_usage_queries_left_the_database_class():
    source = inspect.getsource(Database)
    for table in ("usage", "backend_usage"):
        for verb in ("INTO", "UPDATE", "FROM"):
            assert f"{verb} {table} " not in source, (verb, table)
    for name in _store_methods(UsageStore):
        assert not hasattr(Database, name), f"Database.{name}: call db.usage.{name}"


# The main store's per-App records `AppStore` owns: no `Database` query names them.
APP_RECORDS = ("app_settings", "app_limits:", "retention_days =", "erased_at =", "erase_after =")


def test_app_queries_left_the_database_class():
    source = inspect.getsource(Database)
    for record in APP_RECORDS:
        assert record not in source, record
    assert not hasattr(core_db, "APP_LIMITS_META") and not hasattr(core_db, "APP_LIMIT_KEYS")
    for name in _store_methods(AppStore):
        assert not hasattr(Database, name), f"Database.{name}: call db.apps.{name}"


def test_operation_audit_writes_through_the_account_store_or_a_stand_in(tmp_path):
    from harness import namespace_audit
    from harness.operation_audit import _audit_store
    main = Database(tmp_path / "state.sqlite")
    stores = SessionStores(main, tmp_path / "apps")
    try:
        stores.sessions.insert_session(_session("a1", "k-aaaa"))
        for label, db in {"Database": main, "SessionStores": stores, "scope(app)": stores.scope("k-aaaa"),
                          "for_app(app)": stores.for_app("k-aaaa"), "Web Database": stores.web}.items():
            assert _audit_store(db) is main.accounts, label
        login = namespace_audit.LoginStore(stores, "k-aaaa", "end-user")
        receipt = namespace_audit.ReceiptStore(stores, "login", "erase", 1)
        assert _audit_store(login) is login and _audit_store(receipt) is receipt
    finally:
        stores.close()
