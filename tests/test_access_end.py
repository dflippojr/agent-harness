"""Switching a household member off, or revoking an App or a device, ends their work: at once, completely, and also
after a restart. All people, Apps and keys are made up, and the model is a script."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import access_end, cli_backends, cli_domains, end_users, hosted_runs, sandbox, storage
from harness import clone as clone_mod
from harness import projects
from harness.admin import PREFIX
from harness.api import create_app
from harness.config import BackendConfig, Project
from harness.end_users import Attempt
from harness.github_auth import MemberOps
from harness.llm import Completion
from harness.manager import HarnessError, Manager
from harness.principal import OWNER_USER_ID
from harness.runner import ACTIVE, END_PENDING, access_ended
from host_git import needs_host_git
from test_app_stores import BALANCE
from test_daemon import call, make_cfg
from test_household import ALICE, OWNER, H, create_member
from test_phase3 import make_repo, sh
from test_phase4 import FakeRunner, executor, fast_hub, mac_cfg  # noqa: F401 - fast_hub is a fixture
from test_phase6 import wait_for
from waits import scaled


class Chat:
    """A model whose answer the task's text decides: `hang` never ends, `ask` needs an approval, `app` calls the App,
    `shell` runs a long command, and all else is done at once."""

    def __init__(self):
        self.calls = 0
        self.tasks: list[str] = []      # the task's text, for each call

    async def __call__(self, model, messages, tools, on_delta=None, max_tokens=None, extra=None, timeout=0,
                       on_progress=None):
        self.calls += 1
        task = [m["content"] for m in messages if m["role"] == "user"][-1]
        self.tasks.append(task)
        if task.startswith("ask"):
            return Completion(tool_calls=[call("run_shell", self.calls, command="git push origin main")])
        if task.startswith("app"):
            return Completion(tool_calls=[call("get_balance", self.calls, account="checking")])
        if task.startswith("shell"):
            return Completion(tool_calls=[call("run_shell", self.calls, command="sleep 300")])
        if task.startswith("write") and messages[-1]["role"] != "tool":
            return Completion(tool_calls=[call("write_file", self.calls, path="new.txt", content="x")])
        if task.startswith("hang"):
            await asyncio.Event().wait()
        return Completion(content="ok")


class Someone:
    """A member, an App or a device: how it sends requests, and how its access is ended and given back."""

    def __init__(self, client, m, kind: str):
        self.client, self.m, self.kind = client, m, kind
        if kind == "member":
            self.id = create_member(client, ALICE, "Alice", max_running=5, max_queued=9)["user_id"]
            self.headers = H(ALICE)
        else:
            made = client.post("/keys", headers=H(OWNER), json={"name": "shop", "kind": kind, "scopes": ["sessions"]}).json()
            self.id, self.headers = made["id"], {"Authorization": f"Bearer {made['key']}"}

    def start(self, prompt: str, **body) -> str:
        made = self.client.post("/api/v1/sessions", headers=self.headers, json={"prompt": prompt, **body})
        assert made.status_code == 201, made.text
        return made.json()["id"]

    def end(self):
        if self.kind == "member":
            return self.client.patch(f"{PREFIX}/accounts/{self.id}", json={"enabled": False}, headers=H(OWNER))
        return self.client.delete(f"/keys/{self.id}", headers=H(OWNER))

    def give_back(self):
        if self.kind == "member":
            return self.client.patch(f"{PREFIX}/accounts/{self.id}", json={"enabled": True}, headers=H(OWNER))
        return self.client.post(f"{PREFIX}/apps/{self.id}/restore", headers=H(OWNER))

    def mark(self) -> None:
        """Only the record that the access has ended, as when the server stopped right after it."""
        main = self.m.db.main
        if self.kind == "member":
            main.write(lambda: main.accounts.update_account(self.id, enabled=0))
        else:
            main.write(lambda: main.conn.execute("UPDATE api_keys SET revoked_at = ?, erase_after = ? WHERE id = ?",
                                                 (time.time(), time.time() + 7 * 86400, self.id)))

    def marked(self) -> bool:
        if self.kind == "member":
            return not self.m.db.accounts.account_by_id(self.id)["enabled"]
        return bool(self.m.db.credentials.get_api_key(self.id)["revoked_at"])

    def status(self, sid: str) -> str:
        return self.m.db.sessions.get_session(sid)["status"]


def server(tmp_path, chat=None, cfg=None) -> tuple[TestClient, Manager]:
    cfg = cfg or make_cfg(tmp_path)
    cfg.allowed_logins = [OWNER]
    cfg.app_max_running, cfg.app_max_queued = 5, 9
    m = Manager(cfg, chat=chat or Chat())
    return TestClient(create_app(m)), m


def audit(m: Manager, action: str, target: str) -> list[dict]:
    """The log's rows, oldest first."""
    return m.db.accounts.audit_page(action=action, target_id=target)["items"][::-1]


PEOPLE = pytest.mark.parametrize("kind", ["member", "app", "device"])


def work_of_every_kind(who: Someone) -> dict[str, str]:
    """A session that waits for an approval, one that is in a model call, and one in the queue behind it; for an App
    one that waits for its App too."""
    work = {"waiting_approval": who.start("ask")}
    wait_for(lambda: who.status(work["waiting_approval"]) == "waiting_approval")
    if who.kind == "app":
        work["waiting_app"] = who.start("app", tools=[BALANCE])
        wait_for(lambda: who.status(work["waiting_app"]) == "waiting_app")
    work["running"] = who.start("hang")
    wait_for(lambda: who.status(work["running"]) == "running")
    work["queued"] = who.start("hang too")
    assert {name: who.status(sid) for name, sid in work.items()} == {name: name for name in work}
    return work


def all_cancelled(who: Someone, work) -> bool:
    return {who.status(sid) for sid in work} == {"cancelled"}


