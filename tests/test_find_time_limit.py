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
import os
import threading
import re
import sys
import time
from itertools import pairwise
from types import SimpleNamespace

import httpx
import psutil
import pytest

from harness.config import WebConfig
from harness import fileops
from harness.fileops import FileOps, ToolError
from harness.web_tools import WebTools
from harness_modules.memory_library import service as memory_service
from harness_modules.search.service import find_passages
import loop_watch
from loop_watch import HEARTBEAT_SECONDS, MAX_HOLD_SECONDS, Beat, Watch, assert_loop_free, tick_seconds, watching
from test_daemon import make_cfg

# The standard library engine (which the Mac runner matches with, in its child process) takes minutes over this text,
# and the time-limited engine on the Server runs past the short limit the tests set as well.
SLOW_PATTERN = r"(a|aa)+$"
SLOW_TEXT = "a" * 40 + "b"
LIMIT_SECONDS = 0.3
HOLD_SECONDS = 3 * MAX_HOLD_SECONDS  # the stand-ins for a held loop hold it, or the interpreter lock, this long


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
    outcome, _, watch = _measured(lambda: run(SLOW_PATTERN))
    assert isinstance(outcome, ToolError), f"expected a time limit error, got {outcome!r}"
    assert "time limit" in str(outcome)
    assert_loop_free(watch)


def test_a_find_over_a_large_page_leaves_the_loop_free(tmp_path):
    """Counting every match of a pattern that matches each character of a large page takes a while too; the loop
    must not run it."""
    run = _web_fetch("x" * 1_000_000)
    outcome, _, watch = _measured(lambda: run("."))
    assert isinstance(outcome, (str, ToolError)), outcome
    assert_loop_free(watch)


def test_a_find_with_a_fast_pattern_still_finds_its_passages(tmp_path):
    run = _web_fetch("intro\n" + "filler " * 2000 + "\nthe marker sentence\n" + "filler " * 2000)
    outcome, _, watch = _measured(lambda: run("MARKER sentence"))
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
    outcome, _, watch = _measured(lambda: run(r"(?:(?=a))?(a|aa)+$"))
    assert isinstance(outcome, ToolError) and "time limit" in str(outcome), outcome
    assert_loop_free(watch)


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
    outcome, _, watch = _measured(lambda: run(r"\bMarker\w*\b"))
    assert isinstance(outcome, str), outcome
    assert_loop_free(watch)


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
    """(the work's result or exception, how long it took, the Watch over it), with the work in a new event loop and the
    process's heap frozen for it. The watch is ready before the call's clock starts."""
    with _heap_frozen(), watching() as watch:
        started = time.perf_counter()
        outcome = asyncio.run(watch.run(work))
        elapsed = time.perf_counter() - started
    return outcome, elapsed, watch


def _assert_prepared_in_time(elapsed: float, watch: Watch) -> None:
    assert elapsed < LIMIT_SECONDS + PREPARE_MARGIN_SECONDS, f"preparing the pattern took {elapsed:.3f}s"
    assert_loop_free(watch)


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
    outcome, elapsed, watch = _measured(lambda: run(pattern))
    assert isinstance(outcome, (str, ToolError)), outcome
    _assert_prepared_in_time(elapsed, watch)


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
        outcome, elapsed, watch = _measured(lambda: run(NON_BMP_SET))
    finally:
        del heap
    assert isinstance(outcome, ToolError) and "time limit" in str(outcome), outcome
    _assert_prepared_in_time(elapsed, watch)


def _holding_the_interpreter_lock(seconds: float):
    """A step that holds the interpreter lock for `seconds` of its own CPU time, so neither a host's speed nor its load
    shortens the hold. The switch interval is long meanwhile, so a thread that starts waiting does not ask for the lock
    before the step ends; the short sleep after it gives the lock to those waiting."""

    def step():
        switch = sys.getswitchinterval()
        sys.setswitchinterval(60.0)
        try:
            deadline = time.thread_time() + seconds
            while time.thread_time() < deadline:
                pass
        finally:
            sys.setswitchinterval(switch)
            time.sleep(0.001)

    return step


