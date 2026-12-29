"""An open event stream ends once its session is deleted, and sends nothing of it after that."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from harness import api, apps
from harness.apps import _session_events_stream
from harness.llm import Completion
from harness.principal import resolve_human
from request_limit import limit_requests
from test_browser_pairing import ORIGIN, pair
from test_phase6 import app_client, wait_for
from waits import looks_no_more, scaled

DAY = 86400.0


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A Server with a paired browser App. A stream never looks again by itself: only the delete can end it."""
    for module in (api, apps):
        looks_no_more(monkeypatch, module)
    client, m = app_client(tmp_path, [Completion(content="finished")])
    limit_requests(client.app, 10)
    with client:
        headers = {"Authorization": f"Bearer {pair(client)['token']}", "Origin": ORIGIN}
        yield SimpleNamespace(client=client, m=m, headers=headers)


def app_session(server) -> str:
    made = server.client.post("/api/v1/sessions", headers=server.headers, json={"prompt": "hello", "retention_days": 1})
    return settled(server, made)


def owner_chat(server) -> str:
    return settled(server, server.client.post("/chats", json={"prompt": "hello"}))


def settled(server, made) -> str:
    sid = made.json()["id"]
    wait_for(lambda: server.m.db.sessions.get_session(sid)["status"] == "done" and sid not in server.m.tasks)
    return sid


def ticket_url(server, sid: str) -> str:
    return server.client.post(f"/api/v1/sessions/{sid}/events/ticket", headers=server.headers).json()["events_url"]


class Watcher:
    """A stream that is read until it ends, beside the test. Once made, it has sent every stored event."""

    def __init__(self, server, sid: str, url: str, headers: dict):
        self.client, self.url, self.headers, self.answer = server.client, url, headers, None
        self.thread = threading.Thread(target=self._read, daemon=True)
        before = set(server.m.bus._subs.get(sid, ()))
        self.thread.start()
        [self.sub] = wait_for(lambda: set(server.m.bus._subs.get(sid, ())) - before)
        self.sent_all()

    def _read(self) -> None:
        self.answer = self.client.get(self.url, headers=self.headers)

    def sent_all(self) -> None:
        """Wait until the stream has sent the stored events and those of its queue. A delete ends it at once, so what
        it has not sent by then is never sent. It asks its queue for the next event only when all others are out."""
        wait_for(lambda: self.sub.queue._getters)

    def ended(self) -> str:
        self.thread.join(scaled(5))
        assert self.answer is not None, "the stream is still open"
        return self.answer.text


def test_the_streams_of_an_app_session_end_when_the_app_deletes_it_and_no_new_one_opens(server):
    client, sid = server.client, app_session(server)
    url = ticket_url(server, sid)
    streams = [Watcher(server, sid, url, {"Origin": ORIGIN}),
               Watcher(server, sid, f"/api/v1/sessions/{sid}/events", server.headers)]
    other = app_session(server)
    kept = Watcher(server, other, f"/api/v1/sessions/{other}/events", server.headers)
    assert client.delete(f"/api/v1/sessions/{sid}", headers=server.headers).status_code == 204
    for stream in streams:
        text = stream.ended()
        assert "run_finished" in text and "delete" not in text and "erase" not in text
    # What the page's EventSource gets when it connects again by itself: a refusal, which it takes as final.
    again = client.get(url, headers={"Origin": ORIGIN, "Last-Event-ID": "3"})
    assert (again.status_code, again.json()["detail"]) == (404, "no session matches that id")
    server.m.db.conn.execute("UPDATE stream_tickets SET expires_at = ?", (time.time() - 1,))
    assert client.get(url, headers={"Origin": ORIGIN}).status_code == 401

    assert kept.answer is None  # another session's stream goes on
    assert client.delete(f"/api/v1/sessions/{other}", headers=server.headers).status_code == 204
    kept.ended()


