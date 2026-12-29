"""A session erase and the harness's own removal of the volume it erases in (an end user's unlink, a household
member's key removal or purge, an App erase) take turns: neither runs between the erase's check that the volume
exists and the eraser's run on it, so no erase puts a removed volume back. Docker is a fake that keeps a set of named
volumes and, like Docker, creates a missing named volume that a `docker run -v` mounts."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from harness import backend_state, cli_domains, member_keys, sandbox
from harness.accounts import AccountService
from harness.api import create_app
from harness.config import BackendConfig
from harness.manager import HarnessError, Manager
from test_daemon import Script, make_cfg
from test_namespace_audit import _hosted, create

BOUND = 10  # seconds: every wait is bounded, so an order that deadlocks fails instead of hanging


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """A Manager with two household members and two Apps, as in `test_namespace_audit`; sessions are not run."""
    cfg = make_cfg(tmp_path)
    cfg.allowed_logins = ["owner@example.com"]
    m = Manager(cfg, chat=Script([]))
    monkeypatch.setattr(m, "_spawn", lambda sid: None)
    members = [AccountService(m).create("owner", f"{name}@example.com", name) for name in ("alice", "bob")]
    apps = [m.db.main.credentials.create_api_key(name, "sessions approvals", kind="app") for name in ("app-a", "app-b")]
    headers = [{"Authorization": "Bearer " + secret} for _, secret in apps]
    with TestClient(create_app(m)) as client:
        yield m, client, members, apps, headers


class Docker:
    """Named volumes and the calls made. `hold(match)` stops the first call that `match` accepts until `release()`:
    an inspect after it has answered (the erase knows the volume is there), a removal before it has removed."""

    def __init__(self, volumes):
        self.volumes = set(volumes)
        self.calls: list[list[str]] = []
        self._match = None
        self.reached, self._go = asyncio.Event(), asyncio.Event()

    def hold(self, match) -> None:
        self._match = match

    def release(self) -> None:
        self._go.set()

    async def __call__(self, cmd, **_kwargs):
        cmd = list(cmd)
        self.calls.append(cmd)
        answer = None
        if cmd[1:3] == ["volume", "inspect"]:
            answer = ((0, "[{}]", "") if cmd[3] in self.volumes
                      else (1, "", f"Error response from daemon: get {cmd[3]}: no such volume"))
        if self._match is not None and self._match(cmd):
            self._match = None
            self.reached.set()
            await self._go.wait()
        if answer is not None:
            return answer
        if cmd[1:3] == ["volume", "rm"]:
            self.volumes.difference_update(n for n in cmd[3:] if not n.startswith("-"))
            return 0, "", ""
        if cmd[1] == "run":
            if "-v" in cmd:
                self.volumes.add(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            return 0, "0", ""
        return {"version": (0, "28.0.0", ""), "rm": (0, "", "")}.get(
            cmd[1], (1, "", f"Error: No such container: {cmd[-1]}"))

    def has(self, match) -> bool:
        return any(match(c) for c in self.calls)


def _inspect(c):
    return c[1:3] == ["volume", "inspect"]


def _rm(c):
    return c[1:3] == ["volume", "rm"]


def _run(c):
    return c[1] == "run"


def _docker(monkeypatch, m, volume):
    m.cfg.backends["claude"] = BackendConfig(enabled=True)
    docker = Docker({volume})
    monkeypatch.setattr(cli_domains, "run_cmd", docker)
    monkeypatch.setattr(backend_state, "_volume_exists", lambda v: v in docker.volumes)
    # the CLI's own logout in a container is not what these tests are about
    monkeypatch.setattr(sandbox, "cli_network_problem", lambda *_a, **_k: "no CLI network in this test")
    return docker


async def _not_done_while_held(task) -> bool:
    done, _ = await asyncio.wait({task}, timeout=0.3)
    return not done


def _app_session(setup, monkeypatch):
    m, client, _, apps, headers = setup
    app_id = apps[0][0]["id"]
    sid = create(client, headers[0])
    _hosted(m, sid, end_user="alice")
    m.db.for_app(app_id).sessions.register_end_user("alice")  # as their sign-in does: an App erase removes theirs
    volume = cli_domains.end_user_volume("claude", app_id, "alice")
    return m, app_id, sid, volume, _docker(monkeypatch, m, volume)


def _member_session(setup, monkeypatch):
    m, client, members, _, _ = setup
    user_id = members[0]["user_id"]
    r = client.post("/sessions", headers={"Tailscale-User-Login": "alice@example.com"}, json={"prompt": "synthetic"})
    sid = r.json()["id"]
    end_user = member_keys.end_user_id(user_id)
    _hosted(m, sid, end_user=end_user)
    assert m.db.sessions.get_session(sid)["app_id"] == ""
    volume = cli_domains.end_user_volume("claude", "", end_user)
    return m, user_id, sid, volume, _docker(monkeypatch, m, volume)


def _removals(m, app_id, user_id):
    return {"unlink": lambda: m.end_user_unlink(app_id, "alice", "claude"),
            "key_delete": lambda: m.member_key_delete(user_id, "claude"),
            "purge": lambda: m.drop_owed_member_state(user_id)}


@pytest.mark.parametrize("removal", ["unlink", "key_delete", "purge"])
def test_a_volume_removal_waits_for_an_erase_in_progress_and_no_volume_is_left(setup, monkeypatch, removal):
    if removal == "unlink":
        m, app_id, sid, volume, docker = _app_session(setup, monkeypatch)
        user_id = ""
    else:
        m, user_id, sid, volume, docker = _member_session(setup, monkeypatch)
        app_id = ""
        m.db.main.write(lambda: m.db.main.set_meta(member_keys._STATE_OWED + user_id, "1"))  # their keys were purged
    docker.hold(_inspect)  # the erase has checked the volume and not yet run its eraser

    async def scenario():
        erase = asyncio.create_task(m.erase_session(sid))
        await asyncio.wait_for(docker.reached.wait(), BOUND)
        remove = asyncio.create_task(_removals(m, app_id, user_id)[removal]())
        waited = await _not_done_while_held(remove)
        removed_early = docker.has(_rm)
        docker.release()
        erased, _ = await asyncio.wait_for(asyncio.gather(erase, remove), BOUND)
        return waited, removed_early, erased
    waited, removed_early, erased = asyncio.run(scenario())
    order = [n for c in docker.calls for n, f in (("inspect", _inspect), ("run", _run), ("rm", _rm)) if f(c)]
    assert {"removal waited": waited, "removed during the erase": removed_early, "erased": erased,
            "session left": m.db.sessions.get_session(sid) is not None, "order": order,
            "volume left": volume in docker.volumes} == {
        "removal waited": True, "removed during the erase": False, "erased": True, "session left": False,
        "order": ["inspect", "run", "rm"], "volume left": False}  # nothing put the removed volume back


@pytest.mark.parametrize("removal", ["unlink", "key_delete", "purge"])
def test_an_erase_that_starts_during_a_volume_removal_finds_the_volume_gone_and_runs_no_eraser(setup, monkeypatch,
                                                                                                removal):
    if removal == "unlink":
        m, app_id, sid, volume, docker = _app_session(setup, monkeypatch)
        user_id = ""
    else:
        m, user_id, sid, volume, docker = _member_session(setup, monkeypatch)
        app_id = ""
        m.db.main.write(lambda: m.db.main.set_meta(member_keys._STATE_OWED + user_id, "1"))  # their keys were purged
    docker.hold(_rm)  # the removal is under way: its sessions are stopped, the volume not yet removed

    async def scenario():
        remove = asyncio.create_task(_removals(m, app_id, user_id)[removal]())
        await asyncio.wait_for(docker.reached.wait(), BOUND)
        erase = asyncio.create_task(m.erase_session(sid))
        waited = await _not_done_while_held(erase)
        inspected_early = docker.has(_inspect)
        docker.release()
        _, erased = await asyncio.wait_for(asyncio.gather(remove, erase), BOUND)
        return waited, inspected_early, erased
    waited, inspected_early, erased = asyncio.run(scenario())
    order = [n for c in docker.calls for n, f in (("inspect", _inspect), ("run", _run), ("rm", _rm)) if f(c)]
    assert {"erase waited": waited, "inspected during the removal": inspected_early, "erased": erased,
            "session left": m.db.sessions.get_session(sid) is not None, "order": order,
            "volume left": volume in docker.volumes} == {
        "erase waited": True, "inspected during the removal": False, "erased": True, "session left": False,
        "order": ["rm", "inspect"], "volume left": False}  # the volume was gone: no eraser mounted it


@pytest.mark.parametrize("first", ["app_erase", "unlink"])
def test_an_app_erase_and_an_unlink_of_its_end_user_in_parallel_both_finish(setup, monkeypatch, first):
    m, app_id, _sid, volume, docker = _app_session(setup, monkeypatch)
    docker.hold(_rm)  # the first one is removing volumes when the other one starts
    steps = {"app_erase": lambda: m.erase_app(app_id), "unlink": lambda: m.end_user_unlink(app_id, "alice", "claude")}
    second = "unlink" if first == "app_erase" else "app_erase"

    async def scenario():
        one = asyncio.create_task(steps[first]())
        await asyncio.wait_for(docker.reached.wait(), BOUND)
        two = asyncio.create_task(steps[second]())
        waited = await _not_done_while_held(two)
        docker.release()
        return waited, await asyncio.wait_for(asyncio.gather(one, two, return_exceptions=True), BOUND)
    waited, results = asyncio.run(scenario())  # both finished within the bound: no deadlock
    assert results[0] is None
    assert results[1] is None or isinstance(results[1], HarnessError), results[1]  # an unlink of an erased App
    assert {"second waited": waited, "eraser run": docker.has(_run), "volume left": volume in docker.volumes} == {
        "second waited": True, "eraser run": False, "volume left": False}
