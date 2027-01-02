"""Long logs of a check are read in time in proportion to their length, and in a thread of their own."""
from __future__ import annotations

import asyncio
import gc
import random
import threading
import time

import pytest
from fastapi.testclient import TestClient

from harness import log_locations, verify
from harness.api import create_app
from harness.config import Project, VerifyCheck
from harness.fileops import CUT_MARK
from harness.llm import Completion
from harness.manager import Manager
from harness.verify import parse_generic, parse_pytest, run_verify

from loop_watch import assert_loop_free, heap_frozen, watching
from test_daemon import Script, call, events, make_cfg, wait_status
from waits import scaled

LONG = 2_400_000
SUMMARY = "=== short test summary info ===\n"


def lines(size: int, line) -> str:
    """`line(0)`, `line(1)` and so on, until they are `size` characters."""
    out: list[str] = []
    while size > 0:
        out.append(line(len(out)))
        size -= len(out[-1]) + 1
    return "\n".join(out) + "\n"


def halves(size: int, first, second) -> str:
    return lines(size // 2, first) + SUMMARY + lines(size // 2, second)


def every_length(size: int, line) -> str:
    """One line for each length of a name, 1 and up: about `size` characters of names."""
    return "\n".join(line("n" * n) for n in range(1, int((2 * size) ** 0.5))) + "\n"


# Logs by their size.
LOCATIONS_THAT_FIT_NONE = {
    "other tests of the file": lambda size: halves(size, lambda i: f"a.py:{i}: in other_{i}",
                                                   lambda i: f"FAILED a.py::test_{i} - assert 0"),
    "other files": lambda size: halves(size, lambda i: f"lib/m{i}.py:1: in g", lambda i: f"FAILED a{i}.py::t - x"),
    "short names": lambda size: halves(size, lambda i: f"a:1: in b{i:x}", lambda i: f"FAILED a::c{i:x}"),
}
UNREAD_NAMES = {
    "short lines": lambda size: every_length(size // 2, "_ ERROR collecting {} _".format) + SUMMARY + lines(
        size // 2, lambda i: f"ERROR m{i}"),
    "long lines": lambda size: every_length(size // 2, "_ ERROR collecting {} _".format) + SUMMARY + lines(
        size // 2, lambda i: f"ERROR {'n' * int(size ** 0.5)} {i}"),
    "lines of dashes": lambda size: every_length(size // 2, lambda n: f"_ ERROR collecting {n.replace('nnnn', 'n - ')}n _")
    + SUMMARY + lines(size // 2, lambda i: f"ERROR {'n - ' * int(size ** 0.5 / 4)}{i}"),
}
OTHERS = {
    "equal lines": lambda size: halves(size, lambda i: "a.py:1: in other", lambda i: "FAILED a.py::test_a - assert 0"),
    "each fits one": lambda size: halves(size, lambda i: f"tests/test_a.py:{i}: in test_{i}",
                                         lambda i: f"FAILED tests/test_a.py::test_{i} - assert 0"),
    "one letter": lambda size: every_length(size // 2, "a.py:1: in {}b".format) + SUMMARY + lines(
        size // 2, lambda i: f"FAILED a.py::{'n' * int(size ** 0.5)}{i}"),
    "a path in every path": lambda size: halves(size, lambda i: f"{'abcdefghij' * 9}/{i}:1: in g{i}",
                                                lambda i: f"FAILED {('abcdefghij' * 9)[i % 89:][:i % 83 + 1]}::t{i}"),
    "one long name": lambda size: f"a.py:1: in {'x' * (size // 2)}y\n{SUMMARY}FAILED a.py::{'x' * (size // 2)}\n",
    "one line": lambda size: "FAILED a.py::t[" + "x - " * (size // 4),
    "one line of locations": lambda size: "a:1" * (size // 3) + f"\n{SUMMARY}FAILED a.py::t\n",
    "empty lines": lambda size: "a:1:" + "\n" * size,
    "error lines": lambda size: lines(size, lambda i: f"error {i} pid {i} 0x{i:x} {i}.5s {i} ms"),
    "one error line": lambda size: "error " + "pid 12x 0x1g 1 m 1.2 " * (size // 21),
}


def read(reader, log: str) -> None:
    verify._dedup("tests", reader(log))


def seconds(reader, log: str) -> float:
    """The time of one reading. It is repeated for 0.2 s, since the clock of a thread moves in steps of 16 ms on Windows."""
    start, count = time.thread_time(), 0
    while (taken := time.thread_time() - start) < 0.2:
        read(reader, log)
        count += 1
    return taken / count


def assert_in_proportion(reader, log, long: int, parts: int, room: float = 3) -> None:
    """A log of `long` characters is read in at most `room` times the time that `parts` logs take which are as long
    together. The time is this thread's own, and the least of several counts, so that a busy computer doesn't decide.
    A garbage collection doesn't go through what earlier tests left."""
    whole, part = log(long), log(long // parts)
    at_once = one_by_one = float("inf")
    for _ in range(5):
        with heap_frozen():
            one_by_one, at_once = min(one_by_one, parts * seconds(reader, part)), min(at_once, seconds(reader, whole))
        if at_once < one_by_one * room:
            return
        if at_once > one_by_one * room * 3:      # no other run makes up for that
            break
    raise AssertionError(f"{long} characters took {at_once:.3f} s, and {parts} logs of a part of that {one_by_one:.3f} s")


@pytest.mark.parametrize("log", [*LOCATIONS_THAT_FIT_NONE.values(), *UNREAD_NAMES.values()],
                         ids=[*LOCATIONS_THAT_FIT_NONE, *UNREAD_NAMES])
def test_a_long_log_is_read_in_time_in_proportion_to_its_length(log):
    assert_in_proportion(parse_pytest, log, LONG, 40)


@pytest.mark.parametrize("log", OTHERS.values(), ids=OTHERS)
@pytest.mark.parametrize("reader", [parse_pytest, parse_generic])
def test_a_long_log_of_any_form_is_read_in_time_in_proportion_to_its_length(reader, log):
    assert_in_proportion(reader, log, LONG // 4, 20)


# the same failures, with the same lines, as from a look at every location
PATHS = ["a.py", "t/a.py", "t/test_a.py", "/w/t/a.py", "my t/a.py", "x y - z/test_b.py", "my t", "t", "a", "py", "s - t", "a -", "b.py"]
TESTS = ["test_a", "test_ab", "a", "test", "T::test_a", "test_a[a b]", "test_a[a::b - c]", "test_[x]", "b", "", "é", "test_a[1]"]


def first_fit(found: dict, log: str) -> int | None:
    """The line of the first location that fits a failure: its path and its test are each in the other's, one way round."""
    path = found["file"]
    names, bracket, parameters = found["nodeid"][len(path):].partition("[")
    test = names.rpartition("::")[2] + bracket + parameters
    for other, line, where in verify.PYTEST_LOCATION.findall(log):
        if (path in other or other in path) and (not test or test in where or where in test):
            return int(line)
    return None


def random_log(rng: random.Random) -> str:
    paths, tests = rng.sample(PATHS, rng.randint(1, 6)), rng.sample(TESTS, rng.randint(1, 7))
    out = [f"_ ERROR collecting {rng.choice(paths)} _" for _ in range(rng.randint(0, 3))]
    for n in range(rng.randint(0, 25)):
        name = rng.choice(tests).split("[")[0].split("::")[-1] or "<module>"
        out.append(f"{rng.choice(paths)}:{n}: in {name}")
    rng.shuffle(out)
    if rng.random() < 0.8:
        out.append(SUMMARY.strip())
    for _ in range(rng.randint(1, 15)):
        word, path, test = rng.choice(["FAILED", "ERROR"]), rng.choice(paths), rng.choice([*tests, None])
        out.append(f"{word} {path}" + ("" if test is None else f"::{test}") + rng.choice(["", " - assert 0", " - x - y"]))
    if rng.random() < 0.3:
        out.insert(rng.randrange(len(out)), CUT_MARK)
    return "\n".join(out) + rng.choice(["", "\n3 failed in 0.1s\n"])


def test_the_first_location_that_fits_gives_the_line():
    rng, with_line, later_fits = random.Random(1), 0, 0
    for _ in range(1500):
        log = random_log(rng)
        for found in parse_pytest(log):
            assert found["line"] == first_fit(found, log), (found, log)
            with_line += found["line"] is not None
            later_fits += found["line"] is not None and first_fit(found, log.replace(f":{found['line']}: in", ": in")) is not None
    assert with_line > 1500 and later_fits > 1000        # also where a second location fits


def test_a_long_log_gets_the_line_of_each_failure():
    found = parse_pytest(halves(LONG, lambda i: f"tests/test_a.py:{i}: in test_{i:06}",
                                lambda i: f"FAILED tests/test_a.py::test_{i:06} - assert 0"))
    assert len(found) > 15_000
    assert [item["line"] for item in found] == list(range(len(found)))


WORDS = "create update delete list find sort parse render user order item price total empty missing invalid twice never".split()


def suite(*files: tuple[str, list[str]]) -> tuple[str, list[int]]:
    """The log of a run in which each test of `files` failed, and the line of each."""
    places = [(path, name, 10 + n) for path, names in files for n, name in enumerate(names)]
    return ("".join(f"{path}:{line}: in {name}\n    assert f(x) == 2\nE   assert 1 == 2\n" for path, name, line in places) + SUMMARY
            + "".join(f"FAILED {path}::{name} - assert 1 == 2\n" for path, name, _line in places)), [line for _, _, line in places]


def padded(count: int) -> list[str]:
    return [f"test_the_answer_is_right_{n:05}" for n in range(count)]


def worded(count: int) -> list[str]:
    rng = random.Random(3)
    return [f"test_{'_'.join(rng.choices(WORDS, k=rng.randint(2, 7)))}_{n:05}" for n in range(count)]


def packages(count: int, names: list[str]) -> list[tuple[str, list[str]]]:
    return [(f"packages/p{n:04}/tests/test_api.py", names) for n in range(count)]


SUITES = {
    "one file": [("tests/test_a.py", padded(9000))],
    "one file, names of words": [("tests/test_a.py", worded(9000))],
    "many files": [(f"tests/unit/test_{n:04}.py", worded(3)) for n in range(3000)],
    "packages": packages(3000, padded(3)),
    "packages and a file of that name on top": [("tests/test_api.py", padded(1000)), *packages(200, padded(10))],
    "packages with many tests, and the top": [("tests/test_api.py", padded(300)), *packages(300, padded(20))],
    "packages with one test, and the top": [("tests/test_api.py", padded(300)), *packages(300, padded(1))],
}


@pytest.mark.parametrize("files", SUITES.values(), ids=SUITES)
def test_each_failure_of_a_large_suite_has_its_line(files):
    """Also where a path is in the others: a test has the same line in the file on top, which comes first."""
    log, lines_there = suite(*files)
    assert [item["line"] for item in parse_pytest(log)] == lines_there


@pytest.mark.parametrize("files", SUITES.values(), ids=SUITES)
def test_a_large_suite_needs_less_than_a_quarter_of_the_most_steps(files, monkeypatch):
    log, lines_there = suite(*files)
    monkeypatch.setattr(log_locations, "STEPS_PER_CHARACTER", log_locations.STEPS_PER_CHARACTER / 4)
    monkeypatch.setattr(log_locations, "LEAST_STEPS", 0)
    assert [item["line"] for item in parse_pytest(log)] == lines_there


@pytest.mark.parametrize("log", [
    "a.py:7: in {0}y\n" + SUMMARY + "FAILED a.py::{0}\n", "a.py:7: in {0}\n" + SUMMARY + "FAILED a.py::y{0}[{0}]\n",
    "{0}.py:7: in t\n" + SUMMARY + "FAILED {0}.py::t\n"], ids=["in the location's", "holds the location's", "a path"])
def test_a_very_long_name_has_its_line(log):
    (found,) = parse_pytest(log.format("_".join(map(str, range(LONG // 20)))))
    assert found["line"] == 7


def test_long_parameters_beside_very_short_names_keep_the_line_of_each_failure():
    """A short name is at many places in the parameters. It is one pair with them, however many places there are."""
    rng = random.Random(4)
    short = "a e f g h s t x do run call parse render sort_it get_user create_one".split()
    places, listed = [], []
    for n in range(1200):
        places.append(f"tests/test_m{n % 30}.py:{n + 10}: in test_read_{n % 30}")
        places += [f"src/app/util.py:{depth}: in {rng.choice(short)}" for depth in range(2)]
        listed.append(f"FAILED tests/test_m{n % 30}.py::test_read_{n % 30}[{'-'.join(rng.choices(WORDS, k=100))}-{n}]")
    found = parse_pytest("\n".join([*places, SUMMARY + "\n".join(listed)]))
    assert [item["line"] for item in found] == [n % 30 + 10 for n in range(1200)]


def test_past_the_most_steps_each_failure_is_listed_and_only_lines_are_missing(monkeypatch):
    log, lines_there = suite(("a.py", padded(50)), ("b.py", padded(50)))
    whole, with_line = parse_pytest(log), []
    assert [item["line"] for item in whole] == lines_there
    monkeypatch.setattr(log_locations, "STEPS_PER_CHARACTER", 0)
    for most in range(0, 20_000, 100):
        monkeypatch.setattr(log_locations, "LEAST_STEPS", most)
        found = parse_pytest(log)
        with_line.append(sum(item["line"] is not None for item in found))
        kept = with_line[-1]        # those of the first failures
        assert found == whole[:kept] + [{**item, "line": None} for item in whole[kept:]]
    assert with_line == sorted(with_line) and with_line[0] == 0 and with_line[-1] == 100 and len(set(with_line)) > 2


# in a thread
CHECK = VerifyCheck("tests", "pytest --tb=short -ra")


def checked(log: str, code: int = 1):
    """`run_verify` of one check that ended with `code` and printed `log`."""
    async def exec_cmd(_command, _timeout):
        return code, log
    return run_verify([CHECK], exec_cmd, 4000)


@pytest.fixture
def held(monkeypatch):
    """A reader that waits for `go`, for a limited time: (it has begun, go, it is over)."""
    begun, go, over, real = threading.Event(), threading.Event(), threading.Event(), parse_pytest

    def waits(log):
        begun.set()
        try:
            if not go.wait(scaled(5)):
                raise TimeoutError("go did not come")
            return real(log)
        finally:
            over.set()
    monkeypatch.setattr(verify, "parse_pytest", waits)
    yield begun, go, over
    go.set()


def checking(tmp_path, monkeypatch, log: str) -> Manager:
    """A Server whose next session runs a check that prints `log`."""
    cfg = make_cfg(tmp_path)
    cfg.projects["scratch"] = Project(name="scratch", verify=[CHECK])
    m = Manager(cfg, chat=Script([Completion(tool_calls=[call("verify")]), Completion(content="done")]))
    workspace = m.runner.workspace

    def wrapped(s):
        ws = workspace(s)

        async def printed(command, timeout=120, network=False):
            return 1, log
        ws.sandbox.exec = printed
        return ws
    monkeypatch.setattr(m.runner, "workspace", wrapped)
    return m


def until(what, limit: float = 20) -> None:
    end = time.monotonic() + scaled(limit)
    while not what():
        assert time.monotonic() < end, "it did not come in time"
        time.sleep(0.01)


LOG = f"a.py:4: in test_a\n{SUMMARY}FAILED a.py::test_a - assert 0\n"


def test_the_server_answers_others_while_a_log_is_read(tmp_path, monkeypatch, held):
    begun, go, over = held
    m = checking(tmp_path, monkeypatch, LOG)
    with TestClient(create_app(m)) as client:
        sid = client.portal.call(lambda: asyncio.sleep(0, m.create("check")["id"]))
        assert begun.wait(scaled(20))
        assert client.get("/health").status_code == 200
        assert not over.is_set()
        go.set()
        until(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        (result,) = events(m, sid, "tool_result")
        assert result["output"].splitlines() == ["verify: 1 failed (1 checks)", "[tests] FAILED a.py:4 assert 0"]


def test_a_session_is_cancelled_while_its_log_is_read(tmp_path, monkeypatch, held):
    """The cancel is answered before the reading is over, and nothing of the reading comes after it."""
    begun, go, over = held
    m = checking(tmp_path, monkeypatch, LOG)
    with TestClient(create_app(m)) as client:
        sid = client.portal.call(lambda: asyncio.sleep(0, m.create("check")["id"]))
        assert begun.wait(scaled(20))
        assert client.portal.call(m.cancel, sid)["status"] == "cancelled"
        assert not over.is_set()
        before = len(m.db.sessions.events(sid))
        go.set()
        assert over.wait(scaled(20))
        client.portal.call(asyncio.sleep, 0.2)
        assert len(m.db.sessions.events(sid)) == before
        assert m.db.sessions.get_session(sid)["status"] == "cancelled"


def test_a_long_log_leaves_the_event_loop_free(tmp_path, monkeypatch):
    """The whole way, from the check's output to the result that the session keeps."""
    m = checking(tmp_path, monkeypatch, LOCATIONS_THAT_FIT_NONE["short names"](LONG))

    async def body():
        await m.start()
        s = await wait_status(m, m.create("check")["id"], "done", timeout=120)
        (result,) = events(m, s["id"], "tool_result")
        await m.stop()
        return result
    with heap_frozen(), watching() as watch:
        result = asyncio.run(watch.run(body))
    assert not isinstance(result, Exception), result
    assert result["output"].startswith("verify: ") and " failed (1 checks)" in result["output"]
    assert_loop_free(watch)


def test_an_error_while_a_log_is_read_reaches_the_caller(monkeypatch):
    def broken(_log):
        raise RuntimeError("no such log")
    monkeypatch.setattr(verify, "parse_pytest", broken)
    with pytest.raises(RuntimeError, match="no such log"):
        asyncio.run(checked(LOG))


def test_a_summary_written_up_to_its_limit_is_cut_as_the_whole_one():
    failures = [{"check": "tests", "kind": "failed", "file": f"t{n}.py", "line": n or None, "message": "m" * (n % 7), "count": n % 3}
                for n in range(60)]
    payload = {"ok": False, "checks": [{"name": "tests", "code": 1, "timed_out": False}], "failures": failures}
    whole = verify.render_verify(payload)
    for limit in range(len(whole) + 2):
        part = verify.render_verify(payload, limit)
        assert verify.bound_rendered(part, limit, "log") == verify.bound_rendered(whole, limit, "log")
    assert part == whole and len(verify.render_verify(payload, 100)) < 200


def test_the_server_stops_while_a_log_is_read_and_the_session_goes_on_after_the_start(tmp_path, monkeypatch, held):
    begun, go, over = held
    m = checking(tmp_path, monkeypatch, LOG)
    with TestClient(create_app(m)) as client:
        sid = client.portal.call(lambda: asyncio.sleep(0, m.create("check")["id"]))
        assert begun.wait(scaled(20))
        stopped = client.portal.start_task_soon(m.stop)
        stopped.result(timeout=scaled(4))       # it doesn't wait for the reading
        assert not over.is_set()
        go.set()
    assert over.is_set()                        # the end of the event loop does
    assert events(m, sid, "tool_result") == []
    m = Manager(m.cfg, chat=m.runner.chat)
    with TestClient(create_app(m)):
        until(lambda: m.db.sessions.get_session(sid)["status"] == "done")
        (result,) = events(m, sid, "tool_result")
        assert "interrupted" in result["output"] or "restart" in result["output"]


def test_an_error_after_the_cancel_of_a_reading_is_dropped(monkeypatch):
    begun, go, unhandled = threading.Event(), threading.Event(), []

    def broken(_log):
        begun.set()
        go.wait(scaled(20))
        raise RuntimeError("no such log")
    monkeypatch.setattr(verify, "parse_pytest", broken)

    async def body():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context))
        task = asyncio.create_task(checked(LOG))
        await asyncio.to_thread(begun.wait, scaled(20))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        go.set()
    asyncio.run(body())
    gc.collect()
    assert unhandled == []