@PEOPLE
def test_all_work_ends_with_the_access_and_stays_ended(tmp_path, kind):
    chat = Chat()
    client, m = server(tmp_path, chat)
    with client:
        who = Someone(client, m, kind)
        done = who.start("say ok")
        wait_for(lambda: who.status(done) == "done")
        work = work_of_every_kind(who)
        owners = client.post("/sessions", headers=H(OWNER), json={"prompt": "hang, the owner's"}).json()["id"]

        def theirs() -> list[str]:
            return [task for task in chat.tasks if "the owner's" not in task]

        ended = who.end()
        assert ended.status_code == (200 if kind == "member" else 204), ended.text
        assert all_cancelled(who, work.values()) and who.status(done) == "done"
        assert not any(m.db.sessions.pending_approvals(sid) for sid in work.values())
        assert not set(work.values()) & set(m.tasks)
        wait_for(lambda: who.status(owners) == "running")       # the place is free, and the owner's work goes on

        calls = theirs()
        assert who.give_back().status_code == 200
        assert all_cancelled(who, work.values()) and who.status(owners) == "running"
        assert theirs() == calls


@PEOPLE
def test_a_restart_after_the_record_alone_cancels_the_work(tmp_path, kind):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        work = work_of_every_kind(who)
        who.mark()
    left = {sid: who.status(sid) for sid in work.values()}
    assert set(left.values()) <= set(ACTIVE)       # the server stopped before anything was cancelled

    chat = Chat()
    client, again = server(tmp_path, chat, m.cfg)
    with client:
        who.client, who.m = client, again
        wait_for(lambda: all_cancelled(who, work.values()))
        wait_for(lambda: not set(work.values()) & set(again.tasks))
    assert chat.calls == 0


@PEOPLE
@pytest.mark.parametrize("held_at", ["_refuse_during_operation", "_enforce_queue_caps"])
def test_a_message_let_in_before_starts_nothing_after(tmp_path, kind, held_at):
    """The message is held in its write, once before and once after it looks at the access. The access ends meanwhile."""
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        sid = who.start("say ok")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        reached, go_on, original = threading.Event(), threading.Event(), getattr(m, held_at)

        def hold(*args):
            original(*args)
            reached.set()
            assert go_on.wait(scaled(20))
        setattr(m, held_at, hold)
        answers = {}
        message = threading.Thread(target=lambda: answers.update(message=client.post(
            f"/api/v1/sessions/{sid}/messages", headers=who.headers, json={"content": "hang"})))
        end = threading.Thread(target=lambda: answers.update(end=who.end()))
        message.start()
        assert reached.wait(scaled(20))
        end.start()
        # Where the sessions are in the store of the record, the record waits for the held write; else it comes first.
        deadline = time.monotonic() + 1.0
        while not who.marked() and time.monotonic() < deadline:
            time.sleep(0.01)
        go_on.set()
        message.join(scaled(30))
        end.join(scaled(60))
        assert answers["end"].status_code in (200, 204), answers["end"].text
        assert who.status(sid) in ("done", "cancelled") and sid not in m.tasks
        time.sleep(0.2)
        assert who.status(sid) in ("done", "cancelled") and sid not in m.tasks


@PEOPLE
def test_a_create_let_in_before_starts_nothing_after(tmp_path, kind):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        original = m.create

        def create(*args, **kwargs):
            who.mark()      # after the request was let in
            return original(*args, **kwargs)
        m.create = create
        refused = client.post("/api/v1/sessions", headers=who.headers, json={"prompt": "hang"})
        assert refused.status_code == (403 if kind == "member" else 401), refused.text
        assert m.db.sessions.sessions_with_status(*ACTIVE) == [] and not m.tasks


@needs_host_git
@PEOPLE
def test_a_fork_let_in_before_starts_nothing_after(tmp_path, kind):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        sid = who.start("write a file")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        original = m._insert_created

        def insert(*args, **kwargs):
            who.mark()
            return original(*args, **kwargs)
        m._insert_created = insert
        with pytest.raises(HarnessError) as refused:
            client.portal.call(lambda: m.fork(sid, 1, "hang"))
        assert refused.value.status == (403 if kind == "member" else 401)
        assert m.db.sessions.sessions_with_status(*ACTIVE) == [] and not m.tasks


@PEOPLE
def test_a_run_that_has_not_begun_ends_too(tmp_path, kind):
    """A task that is cancelled before its first step runs none of its code."""
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        sid = who.start("say ok")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)

        async def restart_and_end():
            m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, status="queued"))
            who.mark()
            m._spawn(sid)
            if kind == "member":
                await m.disable_member(who.id)
            else:
                await m.access_end.app(who.id)
        client.portal.call(restart_and_end)
        assert who.status(sid) == "cancelled" and sid not in m.tasks


@pytest.mark.parametrize("step, named", [
    ("google", "ending their web sign-ins"), ("github", "stopping their GitHub access"),
    ("keys", "removing their stored keys"), ("streams", "closing their live streams"),
    ("docker", "removing their CLI state")])