@pytest.mark.parametrize(("slow", "failure", "check"), [
    ("sleep", "preparing the pattern took", _assert_prepared_in_time),
    # the lock's stand-in runs past the bound on any host: its elapsed time is not what is tested
    ("lock", "the event loop was held", lambda elapsed, watch: assert_loop_free(watch)),
], ids=["a step past the time limit", "a step holding the interpreter lock"])
def test_with_the_heap_frozen_a_slow_step_still_fails_the_bounds(slow, failure, check, tmp_path, short_limit,
                                                                 monkeypatch):
    """The frozen heap hides only the process's collection passes: a step that sleeps past the time limit and its
    margin, or one that holds the interpreter lock, still fails the preparation's bounds."""
    from harness import pattern_search
    real_check_tree = pattern_search._check_tree
    step = (lambda: time.sleep(LIMIT_SECONDS + PREPARE_MARGIN_SECONDS + 0.2)) if slow == "sleep" \
        else _holding_the_interpreter_lock(HOLD_SECONDS)

    def check_tree(tree):
        step()
        return real_check_tree(tree)

    monkeypatch.setattr(pattern_search, "_check_tree", check_tree)
    _clear_compiled()
    run = TOOLS["session_read find"]("small dummy page", tmp_path)
    outcome, elapsed, watch = _measured(lambda: run(NON_BMP_SET))
    assert isinstance(outcome, ToolError), outcome
    with pytest.raises(AssertionError, match=failure):
        check(elapsed, watch)


def test_the_heartbeat_ticks_no_faster_than_the_loop_clock_resolves(monkeypatch):
    """Windows' clock resolution is about 15.6 ms, and its loop runs a timer due within that as due now: a tick shorter
    than the resolution is not a tick the loop keeps, so the heartbeat sleeps the resolution where that is coarser."""
    monkeypatch.setattr(time, "get_clock_info", lambda name: SimpleNamespace(resolution=0.015625))
    assert tick_seconds() == 0.015625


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


CPU_CLOCK_SECONDS = 1 / 64  # the step Windows' process CPU clock moves in


def _trace(*parts: tuple[str, float]) -> Watch:
    """The Watch over a call made of `parts`, each a kind and a length in seconds, between two stretches in which the
    loop and the witness both tick. The kinds: "stall" (the host runs none of the process), "hold" (a step holds the
    interpreter lock), "late" (the host runs all but the loop's thread, which has an event to handle), "sleep" (the
    loop's own code sleeps), "match" (the loop's own code matches a pattern with the interpreter lock free, and the
    process's CPU clock moves in Windows' steps). Exact: no host is involved."""
    watch, at, cpu = Watch(), 0.0, 0.0
    for kind, seconds in (("free", 0.1), *parts, ("free", 0.1)):
        if kind in ("stall", "hold"):
            at, cpu = at + seconds, cpu + (seconds if kind == "hold" else 0.0)
            continue
        before = cpu
        for i in range(1, round(seconds / HEARTBEAT_SECONDS) + 1):
            at += HEARTBEAT_SECONDS
            if kind == "match":
                cpu = before + i * HEARTBEAT_SECONDS // CPU_CLOCK_SECONDS * CPU_CLOCK_SECONDS
            watch.beats.append(Beat(at, cpu, loop=False, busy=kind in ("sleep", "match")))
            if kind == "free":
                watch.beats.append(Beat(at, cpu, loop=True, busy=True))
    return watch


@pytest.mark.parametrize("parts", [
    [("stall", 0.25)],
    [("stall", 0.125), ("free", HEARTBEAT_SECONDS), ("stall", 0.125)],
    [("late", 0.25)],
    [("stall", 0.25), ("hold", 0.05), ("stall", 0.25)],
    [("sleep", 0.03), ("stall", 0.25), ("sleep", 0.03)],
], ids=["one stall", "a stall in two parts", "only the loop's thread is late", "a short hold in a stall",
        "a short sleep around a stall"])
def test_a_stall_of_the_host_is_not_counted(parts):
    """The loop's heartbeat is 0.25 s late or more in each, whatever a control process would show."""
    watch = _trace(*parts)
    ticks = [b.at for b in watch.beats if b.loop]
    assert max(b - a for a, b in pairwise(ticks)) > MAX_HOLD_SECONDS  # the plain gap would fail
    assert_loop_free(watch)