def test_the_stream_of_an_app_session_ends_when_its_retention_time_is_over(server):
    sid = app_session(server)
    stream = Watcher(server, sid, ticket_url(server, sid), {"Origin": ORIGIN})
    report = server.client.portal.call(server.m.sweep_app_data, time.time() + 2 * DAY)
    assert report["sessions_expired"] == [sid]
    stream.ended()


@pytest.mark.parametrize("prefix", ["", "/api/admin/v1"])
def test_the_owners_streams_of_a_chat_end_when_the_chat_is_deleted(server, prefix):
    sid = owner_chat(server)
    streams = [Watcher(server, sid, f"{prefix}/chats/{sid}/events", {}) for _ in range(2)]
    assert server.client.delete(f"{prefix}/chats/{sid}").status_code == 200
    for stream in streams:
        assert "run_finished" in stream.ended()
    assert server.client.get(f"{prefix}/chats/{sid}/events").status_code == 404


def test_a_delete_that_fails_ends_no_stream(server, monkeypatch):
    sid = app_session(server)
    stream = Watcher(server, sid, ticket_url(server, sid), {"Origin": ORIGIN})
    with monkeypatch.context() as broken:
        def fail(_s):
            raise OSError("made up")
        broken.setattr(server.m, "_erase_files", fail)
        with pytest.raises(OSError, match="made up"):
            server.client.portal.call(server.m._erase_session, sid)
    server.client.portal.call(server.m.bus.aemit, sid, "error", {"message": "still here"})
    stream.sent_all()
    server.client.portal.call(server.m._erase_session, sid)
    assert "still here" in stream.ended()


def test_a_stream_ends_too_when_the_delete_is_cancelled_while_it_writes(server, monkeypatch):
    m, sid = server.m, app_session(server)
    stream = Watcher(server, sid, ticket_url(server, sid), {"Origin": ORIGIN})
    writing, go_on, delete = threading.Event(), threading.Event(), m.db.delete_session

    def held(sid):
        writing.set()
        assert go_on.wait(scaled(10))
        delete(sid)

    async def cancelled() -> None:
        task = asyncio.create_task(m._erase_session(sid))
        while not writing.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0)
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(m.db, "delete_session", held)
    server.client.portal.call(cancelled)
    assert m.db.sessions.get_session(sid) is None
    stream.ended()


OPEN = {"app": lambda server, sid: _session_events_stream(_request(server), server.m, sid, "owner", 0, True,
                                                          {"bundled": True}),
        "owner": lambda server, sid: api._conversation_events(_request(server), server.m, sid, 0, True)}


def _request(server):
    async def connected() -> bool:
        return False
    return SimpleNamespace(is_disconnected=connected, state=SimpleNamespace(access=resolve_human(server.m.cfg, None)))


async def _rest(stream) -> list[str]:
    async def read() -> list[str]:
        return [frame async for frame in stream]
    return await asyncio.wait_for(read(), scaled(5))


@pytest.mark.parametrize("kind", OPEN)
def test_events_that_wait_to_be_sent_are_not_sent_after_the_delete(server, kind):
    m, sid = server.m, owner_chat(server)

    async def scenario() -> tuple[list[str], list[str]]:
        replaying, following = OPEN[kind](server, sid), OPEN[kind](server, sid)
        await anext(replaying)
        await anext(replaying)  # a first event is out, the others are still to come
        for _ in range(1 + len(m.db.sessions.events(sid))):
            await anext(following)
        for n in range(3000):  # more than a stream's queue holds
            m.bus.ephemeral(sid, "delta", {"kind": "content", "text": str(n)})
        m.delete_chat(sid)
        return await _rest(replaying), await _rest(following)

    assert server.client.portal.call(scenario) == ([], [])


@pytest.mark.parametrize("kind", OPEN)
def test_a_stream_that_opens_while_its_session_is_deleted_ends_at_once(server, kind):
    m, sid = server.m, owner_chat(server)

    async def scenario() -> list[str]:
        stream = OPEN[kind](server, sid)  # the route found the session; the first step of the stream comes later
        m.delete_chat(sid)
        return await _rest(stream)

    assert server.client.portal.call(scenario) == []
    assert not server.m.bus._subs.get(sid)