def test_a_step_that_fails_is_named_and_the_second_try_finishes(tmp_path, monkeypatch, step, named):
    dropped, broken = [], [True]

    async def drop(*args, **kwargs):
        if step == "docker" and broken[0]:
            raise FileNotFoundError("docker")
        dropped.append(args)
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", drop)
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, "member")
        m.db.accounts.set_member_api_key(who.id, "claude", b"sealed", "last")
        work = work_of_every_kind(who)
        place, name = {"google": (m.google_signin, "member_disabled"), "github": (m.github_auth, "member_disabled"),
                       "keys": (m.member_keys, "purge"), "streams": (m, "revoke_member_streams"),
                       "docker": (m, "_none")}[step]
        original = getattr(place, name, None)

        def fail(*args):
            if broken[0]:
                raise RuntimeError("made to fail")
            return original(*args)
        monkeypatch.setattr(place, name, fail, raising=False)

        answer = client.patch(f"{PREFIX}/accounts/{who.id}", headers=H(OWNER),
                              json={"enabled": False, "display_name": "Al", "max_queued": 3})
        assert all_cancelled(who, work.values())
        assert answer.status_code == 503, answer.text
        assert answer.json()["error"]["code"] == "disable_incomplete"
        assert answer.json()["error"]["details"] == {"failed": [named]}
        row = m.db.accounts.account_by_id(who.id)
        assert (row["enabled"], row["display_name"], row["max_queued"]) == (0, "Al", 3)
        assert bool(m.db.accounts.member_api_keys(who.id)) == (step == "keys")
        assert bool(dropped) == (step not in ("docker", "keys"))

        broken[0] = False
        assert who.end().status_code == 200
        assert not m.db.accounts.member_api_keys(who.id) and len(dropped) == 1
        assert who.end().status_code == 200 and len(dropped) == 1      # nothing was left to do


def test_the_next_start_finishes_what_failed(tmp_path, monkeypatch):
    dropped, broken = [], [True]

    async def drop(*args, **kwargs):
        if broken[0]:
            raise RuntimeError("made to fail")
        dropped.append(args)
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", drop)
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, "member")
        m.db.accounts.set_member_api_key(who.id, "claude", b"sealed", "last")
        assert who.end().status_code == 503
    broken[0] = False
    client, _ = server(tmp_path, cfg=m.cfg)
    with client:
        wait_for(lambda: dropped)
    assert len(dropped) == 1


@PEOPLE
def test_work_that_does_not_stop_is_named_and_the_answer_comes(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(access_end, "END_SECONDS", 0.2)
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        sid = who.start("hang")
        wait_for(lambda: who.status(sid) == "running")
        go_on, record = asyncio.Event(), m.runner._record_cancel

        async def slow(sid_):
            await go_on.wait()
            await record(sid_)
        m.runner._record_cancel = slow
        try:
            answer = who.end()
            assert answer.status_code == 503 and answer.json()["error"]["details"] == {"failed": ["stopping their work"]}
            assert audit(m, "cancel", who.id) == []       # it hasn't stopped
            again = who.end()
            assert again.status_code == 503 and audit(m, "cancel", who.id) == []
            if kind != "member":
                assert [row["outcome"] for row in audit(m, "key.revoke", who.id)] == ["ok", "failure"]
            refused = who.give_back()
            assert refused.status_code == 503 and refused.json()["error"]["code"] == "work_not_stopped" and who.marked()
        finally:
            client.portal.call(go_on.set)
        wait_for(lambda: sid not in m.tasks)
        assert who.status(sid) == "cancelled"
        assert who.end().status_code in (200, 204)
        if kind == "member":    # it stopped between two tries
            assert who.end().status_code == 200
            assert [row["outcome"] for row in audit(m, "cancel", who.id)] == ["ok"]


@pytest.mark.parametrize("kind", ["app", "device"])
def test_a_revoke_whose_later_step_fails_can_be_sent_again(tmp_path, monkeypatch, kind):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        work = work_of_every_kind(who)
        cancel_app = m.end_user_logins.cancel_app
        monkeypatch.setattr(m.end_user_logins, "cancel_app", lambda _app: 1 / 0)
        answer = who.end()
        assert answer.status_code == 503 and answer.json()["error"]["code"] == "revoke_incomplete"
        assert answer.json()["error"]["details"] == {"failed": ["ending the sign-ins of its users"]}
        assert all_cancelled(who, work.values()) and who.marked()
        monkeypatch.setattr(m.end_user_logins, "cancel_app", cancel_app)
        assert who.end().status_code == 204
        assert who.end().status_code == 404
        # The log says what each try did.
        assert [(row["outcome"], row["metadata"].get("reason")) for row in audit(m, "key.revoke", who.id)] == [
            ("ok", None), ("ok", "already_revoked"), ("noop", "already_revoked")]


@PEOPLE
def test_giving_access_back_cancels_what_was_left(tmp_path, kind):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, kind)
        work = work_of_every_kind(who)
        who.mark()
        assert who.give_back().status_code == 200
        assert all_cancelled(who, work.values()) and not who.marked()
        if kind == "member":        # a row for each; for an App the log has the revoke and the restore
            assert [row["outcome"] for row in audit(m, "cancel", who.id)] == ["ok"] * len(work)


def test_a_restore_that_is_refused_cancels_nothing(tmp_path):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, "app")
        sid = who.start("hang")
        wait_for(lambda: who.status(sid) == "running")
        assert who.give_back().status_code == 404       # it isn't revoked
        assert who.status(sid) == "running"


@pytest.mark.parametrize("online", [True, False])
def test_a_revoke_ends_the_work_on_a_runner_too(tmp_path, online):
    cfg = mac_cfg(tmp_path)
    client, m = server(tmp_path, cfg=cfg)
    with client:
        who = Someone(client, m, "app")
        runner = FakeRunner(m.hub, executor(tmp_path, [tmp_path]))
        if online:
            client.portal.call(runner.start)
            wait_for(lambda: m.hub.online("macbook"))
        sid = who.start("shell", project="mac-scratch")
        if online:
            wait_for(lambda: "shell" in runner.seen_ops or "run_shell" in runner.seen_ops)
        else:
            wait_for(lambda: who.status(sid) == "waiting_target")
        try:
            assert who.end().status_code == 204
            assert who.status(sid) == "cancelled" and sid not in m.tasks
            if online:
                wait_for(lambda: not runner.inflight)       # the command there was stopped
        finally:
            client.portal.call(runner.stop)


