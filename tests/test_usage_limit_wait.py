"""How long a hosted session waits once its CLI reports a usage limit, and how often it starts the CLI again.

The CLIs here are stand-ins that say made-up records; nothing reaches a provider. Most tests run one report through the
backend's translator and the Runner's applier with a clock of their own (`Clock`), and read when the session goes on
from its `limit_waiting` event. The ones at the end run a stand-in process through the whole run."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from harness import hosted_runs
from harness.backends.claude import ClaudeSession, ClaudeTranslator
from harness.backends.codex import CodexSession, CodexTranslator
from harness.backends.cursor import CursorTranslator
from harness.config import BackendConfig
from harness.hosted_runs import CliLimitError
from harness.manager import Manager
from test_daemon import events, make_cfg, wait_status
from waits import scaled

MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0
NOW = 2_000_000_000.0
FLOOR = 5 * MINUTE           # the wait when the CLI names no time, or one that has passed
NO_TIME = object()
TRANSLATORS = {"codex": CodexTranslator, "claude": ClaudeTranslator, "cursor": CursorTranslator}


class Clock:
    """Stands in for the `time` module of harness/hosted_runs.py."""

    def __init__(self, now: float = NOW):
        self.now = now

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


class SteppedClock:
    """The real clock, and a wall clock that somebody can set to another time (`step`) or stop (`stopped`, its time)."""

    def __init__(self, stopped: float | None = None):
        self.step, self.stopped = 0.0, stopped

    def time(self) -> float:
        return (time.time() if self.stopped is None else self.stopped) + self.step

    def monotonic(self) -> float:
        return time.monotonic()


class Cli:
    """What `Runner._apply` needs of a transport here."""
    backend_session_id = ""


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(hosted_runs, "time", clock)
    return clock


@pytest.fixture
def manager(tmp_path):
    m = hosted_manager(tmp_path)
    m._spawn = lambda *_args, **_kwargs: None   # no run starts: each test applies its records itself
    yield m
    m.db.close()


def hosted_manager(tmp_path) -> Manager:
    cfg = make_cfg(tmp_path)
    for name in TRANSLATORS:
        cfg.backends[name] = BackendConfig(enabled=True, model="stand-in", max_sessions=2)
    return Manager(cfg)


def wait_after(m: Manager, clock: Clock, backend: str, *records: dict, sid: str = "") -> float:
    """The seconds a session waits once its CLI has said `records`."""
    sid = sid or m.create("go on", backend=backend)["id"]
    translator = TRANSLATORS[backend]()

    async def body():
        for record in records:
            for event in translator.translate(record):
                try:
                    await m.runner._apply(sid, Cli(), event)
                except CliLimitError as limit:
                    await m.runner._cli_limit_reached(sid, backend, limit, use_api_key=False)
                    return
        raise AssertionError("no limit was reached")
    asyncio.run(body())
    s = m.db.sessions.get_session(sid)
    assert s["status"] == "waiting_limit"
    said = events(m, sid, "limit_waiting")[-1]["resets_at"]
    assert said == s["run"]["limit_resets_at"]      # what the person is told is when the session goes on
    return said - clock.now


# --- Codex: two windows, the latest full one counts ---------------------------------------------------------------------

def window(minutes: int | None, percent: float, resets_in: object) -> dict:
    out: dict = {"usedPercent": percent, "windowDurationMins": minutes, "resetsAt": None}
    if resets_in is not NO_TIME:
        out["resetsAt"] = NOW + resets_in if isinstance(resets_in, float) else resets_in
    return out


def codex(primary: dict | None, secondary: dict | None = None, reached: str | None = "rate_limit_reached",
          **more) -> dict:
    return {"method": "account/rateLimits/updated", "params": {"rateLimits": {
        "limitId": "codex", "primary": primary, "secondary": secondary, "credits": None, "planType": "plus",
        "rateLimitReachedType": reached, **more}}}


def codex_failed(message: str = "You've hit your usage limit. Try again later.") -> dict:
    return {"method": "turn/completed", "params": {"turn": {
        "id": "turn-1", "items": [], "status": "failed",
        "error": {"message": message, "codexErrorInfo": "usageLimitExceeded"}}}}


@pytest.mark.parametrize("primary, secondary, seconds", [
    (window(300, 100, 30 * MINUTE), window(10080, 40, 4 * DAY), 30 * MINUTE),
    (window(300, 40, 30 * MINUTE), window(10080, 100, 4 * DAY), 4 * DAY),
    (window(300, 100, 30 * MINUTE), window(10080, 100, 4 * DAY), 4 * DAY),
    (window(300, 100, 3 * HOUR), window(10080, 100, 10 * MINUTE), 3 * HOUR),     # the later one, not the longer one
    (window(10080, 100, 4 * DAY), None, 4 * DAY),
    (window(300, 103, 30 * MINUTE), window(10080, 40, 4 * DAY), 30 * MINUTE),
    (window(300, 100, NO_TIME), window(10080, 100, 4 * DAY), 4 * DAY),           # the one that names a time
    (window(300, 100, NO_TIME), window(10080, 40, 4 * DAY), FLOOR),              # the full one names none
], ids=["five-hours", "week", "both-week-later", "both-five-hours-later", "week-only", "over-100", "one-without-a-time",
        "full-one-without-a-time"])
def test_codex_waits_for_the_window_that_is_full(manager, clock, primary, secondary, seconds):
    assert wait_after(manager, clock, "codex", codex(primary, secondary)) == seconds


def test_codex_still_shows_the_longest_window_as_its_usage(manager, clock):
    record = codex(window(300, 100, 30 * MINUTE), window(10080, 40, 4 * DAY))
    sid = manager.create("go on", backend="codex")["id"]
    wait_after(manager, clock, "codex", record, sid=sid)
    shown = events(manager, sid, "rate_limit")[-1]
    assert shown == {**record["params"]["rateLimits"], "status": "rejected", "rateLimitType": "seven_day",
                     "utilization": 0.4, "resetsAt": NOW + 4 * DAY,
                     "unifiedWindows": {"five_hour": {"utilization": 1.0, "resetsAt": NOW + 30 * MINUTE},
                                        "seven_day": {"utilization": 0.4, "resetsAt": NOW + 4 * DAY}}}
    assert manager.db.sessions.get_session(sid)["run"]["rate_limits"] == shown


@pytest.mark.parametrize("record, seconds", [
    (codex(window(300, 99, 30 * MINUTE), window(10080, 40, 4 * DAY)), 30 * MINUTE),
    (codex(window(300, 10, 3 * HOUR), window(10080, 40, 4 * DAY)), HOUR),
    (codex(window(10080, 40, 4 * DAY), reached="workspace_member_credits_depleted"), HOUR),
    (codex(None), FLOOR),
], ids=["soonest-reset", "an-hour-at-most", "credits", "no-window"])
def test_codex_at_a_limit_with_no_full_window_looks_again_at_the_soonest_reset_within_an_hour(manager, clock, record,
                                                                                               seconds):
    assert wait_after(manager, clock, "codex", record) == seconds


@pytest.mark.parametrize("more, seconds", [
    ({"individualLimit": {"limit": "20", "used": "20", "remainingPercent": 0, "resetsAt": NOW + 2 * DAY}}, 2 * DAY),
    ({"spendControlReached": True,
      "individualLimit": {"limit": "20", "used": "19", "remainingPercent": 5, "resetsAt": NOW + 2 * DAY}}, 2 * DAY),
    ({"individualLimit": {"limit": "20", "used": "5", "remainingPercent": 75, "resetsAt": NOW + 2 * DAY}}, 30 * MINUTE),
], ids=["nothing-left", "spend-control", "some-left"])
def test_codex_counts_a_spending_limit_as_a_window(manager, clock, more, seconds):
    record = codex(window(300, 100, 30 * MINUTE), window(10080, 40, 4 * DAY), "workspace_member_usage_limit_reached", **more)
    assert wait_after(manager, clock, "codex", record) == seconds


@pytest.mark.parametrize("five_hours, more, seconds", [
    (100, {}, 30 * MINUTE), (100, {"spendControlReached": True}, 2 * DAY), (40, {}, 2 * DAY),
], ids=["the-window", "spend-control-too", "only-the-spending-limit"])
def test_codex_says_by_the_type_that_a_window_is_reached_and_not_the_spending_limit(manager, clock, five_hours, more,
                                                                                    seconds):
    spent = {"limit": "20", "used": "20", "remainingPercent": 0, "resetsAt": NOW + 2 * DAY}
    record = codex(window(300, five_hours, 30 * MINUTE), window(10080, 40, 4 * DAY), individualLimit=spent, **more)
    assert wait_after(manager, clock, "codex", record) == seconds


def test_a_codex_turn_that_fails_on_a_limit_waits_for_the_full_window_of_the_last_report(manager, clock):
    report = codex(window(300, 100, 30 * MINUTE), window(10080, 40, 4 * DAY), reached=None)
    assert wait_after(manager, clock, "codex", report, codex_failed()) == 30 * MINUTE
    assert wait_after(manager, clock, "codex", codex_failed()) == FLOOR     # no report from this CLI


def test_the_configured_stop_still_waits_for_the_window_it_goes_by(manager, clock):
    manager.cfg.backends["codex"].stop_at_utilization = 0.9
    report = codex(window(300, 10, 30 * MINUTE), window(10080, 95, 4 * DAY), reached=None)
    assert wait_after(manager, clock, "codex", report) == 4 * DAY


# --- Claude Code and Cursor -----------------------------------------------------------------------------------------------

def claude(status: str, type_: str, used: float, resets_in: object, **windows: tuple[float, float]) -> dict:
    info: dict = {"status": status, "rateLimitType": type_, "utilization": used, "isUsingOverage": False}
    if resets_in is not NO_TIME:
        info["resetsAt"] = NOW + resets_in if isinstance(resets_in, float) else resets_in
    if windows:
        info["unifiedWindows"] = {name: {"utilization": share, "resetsAt": NOW + reset}
                                  for name, (share, reset) in windows.items()}
    return {"type": "rate_limit_event", "rate_limit_info": info}


CLAUDE_FAILED = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1,
                 "result": "API Error: 429 This request would exceed the rate limit for your organization."}


@pytest.mark.parametrize("record, seconds", [
    (claude("rejected", "five_hour", 1.0, 30 * MINUTE), 30 * MINUTE),
    (claude("rejected", "five_hour", 1.0, 30 * MINUTE, five_hour=(1.0, 30 * MINUTE), seven_day=(0.4, 4 * DAY)),
     30 * MINUTE),
    (claude("rejected", "five_hour", 1.0, 30 * MINUTE, five_hour=(1.0, 30 * MINUTE), seven_day=(1.0, 4 * DAY)), 4 * DAY),
    (claude("rejected", "seven_day", 0.4, 4 * DAY, five_hour=(1.0, 30 * MINUTE), seven_day=(0.4, 4 * DAY)), 30 * MINUTE),
    (claude("rejected", "seven_day_opus", 1.0, 4 * DAY, five_hour=(0.2, 30 * MINUTE), seven_day=(0.6, 3 * DAY)), 4 * DAY),
    (claude("rejected", "five_hour", 1.0, NO_TIME, five_hour=(1.0, 30 * MINUTE)), 30 * MINUTE),
    (claude("rejected", "five_hour", 0.99, NO_TIME, five_hour=(0.99, 30 * MINUTE), seven_day=(0.4, 4 * DAY)),
     30 * MINUTE),
], ids=["named", "week-not-full", "both-full", "named-one-not-full", "a-window-of-its-own", "time-only-in-the-list",
        "time-only-in-the-list-and-rounded-down"])
def test_claude_waits_for_the_window_that_is_full(manager, clock, record, seconds):
    assert wait_after(manager, clock, "claude", record) == seconds


def test_a_claude_turn_that_fails_on_a_limit_does_not_wait_for_a_window_that_has_room(manager, clock):
    report = claude("allowed_warning", "seven_day", 0.81, 4 * DAY, five_hour=(0.12, HOUR), seven_day=(0.81, 4 * DAY))
    assert wait_after(manager, clock, "claude", report, CLAUDE_FAILED) == FLOOR
    full = claude("allowed", "seven_day", 0.81, 4 * DAY, five_hour=(1.0, HOUR), seven_day=(0.81, 4 * DAY))
    assert wait_after(manager, clock, "claude", full, CLAUDE_FAILED) == HOUR


def test_a_turn_that_fails_on_a_limit_does_not_go_by_an_earlier_runs_report(manager, clock):
    sid = manager.create("go on", backend="claude")["id"]
    manager.db.sessions.patch_run(sid, rate_limits={"status": "allowed", "utilization": 0.3, "resetsAt": NOW + 4 * DAY})
    assert wait_after(manager, clock, "claude", CLAUDE_FAILED, sid=sid) == FLOOR


def test_cursor_names_no_time(manager, clock):
    said = {"type": "result", "subtype": "error", "is_error": True, "result": "You've hit your usage limit."}
    assert wait_after(manager, clock, "cursor", said) == FLOOR


# --- a time that can't be right -------------------------------------------------------------------------------------------

BAD_TIMES = [-10.0, -3 * DAY, 0.0, NO_TIME, 0]
BAD_IDS = ["just-passed", "long-passed", "now", "missing", "zero"]


@pytest.mark.parametrize("named", BAD_TIMES, ids=BAD_IDS)
def test_a_time_that_has_passed_or_is_none_leads_to_the_shortest_wait(manager, clock, named):
    assert wait_after(manager, clock, "claude", claude("rejected", "five_hour", 1.0, named)) == FLOOR


@pytest.mark.parametrize("value", [True, "soon", float("nan"), float("inf"), -5, {"at": 1}],
                         ids=["true", "text", "nan", "infinite", "negative", "object"])
def test_a_time_that_is_no_time_counts_as_none(value):
    report, = ClaudeTranslator().translate(claude("rejected", "five_hour", 1.0, value))
    assert report.limit_reached and report.resets_at == 0


@pytest.mark.parametrize("named", BAD_TIMES, ids=BAD_IDS)
def test_codex_naming_a_time_that_has_passed_or_none_leads_to_the_shortest_wait(manager, clock, named):
    assert wait_after(manager, clock, "codex", codex(window(300, 100, named), window(10080, 40, 4 * DAY))) == FLOOR


@pytest.mark.parametrize("backend, record, longest", [
    ("codex", codex(window(300, 100, 3 * DAY)), 5 * HOUR),
    ("codex", codex(window(10080, 100, 30 * DAY)), 7 * DAY),
    ("codex", codex(window(300, 100, NOW * 1000)), 5 * HOUR),                    # milliseconds
    ("codex", codex(window(None, 100, 300 * DAY)), 7 * DAY),
    ("claude", claude("rejected", "five_hour", 1.0, 3 * DAY), 5 * HOUR),
    ("claude", claude("rejected", "seven_day_sonnet", 1.0, 30 * DAY), 7 * DAY),
    ("claude", claude("rejected", "a_new_window", 1.0, 300 * DAY), 7 * DAY),
], ids=["codex-five-hours", "codex-week", "codex-milliseconds", "codex-unknown-length", "claude-five-hours",
        "claude-week", "claude-unknown-window"])
def test_a_wait_is_never_longer_than_the_full_window(manager, clock, backend, record, longest):
    """A window ends at most its own length from now: a later time means that one of the two clocks is off."""
    assert wait_after(manager, clock, backend, record) == longest


@pytest.mark.parametrize("backend", ["codex", "claude"])
@pytest.mark.parametrize("named", [-10.0, 0.0, 1.0, NO_TIME], ids=["passed", "now", "in-a-second", "missing"])
def test_a_limit_that_keeps_coming_back_starts_the_cli_at_most_13_times_an_hour(manager, clock, backend, named):
    sid = manager.create("go on", backend=backend)["id"]
    starts = [clock.now]
    while clock.now < NOW + 3 * HOUR:
        resets_in = named if named is NO_TIME else clock.now - NOW + named
        record = (codex(window(300, 100, resets_in)) if backend == "codex"
                  else claude("rejected", "five_hour", 1.0, resets_in))
        clock.now += wait_after(manager, clock, backend, record, sid=sid)
        starts.append(clock.now)
        assert len(starts) <= 50, "the CLI starts again and again"
    assert max(sum(at <= other < at + HOUR for other in starts) for at in starts) <= 13


def test_a_near_time_is_kept_exactly_the_first_time(manager, clock):
    sid = manager.create("go on", backend="codex")["id"]
    assert wait_after(manager, clock, "codex", codex(window(300, 100, 20.0)), sid=sid) == 20
    clock.now += 20
    assert wait_after(manager, clock, "codex", codex(window(300, 100, 40.0)), sid=sid) == FLOOR    # named 20 s from now
    clock.now += 2 * HOUR
    near = codex(window(300, 100, clock.now - NOW + 20))
    assert wait_after(manager, clock, "codex", near, sid=sid) == 20


def test_an_earlier_wait_kept_from_a_wrong_clock_does_not_hold_the_next_one(manager, clock):
    """The clock was days ahead at the last stop and is right again."""
    sid = manager.create("go on", backend="codex")["id"]
    manager.db.sessions.patch_run(sid, limit_resets_at=NOW + 3 * DAY)
    assert wait_after(manager, clock, "codex", codex(window(300, 100, -10.0)), sid=sid) == FLOOR


# --- whole runs of a stand-in process ---------------------------------------------------------------------------------------

FAKE_CLI = r'''import json
import pathlib
import sys
import time

kind, folder = sys.argv[1], pathlib.Path(sys.argv[2])
starts = folder / "starts"
with starts.open("a", encoding="utf-8") as f:
    f.write(f"{time.time()}\n")
plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
count = len(starts.read_text(encoding="utf-8").splitlines())

def read():
    line = sys.stdin.readline()
    if not line:
        raise SystemExit(0)
    return json.loads(line)

def send(item):
    print(json.dumps(item), flush=True)

if kind == "codex":
    send({"id": read()["id"], "result": {}})
    read()
    send({"id": read()["id"], "result": {"thread": {"id": "thread-1"}}})
    send({"id": read()["id"], "result": {"turn": {"id": "turn-1"}}})
else:
    read()
    send({"type": "control_response", "response": {"subtype": "success", "request_id": "init-1", "response": {}}})
    read()
for item in plan[min(count, len(plan)) - 1]:
    send(item)
sys.stdin.read()
'''
ANSWERS = {
    "codex": [{"method": "item/completed", "params": {"item": {"id": "m1", "type": "agentMessage", "text": "went on"}}},
              {"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed", "items": []}}}],
    "claude": [{"type": "result", "subtype": "success", "result": "went on", "num_turns": 1, "usage": {}}],
}


class Run:
    """A Manager whose hosted CLI says `plan[n]` at its n-th start, and the last entry from then on."""

    def __init__(self, tmp_path, backend: str, plan: list[list[dict]]):
        self.folder, self.backend = tmp_path / "cli", backend
        self.folder.mkdir()
        (self.folder / "cli.py").write_text(FAKE_CLI, encoding="utf-8")
        (self.folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        self.tmp_path = tmp_path
        self.m = self.manager()

    def manager(self) -> Manager:
        m = hosted_manager(self.tmp_path)
        command = [sys.executable, "-u", str(self.folder / "cli.py"), self.backend, str(self.folder)]
        m.runner.codex_factory = lambda **kw: CodexSession(**kw, command=command)
        m.runner.cli_factory = lambda **kw: ClaudeSession(**kw, command=command)
        return m

    def starts(self) -> int:
        file = self.folder / "starts"
        return len(file.read_text(encoding="utf-8").splitlines()) if file.exists() else 0


def in_seconds(seconds: float) -> float:
    """A reset time for the builders above, which count from NOW."""
    return time.time() - NOW + seconds


def test_a_codex_session_goes_on_when_its_five_hours_are_over(tmp_path, monkeypatch):
    clock = SteppedClock()
    monkeypatch.setattr(hosted_runs, "time", clock)
    monkeypatch.setattr(hosted_runs, "LIMIT_LOOK_SECONDS", 0.2, raising=False)
    resets_in = in_seconds(HOUR)

    async def body():
        run = Run(tmp_path, "codex", [
            [codex(window(300, 100, resets_in), window(10080, 40, in_seconds(4 * DAY)))], ANSWERS["codex"]])
        await run.m.start()
        sid = run.m.create("go on", backend="codex")["id"]
        s = await wait_status(run.m, sid, "waiting_limit")
        assert (s["run"]["limit_resets_at"], run.starts()) == (NOW + resets_in, 1)
        clock.step = HOUR               # the five hours are over, the week isn't
        s = await wait_status(run.m, sid, "done", "failed", timeout=12)
        assert (s["status"], s["answer"], run.starts()) == ("done", "went on", 2)
        await run.m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("backend, record", [
    ("codex", codex(window(300, 100, -HOUR))), ("claude", claude("rejected", "five_hour", 1.0, -HOUR))],
    ids=["codex", "claude"])
def test_a_reset_time_that_has_passed_does_not_start_the_cli_again_and_again(tmp_path, monkeypatch, backend, record):
    monkeypatch.setattr(hosted_runs, "LIMIT_RETRY_SECONDS", 2.0, raising=False)
    passed = json.loads(json.dumps(record).replace(str(NOW - HOUR), str(time.time() - HOUR)))

    async def body():
        run = Run(tmp_path, backend, [[passed]])
        await run.m.start()
        sid = run.m.create("go on", backend=backend)["id"]
        await wait_status(run.m, sid, "waiting_limit")
        began = time.monotonic()
        await asyncio.sleep(5)
        allowed = 2 + (time.monotonic() - began) / 2
        assert 2 <= run.starts() <= allowed
        await run.m.cancel(sid)
        await run.m.stop()
    asyncio.run(body())


def waiting_an_hour(tmp_path) -> Run:
    return Run(tmp_path, "codex", [[codex(window(300, 100, in_seconds(HOUR)))], ANSWERS["codex"]])


def test_a_cancel_ends_the_wait(tmp_path):
    async def body():
        run = waiting_an_hour(tmp_path)
        await run.m.start()
        sid = run.m.create("go on", backend="codex")["id"]
        await wait_status(run.m, sid, "waiting_limit")
        await asyncio.wait_for(run.m.cancel(sid), scaled(10))
        await wait_status(run.m, sid, "cancelled", timeout=10)
        assert run.starts() == 1
        await run.m.stop()
    asyncio.run(body())


def test_a_restart_keeps_the_wait(tmp_path):
    async def body():
        run = waiting_an_hour(tmp_path)
        await run.m.start()
        sid = run.m.create("go on", backend="codex")["id"]
        until = (await wait_status(run.m, sid, "waiting_limit"))["run"]["limit_resets_at"]
        await run.m.stop()
        again = run.manager()
        await again.start()
        await asyncio.sleep(0.5)
        s = again.db.sessions.get_session(sid)
        assert (s["status"], s["run"]["limit_resets_at"], run.starts()) == ("waiting_limit", until, 1)
        await again.cancel(sid)
        await again.stop()
    asyncio.run(body())


@pytest.mark.parametrize("kept", ["by-this-version", "without-its-length"])
def test_a_clock_that_is_put_right_over_a_restart_does_not_make_the_wait_longer(tmp_path, monkeypatch, kept):
    """The clock was three days ahead when the session began to wait, and is right when the Server starts again."""
    clock = SteppedClock()
    clock.step = 3 * DAY
    monkeypatch.setattr(hosted_runs, "time", clock)
    monkeypatch.setattr(hosted_runs, "LIMIT_RETRY_SECONDS", 3.0, raising=False)

    async def body():
        run = Run(tmp_path, "codex", [[codex(window(300, 100, in_seconds(-HOUR)))], ANSWERS["codex"]])
        await run.m.start()
        sid = run.m.create("go on", backend="codex")["id"]
        s = await wait_status(run.m, sid, "waiting_limit")
        assert s["run"]["limit_resets_at"] > time.time() + 2 * DAY
        await run.m.stop()
        clock.step = 0.0
        again = run.manager()
        if kept == "without-its-length":
            monkeypatch.setattr(hosted_runs, "LONGEST_LIMIT_SECONDS", 2.0, raising=False)
            known = ("limit_resets_at", "holds_place", "run_id", "backend_session_id")
            again.db.sessions.update_session(sid, run={key: s["run"][key] for key in known if key in s["run"]})
        await again.start()
        s = await wait_status(again, sid, "done", "failed", timeout=12)
        assert (s["status"], run.starts()) == ("done", 2)
        await again.stop()
    asyncio.run(body())


@pytest.mark.parametrize("step", [2 * HOUR, -2 * HOUR], ids=["put-forward", "put-back"])
def test_a_clock_that_is_put_right_during_the_wait_does_not_make_it_longer(tmp_path, monkeypatch, step):
    """Put forward past the reset, the session goes on at the next look. Put back, it goes on after the time it meant to
    wait, not two hours later. That clock stands still, so the reset is as far away when the CLI names it, however long
    the CLI takes to start."""
    clock = SteppedClock(stopped=None if step > 0 else time.time())
    monkeypatch.setattr(hosted_runs, "time", clock)
    monkeypatch.setattr(hosted_runs, "LIMIT_LOOK_SECONDS", 0.2, raising=False)
    wait = HOUR if step > 0 else 2.0
    resets_in = clock.time() - NOW + wait

    async def body():
        run = Run(tmp_path, "codex", [[codex(window(300, 100, resets_in))], ANSWERS["codex"]])
        await run.m.start()
        sid = run.m.create("go on", backend="codex")["id"]
        s = await wait_status(run.m, sid, "waiting_limit")
        assert s["run"]["limit_resets_at"] == NOW + resets_in
        await asyncio.sleep(0.5)        # the wait has begun
        clock.step = step
        s = await wait_status(run.m, sid, "done", "failed", timeout=12)
        assert (s["status"], run.starts()) == ("done", 2)
        await run.m.stop()
    asyncio.run(body())
