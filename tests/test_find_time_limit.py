"""A find or search pattern the model writes runs with a time limit and leaves the event loop free.

Each tool that matches a model-written pattern against text (web_fetch's find, session_read's find, memory_search and
the file search tool) is driven the way the runner drives it, beside a heartbeat task. A slow pattern must end in a
plain tool error once the time limit passes, and the heartbeat must keep running meanwhile. Ordinary patterns keep
their results (tests/test_phase6.py, tests/test_phase7.py and the module tests cover those).
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import importlib
import re
import time
from unittest import mock

import httpx
import pytest

from harness.config import WebConfig
from harness import fileops
from harness.fileops import FileOps, ToolError
from harness.web_tools import WebTools
from harness_modules.memory_library import service as memory_service
from harness_modules.search.service import find_passages
from test_daemon import make_cfg

# The standard library engine (which the Mac runner matches with, in its child process) takes minutes over this text,
# and the time-limited engine on the Server runs past the short limit the tests set as well.
SLOW_PATTERN = r"(a|aa)+$"
SLOW_TEXT = "a" * 40 + "b"
LIMIT_SECONDS = 0.3
HEARTBEAT_SECONDS = 0.005  # the shortest tick: a loop's tick is never shorter than this, nor than its clock's resolution
MAX_GAP_TICKS = 30  # the longest stall a call may cause, in ticks: a held loop runs far past it, an unheld one far under
STAND_IN_MARGIN = 1.5  # a step that stands in for a stall runs this many times the bound, so it is clearly over it
SLOW_HOST_TICK_SECONDS = 0.125  # a host whose loop ticks 25 times slower than HEARTBEAT_SECONDS


async def _public(host, port):
    return ["93.184.216.34"]


@pytest.fixture
def short_limit(monkeypatch):
    try:
        pattern_search = importlib.import_module("harness.pattern_search")
    except ImportError:
        return
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", LIMIT_SECONDS)
    monkeypatch.setattr(pattern_search, "FILE_SEARCH_SECONDS", LIMIT_SECONDS, raising=False)
    monkeypatch.setattr(fileops, "FILE_SEARCH_SECONDS", LIMIT_SECONDS, raising=False)


def _clock_resolution() -> float:
    """The resolution of the clock asyncio times its timers by (time.monotonic, the loop's _clock_resolution)."""
    return time.get_clock_info("monotonic").resolution


def _tick() -> float:
    """The heartbeat's tick in seconds: HEARTBEAT_SECONDS, or the loop's clock resolution where that is coarser (about
    15.6 ms on Windows). A loop runs a timer due within its clock's resolution as due now, so a shorter sleep is not a
    tick the loop keeps: gaps are counted in these ticks, which the host's speed does not change."""
    return max(HEARTBEAT_SECONDS, _clock_resolution())


async def _heartbeat(gaps: list[float], stop: asyncio.Event, last: float) -> None:
    """Appends the gap before each tick of the loop to `gaps`, from `last`, until `stop` is set."""
    tick = _tick()
    while True:
        await asyncio.sleep(tick)
        if stop.is_set():
            return
        now = time.perf_counter()
        gaps.append(now - last)
        last = now


@contextlib.asynccontextmanager
async def _heartbeat_running(gaps: list[float]):
    """Runs a heartbeat appending to `gaps` for as long as the block runs, from the moment it starts. The time from the
    last tick to the end of the block is a gap too, so a step that holds the loop without awaiting still counts."""
    stop = asyncio.Event()
    started = time.perf_counter()
    beat = asyncio.create_task(_heartbeat(gaps, stop, started))
    try:
        yield
    finally:
        stop.set()
        gaps.append(time.perf_counter() - started - sum(gaps))
        await beat


async def _beside_heartbeat(work):
    """(the work's result or exception, the longest gap between heartbeats while it ran, in ticks of the loop's clock).

    The heartbeat starts before the work does, so a step that holds the loop before the work's first await counts as
    well. Nothing is calibrated here: the gap is read against the tick alone, so a host's speed does not move the bound.
    """
    gaps: list[float] = []
    async with _heartbeat_running(gaps):
        try:
            outcome = await work()
        except Exception as e:  # noqa: BLE001 - the test inspects what came back
            outcome = e
    return outcome, max(gaps, default=0.0) / _tick()


def _web_fetch(text):
    web = WebTools(WebConfig(enabled=True), resolver=_public,
                   transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    return lambda pattern: web.web_fetch("https://example.com/page", find=pattern)


def _session_read(text):
    return lambda pattern: asyncio.to_thread(find_passages, text, pattern)


def _memory_search(text, tmp_path):
    cfg = make_cfg(tmp_path).memory_library
    cfg.clone_dir = str(tmp_path)
    cfg.categories = ["work"]
    (tmp_path / "categories" / "work").mkdir(parents=True)
    (tmp_path / "categories" / "work" / "notes.md").write_text(text + "\n", encoding="utf-8")
    lib = memory_service.MemoryLibrary(cfg)
    return lambda pattern: asyncio.to_thread(lib.memory_search, pattern)  # what call() runs for a read tool


def _file_search(text, tmp_path):
    (tmp_path / "notes.txt").write_text(text + "\n", encoding="utf-8")
    files = FileOps(tmp_path, context_tokens=32000)
    return lambda pattern: asyncio.to_thread(files.search, pattern)


def _runner_file_search(text, tmp_path):
    """File search as the Mac runner runs it, without the regex engine (tests/test_mac_runner_search.py runs the
    bundle itself)."""
    (tmp_path / "notes.txt").write_text(text + "\n", encoding="utf-8")
    files = FileOps(tmp_path, context_tokens=32000, line_search=fileops.ProcessLineSearch)
    return lambda pattern: asyncio.to_thread(files.search, pattern)


TOOLS = {
    "web_fetch find": lambda text, tmp_path: _web_fetch(text),
    "session_read find": lambda text, tmp_path: _session_read(text),
    "memory_search": _memory_search,
    "file search": _file_search,
    "file search on the runner": _runner_file_search,
}


@pytest.mark.parametrize("tool", list(TOOLS))
def test_a_slow_pattern_ends_in_a_time_limit_error_and_the_loop_keeps_running(tool, tmp_path, short_limit):
    run = TOOLS[tool](SLOW_TEXT, tmp_path)
    outcome, _, gap = _measured(lambda: run(SLOW_PATTERN))
    assert isinstance(outcome, ToolError), f"expected a time limit error, got {outcome!r}"
    assert "time limit" in str(outcome)
    assert gap < MAX_GAP_TICKS, f"the event loop was held for {gap:.1f} ticks"


def test_a_find_over_a_large_page_leaves_the_loop_free(tmp_path):
    """Counting every match of a pattern that matches each character of a large page takes a while too; the loop
    must not run it."""
    run = _web_fetch("x" * 1_000_000)
    outcome, _, gap = _measured(lambda: run("."))
    assert isinstance(outcome, (str, ToolError)), outcome
    assert gap < MAX_GAP_TICKS, f"the event loop was held for {gap:.1f} ticks"


def test_a_find_with_a_fast_pattern_still_finds_its_passages(tmp_path):
    run = _web_fetch("intro\n" + "filler " * 2000 + "\nthe marker sentence\n" + "filler " * 2000)
    outcome, _, gap = _measured(lambda: run("MARKER sentence"))
    assert isinstance(outcome, str), outcome
    assert "(1 matches for 'MARKER sentence'" in outcome
    assert "the marker sentence" in outcome


LINES = ["def alpha(x):", "    return x  ", "", "beta = alpha(2)\r", "  # alpha beta", "x" * 50 + "y", "aab", "b",
         "ALPHA", "tail"]
SAME_LINES_PATTERNS = [
    "alpha", "^def", "^", "$", "", "x*", r"\s+$", r"x[^y]*$", r"\balpha\b", r"(?s)a.b", r"a\nb", r"^$", r"a|^b",
    r"(?i)alpha", r"(a)\1b", r"\r$", r"^\s*#", r"(?m)^b$",
    # patterns that can see past a line's edges take the line-by-line path
    r"\Aalpha", r"beta\Z", r"x(?!\s)", r"(?<=\s)alpha", r"(?<!\S)#", r"2\)(?=\r)", r"tail\z",
]


@pytest.mark.parametrize("pattern", SAME_LINES_PATTERNS)
def test_matching_lines_gives_the_lines_a_per_line_search_gives(pattern):
    from harness.pattern_search import Budget, compile_pattern, matching_lines  # added with the time limit
    try:
        expected = [i for i, line in enumerate(LINES) if re.search(pattern, line)]
    except re.error:  # \z is stdlib syntax only from Python 3.14: before that compile_pattern refuses it like re
        with pytest.raises(re.error):
            compile_pattern(pattern)
        return
    assert list(matching_lines(compile_pattern(pattern), LINES, Budget())) == expected
    assert list(matching_lines(compile_pattern(pattern), [], Budget())) == []


def test_a_slow_pattern_that_looks_past_line_edges_also_ends_in_a_time_limit_error(tmp_path, short_limit):
    run = _file_search(SLOW_TEXT, tmp_path)
    outcome, _, gap = _measured(lambda: run(r"(?:(?=a))?(a|aa)+$"))
    assert isinstance(outcome, ToolError) and "time limit" in str(outcome), outcome
    assert gap < MAX_GAP_TICKS, f"the event loop was held for {gap:.1f} ticks"


FAST_PATH_CASES = [
    (r"^\s*+$", [" ", "x"], [0]),                        # a possessive repeat would not give back the line break
    (r"(?-m:^foo$)", ["before", "foo", "after"], [1]),   # a scoped flag would undo the whole-text multiline mode
    (r"^(?>\s*)$", [" ", "x"], [0]),                     # an atomic group would not give back the line break
    (r"(?-m:foo$)", ["foo", "bar"], [0]),
]


@pytest.mark.parametrize(("pattern", "lines", "expected"), FAST_PATH_CASES)
def test_matching_lines_gives_a_per_line_answer_for_patterns_that_change_across_lines(pattern, lines, expected):
    from harness.pattern_search import Budget, compile_pattern, matching_lines
    assert [i for i, line in enumerate(lines) if re.search(pattern, line)] == expected
    assert list(matching_lines(compile_pattern(pattern), lines, Budget())) == expected


def test_a_first_find_on_cold_caches_leaves_the_loop_free(tmp_path):
    """The first find of a process builds re's character sets over all code points; that work stays off the loop."""
    from harness import pattern_search
    for cache in (pattern_search._all_code_points, pattern_search._scanned, pattern_search._scanned_literal):
        cache.cache_clear()
    pattern_search.clear_compiled()
    run = _web_fetch("intro text " * 1000)
    outcome, _, gap = _measured(lambda: run(r"\bMarker\w*\b"))
    assert isinstance(outcome, str), outcome
    assert gap < MAX_GAP_TICKS, f"the event loop was held for {gap:.1f} ticks"


# Character sets that are slow to prepare: re must say which code points the first holds, and its single scan over
# every code point compares each with thousands of non-BMP members; the second's ranges span about a hundred million
# code points, which re.compile visits one by one.
NON_BMP_SET = "[\\d" + "".join(chr(0x10000 + 2 * i) for i in range(4096)) + "]"
WIDE_RANGES = "[\\d" + "".join(chr(0x100 + i) + "-" + chr(0xFFFF - i) for i in range(1600)) + "]"
# Cheap for the code points below U+10000, which the first range holds, and dear for every one after it: the slices
# must not grow on the cheap part into one long slice over the dear part.
CHEAP_THEN_DEAR = "[\\x00-\\uffff" + "".join(chr(0x20000 + 2 * i) for i in range(8170)) + "]"
PREPARE_MARGIN_SECONDS = 0.7  # past the time limit, for the work in flight when it runs out


@contextlib.contextmanager
def _heap_frozen():
    """Keeps the test process's own heap out of a measured call. A full garbage collection pass walks every object in
    the process and holds the interpreter lock while it does: in a test worker that has run thousands of tests one
    pass took 0.2-1.3 s in CI, whatever the code under test did (a Server just started holds about 124,000 objects, a
    pass of about 0.02 s). gc.freeze() puts every object there is now out of the collector's reach until
    gc.unfreeze(), so a pass during the call walks only what the call made; the collection before it leaves no
    garbage frozen."""
    gc.collect()
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()


def _measured(work):
    """(the work's result or exception, how long it took, the longest gap between heartbeats in ticks of the
    loop's clock), with the work beside a heartbeat in a new event loop and the process's heap frozen for the call."""
    with _heap_frozen():
        started = time.perf_counter()
        outcome, gap = asyncio.run(_beside_heartbeat(work))
        return outcome, time.perf_counter() - started, gap


def _assert_prepared_in_time(elapsed: float, gap: float) -> None:
    assert elapsed < LIMIT_SECONDS + PREPARE_MARGIN_SECONDS, f"preparing the pattern took {elapsed:.3f}s"
    _assert_loop_free(gap)


def _assert_loop_free(gap: float) -> None:
    assert gap < MAX_GAP_TICKS, f"the event loop was held for {gap:.1f} ticks"


def _clear_compiled():
    from harness import pattern_search
    re.purge()  # re keeps compiled patterns too
    pattern_search.clear_compiled()
    for cache in (pattern_search._scanned, pattern_search._scanned_literal):
        cache.cache_clear()


@pytest.mark.parametrize("pattern", [NON_BMP_SET, WIDE_RANGES, CHEAP_THEN_DEAR],
                         ids=["non-BMP set", "wide ranges", "cheap then dear"])
@pytest.mark.parametrize("tool", list(TOOLS))
def test_preparing_a_large_character_set_ends_by_the_time_limit_and_leaves_the_loop_free(tool, pattern, tmp_path,
                                                                                          short_limit):
    """Preparing a pattern counts against the same time limit as matching it: working out a large set ends by then,
    in a plain error or an answer, and the event loop keeps running meanwhile."""
    _clear_compiled()
    run = TOOLS[tool]("small dummy page", tmp_path)
    outcome, elapsed, gap = _measured(lambda: run(pattern))
    assert isinstance(outcome, (str, ToolError)), outcome
    _assert_prepared_in_time(elapsed, gap)


# Objects for a heap whose full garbage collection pass takes about 0.13-0.2 s on the tower (5 million empty lists,
# about 360 MiB): a test worker that has run thousands of tests carries a heap like it.
FULL_PASS_OBJECTS = 5_000_000


def test_a_full_collection_pass_during_a_preparation_does_not_count_against_it(tmp_path, short_limit, monkeypatch):
    """A full garbage collection pass walks every object in the process and holds the interpreter lock while it does,
    so its length is the process's, not the code's under test. The timing tests measure the preparation's own work:
    a pass over a large heap, forced inside one of the preparation's steps, does not count against its bounds."""
    from harness import pattern_search
    real_check_tree = pattern_search._check_tree

    def check_tree(tree):
        gc.collect()  # the collector may start a full pass at any allocation
        return real_check_tree(tree)

    monkeypatch.setattr(pattern_search, "_check_tree", check_tree)
    _clear_compiled()
    run = TOOLS["session_read find"]("small dummy page", tmp_path)
    heap = [[] for _ in range(FULL_PASS_OBJECTS)]
    try:
        outcome, elapsed, gap = _measured(lambda: run(NON_BMP_SET))
    finally:
        del heap
    assert isinstance(outcome, ToolError) and "time limit" in str(outcome), outcome
    _assert_prepared_in_time(elapsed, gap)


def _timed(work) -> float:
    """How long `work` took, in seconds."""
    started = time.perf_counter()
    work()
    return time.perf_counter() - started


def _holding_the_interpreter_lock(seconds: float):
    """A step that keeps the interpreter lock for about `seconds`: sum over a range runs in C without letting another
    thread in. The speed comes from the fastest of seven runs, measured before the call: a run the host (shared with
    other test workers) slows only makes the step look faster than it is, so a few slowed readings cannot shrink it."""
    fastest = min(_timed(lambda: sum(range(1_000_000))) for _ in range(7))
    count = int(1_000_000 * seconds / max(fastest, 1e-6))
    return lambda: sum(range(count))


def _stand_in_seconds() -> float:
    """How long a step that holds the interpreter lock must run to stand in for a stall past the bound: STAND_IN_MARGIN
    times MAX_GAP_TICKS of this loop's ticks."""
    return STAND_IN_MARGIN * MAX_GAP_TICKS * _tick()


@pytest.mark.parametrize(("slow", "failure"), [("sleep", "preparing the pattern took"),
                                               ("lock", "the event loop was held")],
                         ids=["a step past the time limit", "a step holding the interpreter lock"])
def test_with_the_heap_frozen_a_slow_step_still_fails_the_bounds(slow, failure, tmp_path, short_limit, monkeypatch):
    """The frozen heap hides only the process's collection passes: a step that sleeps past the time limit and its
    margin, or one that holds the interpreter lock, still fails the preparation's bounds."""
    from harness import pattern_search
    real_check_tree = pattern_search._check_tree
    step = (lambda: time.sleep(LIMIT_SECONDS + PREPARE_MARGIN_SECONDS + 0.2)) if slow == "sleep" \
        else _holding_the_interpreter_lock(_stand_in_seconds())

    def check_tree(tree):
        step()
        return real_check_tree(tree)

    monkeypatch.setattr(pattern_search, "_check_tree", check_tree)
    _clear_compiled()
    run = TOOLS["session_read find"]("small dummy page", tmp_path)
    outcome, elapsed, gap = _measured(lambda: run(NON_BMP_SET))
    assert isinstance(outcome, ToolError), outcome
    with pytest.raises(AssertionError, match=failure):
        if slow == "sleep":
            _assert_prepared_in_time(elapsed, gap)
        else:  # the lock's stand-in runs past the bound on any host: its elapsed time is not what is tested
            _assert_loop_free(gap)


def test_a_well_behaved_call_on_a_slow_host_leaves_the_loop_free(tmp_path, monkeypatch):
    """A host that is slow, not held: the loop ticks every 0.125 s, and a find that holds nothing must still pass."""
    monkeypatch.setitem(globals(), "HEARTBEAT_SECONDS", SLOW_HOST_TICK_SECONDS)
    run = _web_fetch("intro text " * 100)
    outcome, _, gap = _measured(lambda: run("intro"))
    assert isinstance(outcome, str), outcome
    assert gap < MAX_GAP_TICKS, f"the event loop was held for {gap:.1f} ticks"


async def _block_the_loop():
    time.sleep(0.1)  # a step that holds the loop for 100 ms, as a call on a coarse clock would


def test_a_gap_is_counted_in_ticks_of_a_coarse_loop_clock(monkeypatch):
    """Windows' clock resolution is about 15.6 ms, and its loop runs a timer due within that as due now: a 5 ms
    heartbeat is not what such a loop keeps. A 100 ms stall is about 6 ticks of that clock, so the gap is counted in
    the loop clock's ticks, and a 5 ms tick would read it as about 20."""
    monkeypatch.setitem(globals(), "_clock_resolution", lambda: 0.015625)
    outcome, gap = asyncio.run(_beside_heartbeat(_block_the_loop))
    assert outcome is None, outcome
    assert 5 <= gap <= 10, f"a 100 ms stall read as {gap:.1f} ticks of 15.6 ms"


def test_a_slow_step_on_an_uneven_host_still_fails_the_bounds(tmp_path, short_limit, monkeypatch):
    """One calibration reading on a host that stalls once (ten times too long) must not shrink the step that holds
    the interpreter lock under the bound: the step is still over it by a margin."""
    from harness import pattern_search
    real_check_tree = pattern_search._check_tree
    real_perf_counter = time.perf_counter
    readings: list[float] = []

    def stalled_reading():  # the calibration's second reading comes ten times too late
        now = real_perf_counter()
        readings.append(now)
        if len(readings) == 2:
            return readings[0] + 10 * (now - readings[0])
        return now

    seconds = _stand_in_seconds()
    with mock.patch.object(time, "perf_counter", stalled_reading):
        step = _holding_the_interpreter_lock(seconds)

    def check_tree(tree):
        step()
        return real_check_tree(tree)

    monkeypatch.setattr(pattern_search, "_check_tree", check_tree)
    _clear_compiled()
    run = TOOLS["session_read find"]("small dummy page", tmp_path)
    outcome, elapsed, gap = _measured(lambda: run(NON_BMP_SET))
    assert isinstance(outcome, ToolError), outcome
    with pytest.raises(AssertionError, match="the event loop was held"):
        _assert_loop_free(gap)


def test_a_pattern_whose_ranges_span_too_many_code_points_is_refused_before_re_compiles_it(monkeypatch, tmp_path):
    """re.compile visits each code point of a range below U+10000, so a pattern whose ranges span more than
    MAX_RANGE_POINTS of them together (a case-insensitive one counting three times) is refused as a bad pattern
    first; one at the limit is prepared as usual."""
    from harness import pattern_search
    assert (pattern_search.MAX_RANGE_POINTS, pattern_search._CASELESS_POINT_COST) == (1 << 22, 3)
    # 21 ranges of 65,536 code points and one of 21,845: 1,398,101 code points, 4,194,303 counted three times
    at_limit = "[\\x00-\\uffff]" * 21 + "[\\x00-\\u5554]"
    over = at_limit + "[a-a]"
    assert pattern_search.compile_pattern(at_limit, ignore_case=True).line.search("x" * 22)
    _clear_compiled()
    seen: list[str] = []
    real_compile = re.compile
    monkeypatch.setattr(re, "compile", lambda p, *a, **k: seen.append(p) or real_compile(p, *a, **k))
    with pytest.raises(re.error, match="ranges in the pattern span too many characters"):
        pattern_search.compile_pattern(over, ignore_case=True)
    (tmp_path / "notes.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(ToolError, match="bad search pattern: the character ranges"):  # not searched as text
        FileOps(tmp_path, context_tokens=32000).search("(?i)" + over)  # file search is case-sensitive unless asked
    assert over not in seen and "(?i)" + over not in seen


WIDE = "[\\x00-\\uffff]" * 64  # 64 ranges of 65,536 code points: MAX_RANGE_POINTS case-sensitive
NON_BMP = "[\\U00010000-\\U0010ffff]" * 64  # re.compile does not visit these one by one, folded or not
N = 1 << 22


@pytest.mark.parametrize(("pattern", "flags", "counted"), [
    (WIDE, 0, N),
    (WIDE, re.IGNORECASE, 3 * N),
    ("(?i)" + WIDE, 0, 3 * N),
    ("(?i:" + WIDE + ")", 0, 3 * N),
    ("(?i)(?-i:" + WIDE + ")", 0, N),
    ("(?i:x)" + WIDE, 0, N),
    (NON_BMP, re.IGNORECASE, 0),
    ("[\\uff00-\\U0001ffff]", re.IGNORECASE, 3 * 256),
], ids=["case-sensitive at the limit", "ignore case", "global (?i)", "(?i:) in a case-sensitive pattern",
        "(?-i:) in a case-insensitive pattern", "(?i:) elsewhere", "non-BMP only, ignore case",
        "across U+FFFF, ignore case"])
def test_a_case_insensitive_range_counts_at_what_re_compile_spends_on_it(pattern, flags, counted):
    """Under case-insensitivity re.compile folds each code point of a range below U+10000 in Python, about three
    times the work of a case-sensitive one (#1206), so such a code point counts three times against
    MAX_RANGE_POINTS, wherever (?i) comes from; a range's part past U+FFFF counts nothing, folded or not. The
    case-sensitive pattern at the limit is accepted as before. Only the check runs here; re.compile does not."""
    from harness import pattern_search
    tree = pattern_search.P.parse(pattern, flags)
    assert pattern_search._range_points(tree) == counted
    if counted > pattern_search.MAX_RANGE_POINTS:
        with pytest.raises(re.error, match="ranges in the pattern span too many characters"):
            pattern_search._check_tree(tree)
    else:
        pattern_search._check_tree(tree)


def test_a_long_set_is_worked_out_once_per_preparation(monkeypatch):
    """A set too long for the shared cache is still worked out only once while its pattern is prepared, though both
    the line form and the whole-text form hold it."""
    from harness import pattern_search
    _clear_compiled()
    worked_out: list[str] = []
    real = pattern_search._scan
    monkeypatch.setattr(pattern_search, "_scan", lambda *args: worked_out.append(args[0]) or real(*args))
    pattern = "[\\d" + "".join(chr(0x10000 + 2 * i) for i in range(60)) + "]"
    compiled = pattern_search.compile_pattern(pattern)
    assert compiled.whole is not None, "both forms are written for this pattern"
    assert len(worked_out) == 1 and len(worked_out[0]) > pattern_search._CACHED_SET_TEXT


def test_the_searches_over_many_files_get_ten_seconds_of_matching_and_the_finds_two(tmp_path, monkeypatch):
    """file search and memory_search may scan a whole workspace or library line by line; the loop stays free either
    way, and the larger budget only bounds how long their worker thread is busy. Every other caller keeps 2 s."""
    from harness import pattern_search
    assert pattern_search.SEARCH_SECONDS == 2.0
    assert pattern_search.FILE_SEARCH_SECONDS == fileops.FILE_SEARCH_SECONDS == 10.0
    seen: list[float] = []
    real_init = pattern_search.Budget.__init__

    def record(self, seconds=None):
        real_init(self, seconds)
        seen.append(self.seconds)

    monkeypatch.setattr(pattern_search.Budget, "__init__", record)
    budgets = {}
    for tool, make in TOOLS.items():
        seen.clear()
        folder = tmp_path / tool.replace(" ", "_")
        folder.mkdir()
        asyncio.run(make("some text", folder)("text"))
        budgets[tool] = set(seen)
    assert budgets == {"web_fetch find": {2.0}, "session_read find": {2.0}, "memory_search": {10.0},
                       "file search": {10.0}, "file search on the runner": set()}  # it reads FILE_SEARCH_SECONDS


def _trace(stall: float) -> list[float]:
    """Heartbeat ticks every 5 ms over about half a second, with one stall of `stall` seconds after the first 0.1 s."""
    ticks = [i * HEARTBEAT_SECONDS for i in range(20)]
    later = ticks[-1] + stall
    return ticks + [later + i * HEARTBEAT_SECONDS for i in range(80)]


def test_a_stall_the_control_shows_too_is_the_hosts_and_is_not_counted():
    """Both heartbeats stall for 0.125 s at the same time: the host stalled, not the loop. The stall reads over the
    bound as a plain gap, and under the control it reads as nothing."""
    ticks, control = _trace(0.125), _trace(0.125)
    assert max(b - a for a, b in zip(ticks, ticks[1:])) > MAX_GAP_SECONDS  # the plain gap would fail
    assert excess_over_control(ticks, control) < 0.01


def test_a_stall_only_the_loop_shows_is_counted_in_full():
    """Only the loop stalls for 0.125 s while the control keeps ticking: a hold, counted beyond the control's own."""
    excess = excess_over_control(_trace(0.125), _trace(0.0))
    assert MAX_GAP_SECONDS < excess <= 0.125, excess