@needs_host_git
def test_a_merge_under_way_publishes_nothing_after(tmp_path):
    src = make_repo(tmp_path / "src")
    cfg = make_cfg(tmp_path)
    cfg.projects["proj"] = Project(name="proj", repo=str(src))
    client, m = server(tmp_path, cfg=cfg)
    with client:
        who = Someone(client, m, "app")
        sid = who.start("say ok", project="proj")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        before = sh(src, "for-each-ref")

        async def scanned(*_args):
            who.mark()
            return m.db.sessions.get_session(sid)["base_commit"]
        m._scanned_head = scanned
        with pytest.raises(HarnessError) as refused:
            client.portal.call(lambda: m.review(sid, "merge"))
        assert refused.value.status == 401
        assert sh(src, "for-each-ref") == before and not m.db.sessions.get_session(sid)["review"]


@needs_host_git
@PEOPLE
@pytest.mark.parametrize("action", ["merge", "discard"])
def test_a_review_that_waits_for_the_repository_ends_with_the_access(tmp_path, kind, action):
    src = make_repo(tmp_path / "src")
    cfg = make_cfg(tmp_path)
    cfg.projects["proj"] = Project(name="proj", repo=str(src))
    client, m = server(tmp_path, cfg=cfg)
    with client:
        who = Someone(client, m, "app" if kind == "member" else kind)
        sid = who.start("write it", project="proj")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        if kind == "member":        # a member has no local project, so the session is made theirs
            who = Someone(client, m, kind)
            m.project_for_session = lambda _s: cfg.projects["proj"]
            m.db.sessions.update_session(sid, owner_id=who.id, app_id="")
        before, tries, real = sh(src, "for-each-ref"), [], projects.without_waiting

        def tried(step, *args, **kwargs):
            tries.append(step.__name__)
            return real(step, *args, **kwargs)
        projects.without_waiting, answer = tried, []

        def review() -> None:
            try:
                client.portal.call(lambda: m.review(sid, action))
            except HarnessError as e:
                answer.append(e)
        thread = threading.Thread(target=review)
        try:
            with projects.hold_repository(src):
                thread.start()
                wait_for(lambda: action in tries)
                who.mark()
            thread.join(scaled(30))
        finally:
            projects.without_waiting = real
        with pytest.raises(HarnessError) as later:
            m._refuse_ended(m.db.sessions.get_session(sid))
        assert [(e.status, str(e)) for e in answer] == [(later.value.status, str(later.value))]
        assert sh(src, "for-each-ref") == before and not m.db.sessions.get_session(sid)["review"]
        assert Path(m.db.sessions.get_session(sid)["workspace"]).is_dir()
        with projects.hold_repository(src, 0):      # it is free
            pass
        if action == "discard":     # what an ended access left can be discarded
            client.portal.call(lambda: m.review(sid, action))
            assert m.db.sessions.get_session(sid)["review"] == "discarded"


def test_a_process_that_is_registered_after_the_kill_is_stopped():
    ops = MemberOps()
    began = ops.generation("someone")
    ops.kill("someone")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    try:
        ops.register("someone", proc)
        ops.stop_if_late("someone", proc, began)
        assert proc.wait(scaled(10)) != 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_sign_in_that_starts_while_its_app_is_revoked_is_ended(tmp_path):
    client, m = server(tmp_path)
    with client:
        who, ended = Someone(client, m, "app"), []

        async def start(*_args, **_kwargs):
            who.mark()
            return {"attempt_id": "made-up"}
        m.end_user_logins.start, m.end_user_logins.cancel_app = start, ended.append
        m.cfg.backends["claude"] = BackendConfig(enabled=True)
        answer = client.post("/api/v1/end-users/dana/logins/claude", headers=who.headers)
        assert answer.status_code == 401, answer.text
        assert ended == [who.id]


def test_the_owners_own_work_is_never_ended(tmp_path):
    _, m = server(tmp_path)
    assert not access_ended(m.db, {"owner_id": OWNER_USER_ID, "app_id": ""})
    assert not access_ended(m.db, {"owner_id": "", "app_id": ""})
    assert access_ended(m.db, {"owner_id": "nobody", "app_id": ""})
    m.db.close()


class LastingRunner(FakeRunner):
    """A runner that lives on when the server's loop is gone, with the commands that it runs."""

    def __init__(self, hub, commands):
        super().__init__(hub, commands)
        self.threads = ThreadPoolExecutor(8)

    async def _work(self, req):
        self.seen_ops.append(req["op"])
        try:
            value = await asyncio.get_running_loop().run_in_executor(
                self.threads, self.executor.handle, req["id"], req["op"], req["params"])
            self.hub.result(self.name, req["id"], True, value)
        finally:
            self.inflight.discard(req["id"])


@pytest.mark.parametrize("back", ["before the session ends", "later"])
def test_a_command_that_a_runner_kept_over_a_restart_is_stopped(tmp_path, back):
    cfg = mac_cfg(tmp_path)
    client, m = server(tmp_path, cfg=cfg)
    commands = executor(tmp_path, [tmp_path])
    with client:
        who = Someone(client, m, "app")
        runner = LastingRunner(m.hub, commands)
        client.portal.call(runner.start)
        wait_for(lambda: m.hub.online("macbook"))
        sid = who.start("shell", project="mac-scratch")
        wait_for(lambda: commands.procs)
        who.mark()
        client.portal.call(runner.stop)     # the connection is lost; the command goes on
    try:
        assert commands.procs
        client, again = server(tmp_path, cfg=cfg)
        with client:
            who.m = again
            runner = LastingRunner(again.hub, commands)
            if back == "later":
                wait_for(lambda: who.status(sid) == "cancelled")
                assert commands.procs
            client.portal.call(runner.start)
            wait_for(lambda: not commands.procs)
            wait_for(lambda: who.status(sid) == "cancelled" and sid not in again.tasks)
            client.portal.call(runner.stop)
    finally:
        commands.op_kill_session({"session": sid})


