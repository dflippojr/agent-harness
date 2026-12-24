"""A stand-in Mac for the hand-over of an installed update: launchd, the detached helper and a clock.

Real: the runner's loop, client and executor, the updater, and the Server's routes and request queue. The Mac's launchd
keeps the definition it loaded and starts the runner again when it ends. The helper `schedule_launchd_handoff` starts is
run in this process once its time comes. Nothing sleeps: the runner, the updater and the Server share one clock.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import urllib.error
from contextlib import nullcontext
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

from harness import updater
from harness.runner_contract import RunnerError
from harness_modules.runners import service
import old_mac_runner
from mac_runner_support import answer_inline
from test_version_compat import fake_download, installed_runtime, packaged_plist_text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402

TOKEN = "already-paired"
OWED = "handoff-owed.json"
SERVER = "https://tower.example"


class Killed(BaseException):
    """The runner process ends here, whatever it was doing."""


class Mac:
    def __init__(self, tmp_path, monkeypatch, client, hub, token_file, *, runner=harness_runner.Runner):
        self.client, self.hub, self.token_file, self.runner_class = client, hub, token_file, runner
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path
        self.home, self.base = installed_runtime(tmp_path)
        self.plist = self.home / "Library/LaunchAgents/dev.agent-harness.runner.plist"
        self.new_plist = packaged_plist_text(self.home, self.base)
        self.now = 1000.0
        self.loaded: str | None = self.plist.read_text(encoding="utf-8")  # the definition launchd runs
        self.events: list[str] = []     # "installed", "delivered", "restarted" (kickstart), "reloaded" (bootstrap)
        self.runner = None
        self.dead = False               # the current process was ended by launchd
        self.helpers: list[tuple[float, str, dict]] = []
        self.helper_delay = 1.0
        self.kill_at = ""               # where the process is ended, once
        self.fail_bootstrap = self.fail_kickstart = 0   # how many of the next ones launchd refuses
        self.stuck_bootouts = 0         # how many of the next ones leave the job loaded and the runner running
        self.asked_launchd: list[str] = []
        self.at: list[tuple[float, object]] = []    # (time, what happens then)
        self.tasks: list[tuple[float, asyncio.Task]] = []
        self.on_result = lambda payload: None       # may raise in place of the Server's answer
        self.after_result = lambda payload: None    # may raise after the Server had it
        self.when_first_is_over = None  # what happens once whoever asked for the first update has an answer
        self.update_ids: set[str] = set()
        self.messages: list[str] = []   # last_update's message in every accepted poll
        self._patch()

    def _patch(self) -> None:
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep, time=lambda: 1e9 + self.now)
        m = self.monkeypatch
        answer_inline(m)
        fake_download(m)
        for module in (harness_runner, old_mac_runner, service):
            m.setattr(module, "time", clock)
        m.setattr(updater, "time", SimpleNamespace(time=clock.time, sleep=lambda _seconds: None))
        m.setattr(service, "POLL_HOLD_SECONDS", 0)
        m.setattr(harness_runner.urllib.request, "urlopen", self.urlopen)
        m.setattr(updater, "_HANDOFF_DELAY_SECONDS", 0)
        m.setattr(updater.os, "getuid", lambda: 501, raising=False)
        m.setattr(updater, "subprocess", SimpleNamespace(
            run=self.launchctl, Popen=self.start_helper, PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT,
            DEVNULL=subprocess.DEVNULL, CompletedProcess=subprocess.CompletedProcess))
        install = updater._install_targets

        def installing(*args):
            self.kill("installing")
            install(*args)
            self.events.append("installed")
            self.kill("installed")
        m.setattr(updater, "_install_targets", installing)

    # time
    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        """Move the clock and do what falls due. Raises Killed if launchd ended the runner meanwhile."""
        self.now += seconds
        for due in sorted((a for a in self.at if a[0] <= self.now), key=lambda a: a[0]):
            self.at.remove(due)
            due[1]()
        for asked, task in self.tasks:
            if self.now - asked > 300:
                self.cancel(task)       # hub.call's time is over: it forgets the request
        if self.when_first_is_over is not None and self.is_over(self.tasks[0][1]):
            then, self.when_first_is_over = self.when_first_is_over, None
            then()
        for helper in [h for h in self.helpers if h[0] <= self.now]:
            self.helpers.remove(helper)
            self.run_helper(*helper[1:])
        if self.dead:
            raise Killed

    def kill(self, point: str) -> None:
        if self.kill_at == point:
            self.kill_at = ""
            raise Killed

    # the runner process
    def start(self) -> None:
        executor = harness_runner.Executor(workspaces=self.tmp_path / "ws", repo_roots=[self.tmp_path], profile=None,
                                           home=self.home, min_free_gb=0, server=SERVER)
        client = harness_runner.Client if self.runner_class is harness_runner.Runner else old_mac_runner.OldClient
        self.runner, self.dead = self.runner_class(client(SERVER, "mac", TOKEN), executor), False

    def run(self, seconds: float) -> None:
        """The Mac for this long: launchd starts the runner again whenever it has ended."""
        self.end = self.now + seconds
        while self.now < self.end:
            if self.runner is None:
                assert self.loaded is not None, "launchd has no job"
                self.start()
            self.runner.stopping.clear()
            try:
                self.runner.loop()
            except Killed:
                self.runner = None

    def run_until_quiet(self) -> None:
        """Until nothing is left to happen and nothing has happened for 200 s, longer than any wait of the runner."""
        for _ in range(20):
            before, idle = list(self.events), self.is_idle()
            self.run(200)
            if idle and self.is_idle() and self.events == before:
                return
        raise AssertionError(f"never quiet: {self.events}")

    def is_idle(self) -> bool:
        return (not (self.at or self.helpers or self.when_first_is_over)
                and all(self.is_over(task) for _, task in self.tasks))

    # the Server
    def urlopen(self, request, timeout):
        path = request.full_url.removeprefix(SERVER)
        body = json.loads(request.data)
        is_poll = path.endswith("/poll")
        if is_poll and self.now >= self.end:
            self.runner.stopping.set()
            raise ConnectionError("the test ends here")
        ours = body.get("id") in self.update_ids
        if ours:
            self.kill("posting")
            self.on_result(body)
        r = self.client.post(path, content=request.data, headers=dict(request.header_items()))
        if ours and r.status_code == 200:
            self.events.append("delivered")
        if r.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, r.status_code, r.text, Message(), None)
        if ours:
            self.after_result(body)
            self.kill("posted")
        if is_poll:
            requests = r.json()["requests"]
            self.update_ids.update(q["id"] for q in requests if q["op"] == "update_client")
            self.messages.append((body["info"]["last_update"] or {}).get("message", ""))
            if not requests:
                self.advance(25)    # a poll without work is held this long
        return nullcontext(SimpleNamespace(read=lambda: r.content))

    def ask(self, op: str = "update_client", params: dict | None = None) -> asyncio.Task:
        async def queue():
            task = asyncio.create_task(self.hub.call("mac", op, params or {}, timeout=10**6))
            await asyncio.sleep(0)
            return task
        task = self.client.portal.call(queue)
        self.tasks.append((self.now, task))
        return task

    def is_over(self, task) -> bool:
        async def settled():
            for _ in range(5):
                await asyncio.sleep(0)      # let hub.call take a result the route has just set
            return task.done()
        return self.client.portal.call(settled)

    def cancel(self, task) -> None:
        async def cancelled():
            task.cancel()
            await asyncio.wait({task})
        self.client.portal.call(cancelled)

    def outcome(self, task) -> dict | str:
        async def result():
            try:
                return await asyncio.wait_for(asyncio.shield(task), 10)
            except (RunnerError, asyncio.CancelledError) as e:
                return str(e) or "given up"
        return self.client.portal.call(result)

    def give_up(self) -> None:
        for _, task in self.tasks:
            self.cancel(task)

    def restart_server(self) -> None:
        """A new Server process knows no request; whoever waited for one is gone."""
        self.give_up()
        self.hub.state["mac"] = service.RunnerState("mac")

    def refuse_for(self, seconds: float, then=lambda: None) -> None:
        """The runner's token is wrong for this long: its results and polls are refused."""
        self.token_file.write_text("another-token", encoding="utf-8")

        def right_again():
            self.token_file.write_text(TOKEN, encoding="utf-8")
            then()
        self.at.append((self.now + seconds, right_again))

    # launchd
    def launchctl(self, args, **_kwargs):
        command, code, out = args[1], 0, ""
        self.asked_launchd.append(command)
        if command == "bootout" and self.stuck_bootouts:
            self.stuck_bootouts -= 1
        elif command == "bootout":
            self.loaded, self.dead = None, True
        elif command == "kickstart" and self.fail_kickstart:
            self.fail_kickstart -= 1
            raise subprocess.CalledProcessError(3, args)
        elif command == "kickstart":
            assert self.loaded is not None
            self.dead = True
            self.events.append("restarted")
        elif command == "bootstrap":
            if self.fail_bootstrap:
                self.fail_bootstrap -= 1
                raise subprocess.CalledProcessError(5, args)
            self.loaded = Path(args[3]).read_text(encoding="utf-8")
            self.events.append("reloaded")
        elif command == "print":
            code, out = (0, self.loaded) if self.loaded is not None else (113, "")
        return subprocess.CompletedProcess(args, code, stdout=out)

    def start_helper(self, args, env, **_kwargs):
        self.helpers.append((self.now + self.helper_delay, args[2], env))
        self.kill("scheduled")

    def run_helper(self, code: str, env: dict) -> None:
        with self.monkeypatch.context() as m:
            for name in ("HARNESS_LAUNCHD_HANDOFF", "HARNESS_LAUNCHD_APP"):
                m.setitem(os.environ, name, env[name])
            m.setattr(sys, "path", list(sys.path))
            exec(code, {})  # noqa: S102 - the helper's own code, as `python -c` runs it

    # `harness update` in a terminal on the Mac
    def update_in_terminal(self) -> None:
        updater.apply_update(SERVER, self.base, home=self.home)

    # what is left
    @property
    def owed(self) -> Path:
        return self.base / "runner" / OWED

    @property
    def handoffs(self) -> list[str]:
        return [e for e in self.events if e in ("restarted", "reloaded")]

    def last_update(self) -> dict:
        return json.loads((self.base / "runner/last-update.json").read_text(encoding="utf-8"))