@pytest.mark.parametrize("parts", [
    [("hold", 0.12)],
    [("stall", 0.2), ("hold", 0.12), ("stall", 0.2)],
    [("sleep", 0.12)],
    [("sleep", 0.06), ("stall", 0.2), ("sleep", 0.06)],
], ids=["a hold", "a hold in a stall", "a sleep on the loop", "a sleep on the loop around a stall"])
def test_a_hold_just_over_the_bound_is_counted(parts):
    """A control process stalled for the whole time, as a host's stall would stall it, does not hide it."""
    watch = _trace(*parts)
    watch.control = [0.0, watch.beats[-1].at]
    with pytest.raises(AssertionError, match="the event loop was held"):
        assert_loop_free(watch)


def test_the_failure_message_holds_what_is_needed_to_judge_it():
    watch = _trace(("hold", 0.12), ("stall", 0.2))
    watch.control = [0.0, 0.25, 0.5]
    with pytest.raises(AssertionError) as failure:
        assert_loop_free(watch)
    assert "held for 0.120s" in str(failure.value)
    assert "the loop: a gap of 0.325s at 0.095s, 0.120s of CPU, longest control gap in it 0.175s" in str(failure.value)


@pytest.mark.parametrize(("code", "reason"), [
    ("import time; time.sleep(60)", "it did not start: TimeoutError"),
    ("import sys; print('READY', flush=True); sys.stdin.read(); print('not ticks')", "its output could not be read"),
], ids=["it starts late", "its output cannot be read"])
def test_a_control_process_that_fails_does_not_change_the_verdict(code, reason, monkeypatch):
    """The control is evidence only: without it a good call passes, a held loop fails, and the message says why there
    is nothing to compare with."""
    monkeypatch.setattr(loop_watch, "CONTROL_CODE", code)
    monkeypatch.setattr(loop_watch, "CONTROL_SECONDS", 2)
    _, _, watch = _measured(lambda: asyncio.sleep(0.05))
    assert_loop_free(watch)

    async def held():
        time.sleep(HOLD_SECONDS)

    _, _, watch = _measured(held)
    with pytest.raises(AssertionError, match="the event loop was held") as failure:
        assert_loop_free(watch)
    assert f"no control process to compare with: {reason}" in str(failure.value)
    assert "longest control gap in it unknown" in str(failure.value)


def test_a_sleep_on_the_loop_is_counted():
    """A real call that sleeps on the loop's own thread: the interpreter lock is free, the loop is not."""

    async def work():
        time.sleep(HOLD_SECONDS)

    _, _, watch = _measured(work)
    with pytest.raises(AssertionError, match="the event loop was held"):
        assert_loop_free(watch)


def test_a_lock_handed_over_slowly_is_not_a_hold(tmp_path, short_limit):
    """Preparing a pattern in Python gives the interpreter lock up whenever a waiting thread asks. Where that wait ends
    only at a 15.6 ms timer (Windows) and other threads of the process wait too, the loop's turn comes late although
    no step holds the lock."""
    stop = threading.Event()

    def leftover():  # a thread an earlier test left running
        while not stop.is_set():
            time.sleep(0.0156)

    other = threading.Thread(target=leftover)
    switch = sys.getswitchinterval()
    sys.setswitchinterval(0.0156)
    other.start()
    try:
        run = TOOLS["session_read find"]("small dummy page", tmp_path)
        for _ in range(12):
            _clear_compiled()
            _, _, watch = _measured(lambda: run(NON_BMP_SET))
            assert_loop_free(watch)
    finally:
        sys.setswitchinterval(switch)
        stop.set()
        other.join()