@pytest.mark.parametrize("command", ["run_shell", "verify", "git_clone"])
def test_a_resumed_run_stops_the_command_that_a_runner_kept(tmp_path, command):
    """Each of these runs a command on the runner; the test only changes which of them the run says it was in."""
    cfg = mac_cfg(tmp_path)
    client, m = server(tmp_path, cfg=cfg)
    commands = executor(tmp_path, [tmp_path])
    with client:
        who = Someone(client, m, "app")
        runner = LastingRunner(m.hub, commands)
        client.portal.call(runner.start)
        wait_for(lambda: m.hub.online("macbook"))
        sid = who.start("shell", project="mac-scratch")
        wait_for(lambda: commands.procs)
        old = list(commands.procs.values())
        client.portal.call(runner.stop)
    try:
        client, again = server(tmp_path, cfg=cfg)
        executing = again.db.sessions.get_session(sid)["run"]["executing"]
        again.db.for_session(sid).write(
            lambda: again.db.sessions.patch_run(sid, executing={**executing, "name": command}))
        with client:
            who.client, who.m = client, again
            runner = LastingRunner(again.hub, commands)
            client.portal.call(runner.start)
            wait_for(lambda: all(proc.poll() is not None for proc in old))
            assert who.end().status_code == 204
            assert who.status(sid) == "cancelled"
            client.portal.call(runner.stop)
    finally:
        commands.op_kill_session({"session": sid})


@pytest.mark.parametrize("backend, target", [("local", "macbook"), ("claude", "tower")])
@pytest.mark.parametrize("way", ["its run ends at once", "it is cancelled already", "no run works on it",
                                 "its end was interrupted"])
def test_whoever_ends_a_session_stops_what_an_earlier_process_left(tmp_path, monkeypatch, backend, target, way):
    cfg = mac_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True)
    client, m = server(tmp_path, cfg=cfg)
    stopped = []

    async def docker(cmd, **_kwargs):
        stopped.append(cmd[-1])
        return 0, "", ""
    monkeypatch.setattr(cli_backends, "run_cmd", docker)
    with client:
        who = Someone(client, m, "app")
        monkeypatch.setattr(m.hub, "fire", lambda name, op, params: stopped.append((name, op, params["session"])))
        sid = who.start("say ok")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        stopped.clear()
        status = "running" if way in ("its run ends at once", "no run works on it") else "cancelled"
        m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, status=status, backend=backend, target=target))
        who.mark()
        client.portal.call({"no run works on it": lambda: m.runner.cancel_idle(sid),
                            "its end was interrupted": lambda: m.runner.end_pending_run(sid)}.get(
                                way, lambda: m.runner.run(sid, recovered=True)))
        assert who.status(sid) == "cancelled"
        assert sorted(stopped, key=str) == ([("macbook", "kill_session", sid)] if target == "macbook" else
                                            [f"harness-{sid}-claude", f"harness-{sid}-mcp"])
        assert not m.runner._recovered_runs & {sid}


def test_a_left_over_container_that_does_not_go_is_tried_again(tmp_path, monkeypatch):
    monkeypatch.setattr("harness.hosted_runs.CLI_STOP_RETRY_SECONDS", 0.01)
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True)
    client, m = server(tmp_path, cfg=cfg)
    broken, removed = [True], []

    async def docker(cmd, **_kwargs):
        if broken[0]:
            return 1, "", "made to fail"
        removed.append(cmd[-1])
        return 0, "", ""
    monkeypatch.setattr(cli_backends, "run_cmd", docker)
    with client:
        who = Someone(client, m, "app")
        sid = who.start("say ok")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, status="running", backend="claude"))
        who.mark()
        client.portal.call(lambda: m.runner.run(sid, recovered=True))
        assert who.status(sid) == "cancelled" and not removed
        broken[0] = False
        wait_for(lambda: f"harness-{sid}-claude" in removed)


class Containers:
    """A container engine for the hosted CLIs, and the CLIs. `log` says in order what happened to their containers: each
    start, and each removal with what it found."""

    def __init__(self, monkeypatch, runner):
        self.log: list[str] = []
        self.running: set[str] = set()
        self.fails = False          # Docker removes nothing
        self.works_from_next_start = False
        self.held: threading.Event | None = None        # the next removal waits for this inside `docker rm`
        self.holding = threading.Event()
        self.held_failed = False    # the removal that waited has failed
        monkeypatch.setattr(cli_backends, "run_cmd", self.run_cmd)
        runner.cli_factory = self.cli
        runner._cli_credentials = lambda *_args: (
            {"policy": "subscription", "source": "made up", "assignment_id": ""}, False, "")

    async def run_cmd(self, cmd, **_kwargs):
        name = cmd[-1]
        cli = cmd[1] == "rm" and name.endswith("-claude")
        if cli and self.held is not None:
            held, self.held = self.held, None
            self.holding.set()
            await asyncio.to_thread(held.wait, scaled(20))
            self.held_failed = self.fails
        if self.fails:
            return 1, "", "made to fail"
        if cli:
            self.log.append("removed" if name in self.running else "nothing there")
            self.running.discard(name)
        return 0, "", ""

    def cli(self, session_id, **_kwargs):
        engine, name = self, f"harness-{session_id}-claude"

        class Cli:
            backend_session_id, container = "made-up", name

            async def start(self):
                if engine.works_from_next_start:
                    engine.fails = False
                await cli_backends.clear_container(name)
                assert name not in engine.running, "the name is taken"
                engine.running.add(name)
                engine.log.append("started")

            async def initialize(self, _prompt):
                await asyncio.Event().wait()

            async def stop(self):
                await cli_backends.end_container(name)
        return Cli()


