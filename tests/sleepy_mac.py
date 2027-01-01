"""A made-up Mac that falls asleep at a chosen moment.

The real loop of the Mac's runner and its real Executor, joined to the hub without a network. So a request that comes
again under the same id is treated as on a Mac: one still at work is left alone, and one that is over is answered from
the runner's memory. Asleep, all its threads stand still where they are, and the Server hears nothing."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

from waits import scaled

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402


class SleepyMac:
    def __init__(self, hub, executor, name: str = "macbook"):
        self.hub, self.name, self.base = hub, name, "a made-up Mac"
        self.loop = asyncio.get_running_loop()
        self.done: list[tuple[str, str]] = []       # (op, request id) of what was really carried out
        self.fell_asleep = asyncio.Event()
        self._sleep_at: tuple[str, str] | None = None
        self._awake, self._go_on = threading.Event(), threading.Event()
        self._awake.set()
        self._go_on.set()
        self._held_op = ""
        self._handle, executor.handle = executor.handle, self._work
        self.runner = harness_runner.Runner(self, executor)
        self.runner.keep_awake = lambda on: None
        self.thread = threading.Thread(target=self.runner.loop, daemon=True)

    def start(self) -> SleepyMac:
        self.thread.start()
        return self

    async def stop(self) -> None:
        self.runner.stopping.set()
        self.wake()
        self.go_on()
        await asyncio.to_thread(self.thread.join, scaled(10))

    def ops(self, *of: str) -> list[str]:
        return [op for op, _ in self.done if op in of]

    # sleep
    def sleep_at(self, op: str, when: str = "before") -> None:
        """Fall asleep once, at the next `op`: `before` its work, `after` it with the answer not sent yet, or `unheard`,
        when the Server has sent it over a connection that is dead by then."""
        self.fell_asleep.clear()
        self._sleep_at = (op, when)

    def wake(self) -> None:
        self._awake.set()

    def forget(self) -> None:
        """As after many more requests, or a restart of the runner."""
        self.runner.results.clear()

    def _stand_still(self) -> None:
        self._awake.wait()

    def nap(self) -> None:
        """Fall asleep now."""
        self._awake.clear()

    def _maybe_sleep(self, op: str, when: str) -> None:
        if self._sleep_at == (op, when):
            self._sleep_at = None
            self._awake.clear()
            self.loop.call_soon_threadsafe(self.fell_asleep.set)
        self._stand_still()

    # a long request on a Mac that is awake
    def hold(self, op: str) -> None:
        self._held_op = op
        self._go_on.clear()

    def go_on(self) -> None:
        self._go_on.set()

    def _work(self, rid: str, op: str, params: dict):
        self._maybe_sleep(op, "before")
        self.done.append((op, rid))
        if op == self._held_op:
            self._go_on.wait()
        value = self._handle(rid, op, params)
        self._maybe_sleep(op, "after")
        return value

    # what the runner takes for its connection
    def post(self, path: str, body: dict, timeout: float) -> dict:
        self._stand_still()
        try:
            answer = asyncio.run_coroutine_threadsafe(self._answer(path, json.loads(json.dumps(body))), self.loop)
            sent = json.loads(json.dumps(answer.result(timeout)))
        except RuntimeError as e:       # the test's loop is closed
            raise OSError(str(e)) from e
        for request in sent.get("requests", []):
            if self._sleep_at == (request["op"], "unheard"):
                self._maybe_sleep(request["op"], "unheard")
                raise OSError("the connection is gone")
        self._stand_still()
        return sent

    async def _answer(self, path: str, body: dict) -> dict:
        if path == "/poll":
            return await self.hub.poll(self.name, body["instance"], body["inflight"], body["info"])
        return {"accepted": self.hub.result(self.name, body["id"], body["ok"], body.get("value"), body.get("error", ""),
                                            body.get("kind", "internal"), body.get("shown", ""))}
