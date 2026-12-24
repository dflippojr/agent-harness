"""A Mac runner as installed before it knew of an owed hand-over, a result that is too large, or a 404 for a wrong token.

Installed runners keep talking to a newer Server until they are updated. `OldRunner` carries the methods of client 4.3
from before those changes, copied unchanged, over the current Executor, and `OldClient` its HTTP client.
`BeforeDelivery` is the 4.3 before that, which replaced itself even when the Server had refused its update result.
Tests drive them against the Server's answers.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402
from harness_runner import CLIENT_PROTOCOLS, POLL_TIMEOUT, VERSION, OpError  # noqa: E402

log = logging.getLogger("runner.old")


def schedule_launchd_handoff(*args, **kwargs):
    """What the test put in the runner's place for it."""
    return harness_runner.schedule_launchd_handoff(*args, **kwargs)


class OldClient(harness_runner.Client):
    def post(self, path: str, body: dict, timeout: float) -> dict:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self.token}",
            "X-Agent-Harness-Client": f"runner/{CLIENT_PROTOCOLS['runner']}",
            "User-Agent": f"agent-harness-runner/{VERSION}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


class OldRunner(harness_runner.Runner):
    def post_result(self, payload: dict) -> bool:
        """Post a result until the server takes it (True), refuses it, or the time for it is up (False)."""
        delay = 1.0
        deadline = time.monotonic() + 24 * 3600
        while not self.stopping.is_set() and time.monotonic() < deadline:
            try:
                self.client.post("/results", payload, timeout=120)
                return True
            except urllib.error.HTTPError as e:
                if e.code in (400, 404, 413, 422):
                    log.exception("result %s refused: HTTP %s", payload["id"], e.code)
                    return False
                log.warning("posting result %s failed: HTTP %s", payload["id"], e.code)
            except (OSError, ValueError) as e:
                log.warning("posting result %s failed: %s", payload["id"], e)
            time.sleep(delay)
            delay = min(30.0, delay * 2)
        return False

    def answer(self, op: str, payload: dict) -> None:
        """Post a request's result, new or remembered. An installed update replaces this process, once, and only after
        the server has its result: until then the server would report a restart instead of the update."""
        if not self.post_result(payload) or op != "update_client" or not payload["ok"]:
            return
        with self.lock:
            if payload["id"] in self.handed_off:
                return
            self.handed_off.add(payload["id"])
        value = payload.get("value") if isinstance(payload.get("value"), dict) else {}
        base = self.executor.home / ".agent-harness"
        plist = self.executor.home / "Library" / "LaunchAgents" / "dev.agent-harness.runner.plist"
        previous = base / "runner" / "previous-plist"
        schedule_launchd_handoff(
            plist,
            definition_changed=bool(value.get("plist_changed", True)),
            previous_plist=previous if previous.is_file() else None,
            base=base,
            python=sys.executable,
            app_dir=base / "runner" / "app",
        )

    def work(self, req: dict) -> None:
        rid, op, params = req["id"], req["op"], req.get("params") or {}
        started = time.monotonic()
        try:
            value = self.executor.handle(rid, op, params)
            payload = {"id": rid, "ok": True, "value": value}
        except OpError as e:
            payload = {"id": rid, "ok": False, "error": str(e), "kind": e.kind}
        except Exception as e:  # noqa: BLE001
            log.exception("request %s (%s) crashed", rid, op)
            payload = {"id": rid, "ok": False, "error": f"runner error: {type(e).__name__}: {e}", "kind": "internal"}
        log.info("%s %s %s in %.1fs", rid, op, "ok" if payload["ok"] else f"failed ({payload.get('kind')})",
                 time.monotonic() - started)
        with self.lock:
            self.results[rid] = payload
            while len(self.results) > 200:
                self.results.popitem(last=False)
        try:
            self.answer(op, payload)
        finally:
            with self.lock:
                self.inflight.pop(rid, None)

    def poll_once(self, delay: float) -> tuple[dict | None, float, float]:
        """One poll. Returns (response or None, seconds to sleep before the next poll, next backoff delay)."""
        try:
            resp = self.client.post("/poll", {"instance": self.instance, "inflight": self.inflight_ids(),
                                              "info": self.executor.info()}, timeout=POLL_TIMEOUT)
            return resp, 0.0, 1.0
        except urllib.error.HTTPError as e:
            log.warning("poll refused: HTTP %s%s", e.code, " (check the token)" if e.code == 401 else "")
            return None, 60 if e.code in (401, 404) else delay, min(30.0, delay * 2)
        except (OSError, ValueError) as e:  # offline, daemon restarting, just woke up
            log.info("poll failed: %s", e)
            return None, delay, min(30.0, delay * 2)

    def dispatch(self, req: dict) -> None:
        rid = req["id"]
        with self.lock:
            if rid in self.inflight:
                return
            cached = self.results.get(rid)
            if cached is None:
                self.inflight[rid] = req
        if cached is not None:
            threading.Thread(target=self.answer, args=(req["op"], cached), daemon=True).start()
        else:
            threading.Thread(target=self.work, args=(req,), name=f"req-{rid}", daemon=True).start()

    def loop(self) -> None:
        log.info("runner %s (instance %s) polling %s", VERSION, self.instance[:8], self.client.base)
        delay = 1.0
        while not self.stopping.is_set():
            resp, sleep_for, delay = self.poll_once(delay)
            if resp is None:
                time.sleep(sleep_for)
                continue
            self.keep_awake(bool(resp.get("keep_awake")))
            for req in resp.get("requests", []):
                self.dispatch(req)


class BeforeDelivery(OldRunner):
    def answer(self, op: str, payload: dict) -> None:
        delivered = self.post_result
        self.post_result = lambda sent: delivered(sent) or True  # the result was posted, whatever the answer
        try:
            super().answer(op, payload)
        finally:
            del self.post_result