def stopped_at_the_end(tmp_path, monkeypatch, kind: str):
    """The server stopped before a hosted session's end was over, and is made anew while Docker removes nothing. Its CLI
    is still there. `kind` says whose the session is: the owner's, an App's that was revoked, or an end user's."""
    monkeypatch.setattr(hosted_runs, "CLI_STOP_RETRY_SECONDS", 0.05)
    cfg = make_cfg(tmp_path)
    cfg.backends["claude"] = BackendConfig(enabled=True)
    client, m = server(tmp_path, cfg=cfg)
    with client:
        who = Someone(client, m, "app")
        if kind == "the owner":
            who.headers = H(OWNER)
        sid = who.start("say ok")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)

        def ending() -> None:
            m.db.sessions.update_session(sid, backend="claude", model="claude-opus-5",
                                         status="running" if kind == "a revoked App" else "done",
                                         end_user="dana" if kind == "an end user" else "")
            m.db.sessions.patch_run(sid, **{END_PENDING: True})
        m.db.for_session(sid).write(ending)
        if kind == "a revoked App":
            who.mark()
    client, m = server(tmp_path, cfg=cfg)
    who.client, who.m = client, m
    engine = Containers(monkeypatch, m.runner)
    engine.fails, engine.running = True, {f"harness-{sid}-claude"}
    return client, m, who, sid, engine


def say(who: Someone, sid: str, content: str = "go on") -> None:
    answer = who.client.post(f"/api/v1/sessions/{sid}/messages", headers=who.headers, json={"content": content})
    assert answer.status_code == 200, answer.text


def given_back(who: Someone, kind: str) -> None:
    if kind == "a revoked App":
        answer = who.give_back()
        assert answer.status_code == 200, answer.text
        who.headers = {"Authorization": f"Bearer {answer.json()['key']}"}


WHOSE = pytest.mark.parametrize("kind", ["the owner", "a revoked App"])


@WHOSE
def test_the_next_run_keeps_its_cli_when_an_earlier_one_is_still_being_removed(tmp_path, monkeypatch, kind):
    """Docker works again from the start of the next run on. Each earlier try failed, and the next would be due soon."""
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, kind)
    engine.works_from_next_start = True
    with client:
        wait_for(lambda: sid not in m.tasks and who.status(sid) not in ACTIVE)
        given_back(who, kind)
        say(who, sid)
        wait_for(lambda: "started" in engine.log)
        time.sleep(0.5)      # ten times the time between two tries
        assert engine.log == ["removed", "started"] and engine.running
        assert client.post(f"/api/v1/sessions/{sid}/cancel", headers=who.headers).status_code == 200
        assert engine.log == ["removed", "started", "removed"] and not engine.running


@WHOSE
def test_the_next_cli_starts_after_a_removal_that_is_under_way(tmp_path, monkeypatch, kind):
    """The message comes while a later try is inside `docker rm` of the name that the next CLI gets."""
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, kind)
    with client:
        wait_for(lambda: sid not in m.tasks and who.status(sid) not in ACTIVE)
        given_back(who, kind)
        go_on = engine.held = threading.Event()
        try:
            assert engine.holding.wait(scaled(20))
            engine.fails = False
            say(who, sid)
            wait_for(lambda: sid in m.runner._cli_sessions)
            time.sleep(0.3)
            before = list(engine.log)
        finally:
            go_on.set()
        wait_for(lambda: len(engine.log) >= 3)
        time.sleep(0.3)
        assert engine.log == ["removed", "nothing there", "started"] and engine.running
        assert before == []


def test_a_run_that_is_cancelled_before_its_cli_starts_leaves_the_earlier_one_to_a_later_try(tmp_path, monkeypatch):
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, "the owner")
    with client:
        wait_for(lambda: sid not in m.tasks and who.status(sid) not in ACTIVE)
        go_on = engine.held = threading.Event()
        try:
            assert engine.holding.wait(scaled(20))
            say(who, sid)
            wait_for(lambda: sid in m.runner._cli_sessions)
            assert client.post(f"/api/v1/sessions/{sid}/cancel", headers=who.headers).status_code == 200
        finally:
            go_on.set()
        wait_for(lambda: engine.held_failed)        # so that this try is not the one that removes the container
        assert engine.running and "started" not in engine.log
        engine.fails = False
        wait_for(lambda: not engine.running)
        wait_for(lambda: not m.runner.clis_not_ended())


def test_an_end_users_next_run_is_refused_until_the_earlier_cli_has_ended(tmp_path, monkeypatch):
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, "an end user")
    with client:
        wait_for(lambda: sid not in m.tasks)
        say(who, sid)
        wait_for(lambda: who.status(sid) == "failed" and sid not in m.tasks)
        assert m.db.sessions.get_session(sid)["run"]["failure"]["code"] == "provider_unavailable" and engine.log == []
        engine.fails = False
        wait_for(lambda: not m.runner._locks._kept)
        say(who, sid)
        wait_for(lambda: "started" in engine.log)
        time.sleep(0.3)
        assert engine.log == ["removed", "nothing there", "started"]


@pytest.mark.parametrize("left_by", ["a run that is cancelled", "a run that was over before", "an earlier process"])
def test_a_revoke_names_a_cli_that_does_not_end_until_it_has(tmp_path, monkeypatch, left_by):
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, "an App")
    with client:
        wait_for(lambda: sid not in m.tasks)
        if left_by != "an earlier process":
            engine.fails = False
            wait_for(lambda: not m.runner.clis_not_ended())     # nothing of the earlier process is left
            say(who, sid)
            wait_for(lambda: "started" in engine.log and who.status(sid) == "running")
            engine.fails = True
        if left_by == "a run that was over before":
            assert client.post(f"/api/v1/sessions/{sid}/cancel", headers=who.headers).status_code == 200
            wait_for(lambda: sid not in m.tasks)
        for _ in range(2):
            answer = who.end()
            assert answer.status_code == 503, answer.text
            assert answer.json()["error"]["details"] == {"failed": ["stopping their work"]}
        assert who.status(sid) in ("done", "cancelled") and sid not in m.tasks
        engine.fails = False
        wait_for(lambda: not engine.running and not m.runner.clis_not_ended())
        assert who.end().status_code == 204
        assert who.end().status_code == 404