@contextlib.contextmanager
def _on_one_processor():
    """Every thread of this process on one processor, where the system lets a process choose (not macOS): Windows sets
    it for a process, Linux for each thread."""
    if sys.platform == "win32":
        process = psutil.Process()
        before = process.cpu_affinity()
        process.cpu_affinity(before[-1:])
        try:
            yield
        finally:
            process.cpu_affinity(before)
    elif sys.platform == "linux":
        allowed = os.sched_getaffinity(0)
        threads = [t.native_id for t in threading.enumerate() if t.native_id is not None]
        for thread in threads:
            os.sched_setaffinity(thread, {max(allowed)})  # a thread started later takes its starter's
        try:
            yield
        finally:
            for thread in threads:
                with contextlib.suppress(ProcessLookupError):  # it has ended
                    os.sched_setaffinity(thread, allowed)
    else:
        yield


def _beside(step):
    """The Watch over a call that waits for `step` in a worker thread, all on one processor."""

    async def work():
        with _on_one_processor():
            await asyncio.to_thread(step)

    outcome, _, watch = _measured(work)
    assert outcome is None, outcome
    return watch


def test_a_worker_that_computes_on_the_only_processor_is_not_a_hold():
    """The worker gives the interpreter lock up whenever a thread asks, but a thread the system does not run cannot ask:
    Windows lets a thread of the same priority finish its time slice first, and the watch's own threads then come late
    while the process uses CPU, which reads as a hold. The watch has them run ahead of the worker there."""

    def compute():
        deadline = time.thread_time() + 1.0
        while time.thread_time() < deadline:
            pass

    assert_loop_free(_beside(compute))


def test_a_hold_just_over_the_bound_on_the_only_processor_is_counted():
    """A thread that really holds the lock, for 0.13 s of CPU (the clock for it moves in steps of 15.6 ms on Windows):
    running ahead of it does not give the watch's threads the lock."""
    watch = _beside(_holding_the_interpreter_lock(1.3 * MAX_HOLD_SECONDS))
    with pytest.raises(AssertionError, match="the event loop was held"):
        assert_loop_free(watch)


def test_the_failure_message_says_where_each_thread_was_around_the_longest_gap():
    """The last tick before the gap and the first one after it count, and a thread that began or ended in it shows."""
    watch = _trace(("hold", 0.12))  # from 0.1 s to 0.22 s
    watch.places = [(0.05, {"worker": "early (a.py:1)"}), (0.09, {"worker": "parse (a.py:2)", "old": "end (b.py:1)"}),
                    (0.23, {"worker": "scan (a.py:3)", "new": "start (c.py:1)"}), (0.3, {"worker": "late (a.py:4)"})]
    with pytest.raises(AssertionError) as failure:
        assert_loop_free(watch)
    assert [line for line in str(failure.value).splitlines() if line.startswith("around")] == [
        "around the longest gap, thread new: none -> start (c.py:1)",
        "around the longest gap, thread old: end (b.py:1) -> none",
        "around the longest gap, thread worker: parse (a.py:2) -> scan (a.py:3)"]


def test_a_watched_call_notes_where_its_threads_are():
    """Each of the witness's ticks notes the other threads: a function, a file's name without its folder, a line."""
    _, _, watch = _measured(lambda: asyncio.to_thread(time.sleep, 0.05))
    loops = {where[threading.current_thread().name] for _, where in watch.places}
    assert loops and all(re.fullmatch(r"[\w<>]+ \([\w<>.-]+:\d+\)", place) for place in loops), loops


@pytest.mark.parametrize("refused", ["", "the system refused it"], ids=["granted", "refused"])
def test_the_watchs_own_threads_run_ahead_and_the_loops_is_put_back(refused, monkeypatch):
    """The loop's thread and the witness's ask to run ahead of the others, and the loop's goes back at the end. A
    refusal does not change the verdict; the message says it, since a late thread can then read as a hold."""
    asked: list[tuple[bool, bool]] = []

    def run_ahead(ahead: bool) -> str:
        asked.append((threading.current_thread() is threading.main_thread(), ahead))
        return refused

    monkeypatch.setattr(loop_watch, "_run_ahead", run_ahead)
    _, _, watch = _measured(lambda: asyncio.sleep(0.02))
    assert sorted(asked) == [(False, True), (True, False), (True, True)] and asked[-1] == (True, False)
    assert_loop_free(watch)
    assert ("the watch's threads do not run ahead of the others: the system refused it" in watch.report()) == bool(refused)