@pytest.mark.parametrize("way", ["its end was interrupted", "no run works on it"])
def test_a_cli_is_removed_when_the_end_of_its_session_fails_before(tmp_path, monkeypatch, way):
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, "an App")
    failed = []

    async def broken(_sid):
        failed.append(way)
        raise OSError("made to fail")
    with client:
        engine.fails = False
        wait_for(lambda: not m.tasks and not m.runner.clis_not_ended())
        engine.running.add(f"harness-{sid}-claude")
        monkeypatch.setattr(m.runner, "_run_finished", broken)
        if way == "no run works on it":
            m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, status="running"))
        else:
            m.db.for_session(sid).write(lambda: m.db.sessions.patch_run(sid, **{END_PENDING: True}))
        end = m.runner.cancel_idle if way == "no run works on it" else m.runner.end_pending_run
        with pytest.raises(OSError, match="made to fail"):
            client.portal.call(lambda: end(sid))
        assert failed and not engine.running and not m.runner.clis_not_ended()
        assert who.end().status_code == 204
        assert who.end().status_code == 404


def test_a_cli_whose_session_was_erased_is_named_until_it_has_ended(tmp_path, monkeypatch):
    client, m, who, sid, engine = stopped_at_the_end(tmp_path, monkeypatch, "an App")

    async def no_history(_session):
        return None
    with client:
        other = Someone(client, m, "device")
        wait_for(lambda: sid not in m.tasks)
        monkeypatch.setattr(m, "_erase_cli_history", no_history)     # it is in a Docker volume
        assert client.delete(f"/api/v1/sessions/{sid}", headers=who.headers).status_code == 204
        assert m.db.sessions.get_session(sid) is None and engine.running
        assert other.end().status_code == 204       # it isn't theirs
        answer = who.end()
        assert answer.status_code == 503, answer.text
        assert answer.json()["error"]["details"] == {"failed": ["stopping their work"]}
        engine.fails = False
        wait_for(lambda: not engine.running and not m.runner.clis_not_ended())
        assert who.end().status_code == 204


def test_a_sandbox_that_an_earlier_process_left_is_named_until_it_is_gone(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    client, m = server(tmp_path, cfg=cfg)
    with client:
        who = Someone(client, m, "app")
        sid = who.start("say ok")
        wait_for(lambda: who.status(sid) == "done" and sid not in m.tasks)
        m.db.for_session(sid).write(lambda: m.db.sessions.update_session(sid, status="running"))
        who.mark()
    client, m = server(tmp_path, cfg=cfg)
    who.client, who.m = client, m
    left, works, tries = ["a" * 64], [False], []

    async def docker(cmd, **_kwargs):
        if cmd[1] != "rm":
            return 1, "", "made to fail"
        tries.append(cmd[-1])
        if works[0]:
            left.clear()
        return (0, "", "") if works[0] else (1, "", "made to fail")

    async def listed(_self):
        return list(left)

    async def no_network(*_args):
        return True
    monkeypatch.setattr(sandbox.Sandbox, "_left_behind", listed)
    monkeypatch.setattr(sandbox, "remove_egress_network", no_network)
    monkeypatch.setattr(sandbox, "run_cmd", docker)
    with client:
        wait_for(lambda: who.status(sid) == "cancelled" and sid not in m.tasks)
        assert len(tries) == 1
        for _ in range(2):
            answer = who.end()
            assert answer.status_code == 503, answer.text
            assert answer.json()["error"]["details"] == {"failed": ["stopping their work"]}
        works[0] = True
        assert who.end().status_code == 204 and not left
        assert who.end().status_code == 404 and len(tries) == 4


@pytest.mark.parametrize("kind", ["member", "app"])
def test_a_sandbox_that_does_not_stop_is_named_and_tried_again(tmp_path, kind):
    client, m = server(tmp_path)

    class Stuck:
        stop_failed, goes, tries = True, False, 0

        async def remove(self):
            self.tries += 1
            self.stop_failed = not self.goes
    with client:
        who = Someone(client, m, kind)
        sid, others = who.start("say ok"), client.post("/sessions", headers=H(OWNER), json={"prompt": "say ok"}).json()["id"]
        wait_for(lambda: not m.tasks)
        box = m.runner._sandboxes[sid] = Stuck()
        owners = m.runner._sandboxes[others] = Stuck()
        answer = who.end()
        assert answer.status_code == 503, answer.text
        assert answer.json()["error"]["details"] == {"failed": ["stopping their work"]}
        box.goes = True
        assert who.end().status_code == (200 if kind == "member" else 204)
        assert box.tries == 2 and owners.tries == 0


def test_a_clone_from_a_public_address_is_stopped(tmp_path, monkeypatch):
    client, m = server(tmp_path)
    with client:
        who, original, procs, answers = Someone(client, m, "member"), clone_mod._run_clone, [], {}
        monkeypatch.setattr(clone_mod, "workspace_args", list)

        def slow(_cmd, dest, *, on_start=None, **kwargs):
            def started(proc):
                procs.append(proc)
                if on_start:
                    on_start(proc)
            return original([sys.executable, "-c", f"import os, time; os.makedirs({str(dest)!r}); time.sleep(300)"],
                            dest, on_start=started, **kwargs)
        monkeypatch.setattr(clone_mod, "_run_clone", slow)
        request = threading.Thread(target=lambda: answers.update(made=client.post(
            "/api/v1/projects", headers=who.headers, json={"name": "proj", "repo": "https://github.com/made/up"})))
        request.start()
        folder = storage.repos_dir(m.cfg, who.id)
        try:
            wait_for(lambda: procs and folder.is_dir() and list(folder.iterdir()))
            assert who.end().status_code == 200
            assert procs[0].wait(scaled(10)) != 0
        finally:
            for proc in procs:
                proc.kill()
            request.join(scaled(30))
        assert answers["made"].status_code == 403, answers["made"].text
        assert m.db.accounts.get_member_project(who.id, "proj") is None and not list(folder.iterdir())


def test_a_clone_that_ends_after_the_access_records_nothing(tmp_path, monkeypatch):
    client, m = server(tmp_path)
    with client:
        who = Someone(client, m, "member")

        def cloned(_url, dest: Path, _root, **_kwargs):
            dest.mkdir(parents=True)
            (dest / "a").write_text("x")
            who.mark()
        monkeypatch.setattr(clone_mod, "clone_public", cloned)
        answer = client.post("/api/v1/projects", headers=who.headers,
                             json={"name": "proj", "repo": "https://github.com/made/up"})
        assert answer.status_code == 403, answer.text
        assert m.db.accounts.get_member_project(who.id, "proj") is None
        assert not list(storage.repos_dir(m.cfg, who.id).iterdir())


def test_a_key_let_in_before_is_not_stored_after(tmp_path):
    client, m = server(tmp_path)
    with client:
        who, seal = Someone(client, m, "member"), m.member_keys._seal

        def sealed(*args):
            who.mark()
            return seal(*args)
        m.member_keys._seal = sealed
        answer = client.put("/api/v1/me/api-keys/claude", headers=who.headers, json={"key": "sk-ant-" + "a" * 60})
        assert answer.status_code == 403, answer.text
        assert m.db.accounts.member_api_keys(who.id) == []
        assert [row["outcome"] for row in audit(m, "member_key.set", who.id)] == ["denied"]


@pytest.mark.parametrize("trouble", ["an exit code", "a timeout"])
def test_a_sign_in_whose_container_stays_is_tried_again(tmp_path, monkeypatch, trouble):
    client, m = server(tmp_path)
    broken, removed = [True], []

    def docker(cmd, **_kwargs):
        if broken[0] and cmd[-1] == "first":
            if trouble == "a timeout":
                raise subprocess.TimeoutExpired(cmd, 30)
            return subprocess.CompletedProcess(cmd, 1, b"", b"made to fail")
        removed.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    with client:
        who = Someone(client, m, "app")
        monkeypatch.setattr(end_users.subprocess, "run", docker)
        logins = m.end_user_logins
        for name in ("first", "second"):
            logins._attempts[name] = Attempt(name, who.id, name, "claude", time.time() + 600, container=name,
                                             state="waiting")
        answer = who.end()
        assert answer.status_code == 503, answer.text
        assert removed == ["second"] and not any(a.live for a in logins._attempts.values())
        assert who.end().status_code == 503
        broken[0] = False
        assert who.end().status_code == 204 and removed == ["second", "first"]
        assert who.end().status_code == 404 and removed == ["second", "first"]


@pytest.mark.parametrize("state, ended", [("removing", True), ("exited", True), ("running", False)])
def test_a_sign_in_whose_container_docker_is_removing_already_has_ended(tmp_path, monkeypatch, state, ended):
    """What `docker rm -f` answers when the program ended by itself and `--rm` came first."""
    client, m = server(tmp_path)

    def docker(cmd, **_kwargs):
        if cmd[1] == "container":
            return subprocess.CompletedProcess(cmd, 0, f"{state}\n".encode(), b"")
        said = b"Error response from daemon: removal of container first is already in progress\n"
        return subprocess.CompletedProcess(cmd, 1, b"", said)
    with client:
        who = Someone(client, m, "app")
        monkeypatch.setattr(end_users.subprocess, "run", docker)
        m.end_user_logins._attempts["first"] = Attempt("first", who.id, "alice", "claude", time.time() + 600,
                                                       container="first", state="waiting")
        assert who.end().status_code == (204 if ended else 503)
        assert who.end().status_code == (404 if ended else 503)


def test_an_erase_goes_on_when_a_sign_in_container_stays(tmp_path, monkeypatch):
    """A sign-in that could not be ended doesn't end the erase by itself: it goes on to the login volumes. Their removal
    is a stand-in that works. Docker refuses it while a container uses one of them; the next test is about that."""
    client, m = server(tmp_path)

    def docker(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, b"", b"made to fail")

    async def no_volumes(*_args, **_kwargs):
        return None
    with client:
        who = Someone(client, m, "app")
        m.db.for_app(who.id).sessions.register_end_user("alice")
        monkeypatch.setattr(end_users.subprocess, "run", docker)
        monkeypatch.setattr(cli_domains, "drop_end_user_volumes", no_volumes)
        m.end_user_logins._attempts["first"] = Attempt("first", who.id, "alice", "claude", time.time() + 600,
                                                       container="first", state="waiting")
        assert who.end().status_code == 503
        assert m.db.for_app(who.id).sessions.end_users() == ["alice"]
        client.portal.call(lambda: m.erase_app(who.id))
        assert m.db.main.credentials.get_api_key(who.id)["erased_at"] is not None


def test_an_erase_that_docker_refuses_a_login_volume_stays_open(tmp_path, monkeypatch):
    """Docker's answer while a container uses the volume, running or not."""
    client, m = server(tmp_path)

    async def docker(cmd, **_kwargs):
        assert cmd[1:3] == ["volume", "rm"], cmd
        return 1, "", f"Error response from daemon: remove {cmd[-1]}: volume is in use - [made up]"
    monkeypatch.setattr(cli_domains, "run_cmd", docker)
    with client:
        who = Someone(client, m, "app")
        m.db.for_app(who.id).sessions.register_end_user("alice")
        assert who.end().status_code == 204
        with pytest.raises(RuntimeError, match="volume is in use"):
            client.portal.call(lambda: m.erase_app(who.id))
        assert m.db.main.credentials.get_api_key(who.id)["erased_at"] is None
        assert m.db.for_app(who.id).sessions.end_users() == ["alice"]
