"""A pattern's size once its repeats are unrolled, and the errors every pattern tool gives for a pattern too large to
prepare.

The regex engine compiles a repeat by writing out copies of its body, so a short pattern can stand for a very large
one: `a{1000000}`, or `{1,2}` nested twenty times. harness/pattern_search.py measures that size on re's parse tree
and refuses a pattern past MAX_UNROLLED_SIZE before regex.compile sees it, in every tool that takes a pattern. A count
past what re takes, or nesting too deep for its parser, is a bad pattern in every tool too.
"""
from __future__ import annotations

import asyncio
import gc
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from harness import pattern_search
from harness.config import WebConfig
from harness.fileops import FileOps, ToolError
from harness.web_tools import WebTools
from harness_modules.memory_library import service as memory_service
from harness_modules.search.service import find_passages
from test_daemon import make_cfg

NESTED = "(?:" * 22 + "a" + "){1,2}" * 22
UNROLLED_TOO_LARGE = {"one large count": "a{1000000}", "nested repeats": NESTED}
UNROLLED_MESSAGE = "too large once its repeats are unrolled"
# Past the size too, but cheap enough to compile in the test process if a change stopped refusing them.
UNROLLED_IN_TOOLS = {"one large count": "a{200000}", "nested repeats": "(?:" * 17 + "a" + "){1,2}" * 17}


async def _public(host, port):
    return ["93.184.216.34"]


def _library(tmp_path, text="a word here\n"):
    cfg = make_cfg(tmp_path).memory_library
    cfg.clone_dir = str(tmp_path)
    cfg.categories = ["work"]
    (tmp_path / "categories" / "work").mkdir(parents=True, exist_ok=True)
    (tmp_path / "categories" / "work" / "notes.md").write_text(text, encoding="utf-8")
    return memory_service.MemoryLibrary(cfg)


def _every_tool_refuses(pattern: str, tmp_path, message: str) -> None:
    """web_fetch find, session_read find, memory_search and file search each give their bad pattern error."""
    web = WebTools(WebConfig(enabled=True), resolver=_public,
                   transport=httpx.MockTransport(lambda r: httpx.Response(200, text="a word here")))
    with pytest.raises(ToolError, match=f"bad find pattern: .*{message}"):
        asyncio.run(web.web_fetch("https://example.com/page", find=pattern))
    with pytest.raises(ToolError, match=f"bad find pattern: .*{message}"):
        find_passages("a word here", pattern)
    with pytest.raises(ToolError, match=f"bad regular expression: .*{message}"):
        _library(tmp_path).memory_search(pattern)
    (tmp_path / "notes.txt").write_text("a word here\n", encoding="utf-8")
    with pytest.raises(ToolError, match=f"bad search pattern: .*{message}"):
        FileOps(tmp_path, context_tokens=32000).search(pattern)


@pytest.mark.parametrize("kind", list(UNROLLED_TOO_LARGE))
def test_a_pattern_whose_repeats_unroll_too_large_is_refused_quickly(kind):
    """Refused from re's parse tree before regex.compile sees it, by compile_pattern and file search's
    compile_file_pattern alike. It runs in a child process with a ceiling on its address space (where the platform has
    one), so a pattern that is not refused fails this test instead of holding the test run."""
    script = """
import re, sys, time
sys.path.insert(0, sys.argv[1])
from harness import pattern_search
pattern_search.compile_pattern(r"\\w")
try:
    import resource
    pages = int(open("/proc/self/statm").read().split()[0])
    ceiling = pages * resource.getpagesize() + 256 * 2**20
    resource.setrlimit(resource.RLIMIT_AS, (ceiling, resource.getrlimit(resource.RLIMIT_AS)[1]))
except (ImportError, OSError, ValueError):
    pass  # Windows has no such ceiling, and macOS no /proc
for compile in (pattern_search.compile_pattern, pattern_search.compile_file_pattern):
    started = time.perf_counter()
    try:
        compile(sys.argv[2])
        outcome = "compiled"
    except re.error as e:
        outcome = "refused: " + str(e)
    except BaseException as e:
        outcome = type(e).__name__ + ": " + str(e)
    print(compile.__name__, round(time.perf_counter() - started, 3), outcome)
"""
    root = str(Path(__file__).resolve().parents[1])
    try:
        done = subprocess.run([sys.executable, "-c", script, root, UNROLLED_TOO_LARGE[kind]], capture_output=True,
                              text=True, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("preparing the pattern ran for more than 60 seconds")
    assert done.returncode == 0, done.stderr[-2000:]
    lines = done.stdout.strip().splitlines()
    assert [line.split()[0] for line in lines] == ["compile_pattern", "compile_file_pattern"], done.stdout
    for line in lines:
        name, elapsed, outcome = line.split(" ", 2)
        assert outcome.startswith("refused:") and UNROLLED_MESSAGE in outcome, line
        assert float(elapsed) < 0.5, f"{name} took {elapsed}s to refuse the pattern"


@pytest.mark.parametrize("kind", list(UNROLLED_IN_TOOLS))
def test_every_tool_refuses_a_pattern_whose_repeats_unroll_too_large(kind, tmp_path):
    _every_tool_refuses(UNROLLED_IN_TOOLS[kind], tmp_path, UNROLLED_MESSAGE)


def test_a_pattern_just_past_the_unrolled_size_is_refused_in_every_tool(tmp_path):
    """a{99998} unrolls to 99,999 copies of `a` under one repeat node: 100,000, the most there may be."""
    assert pattern_search.MAX_UNROLLED_SIZE == 100_000
    pattern_search.compile_pattern("a{99998}")
    _every_tool_refuses("a{99999}", tmp_path, UNROLLED_MESSAGE)


@pytest.mark.parametrize(("pattern", "size"), [
    ("a{1000000}", 100_001),  # past the most: counting stops there
    ("a{1,1000000}", 3),  # the most adds nothing
    ("a{0,1000000}", 2),
    ("a{1000,}", 1002),  # nor does an open end
    ("a{1}", 2),
    ("(?:ab){2,5}", 7),  # the least count and one copy more
    ("(ab){2,5}", 10),  # a group is a node too
    (r"\d{1,3}", 5),  # a set counts its items: \d is one
    ("[a-z0-9_]{3}", 17),
    (r"\bx$", 23),  # \b and $ are written out as several nodes
])
def test_the_unrolled_size_follows_how_the_engine_unrolls(pattern, size):
    assert pattern_search._unrolled_size(pattern_search.P.parse(pattern, 0)) == size


@pytest.mark.parametrize(("pattern", "line"), [(r"\d{1,3}", "port 8080 open"), ("(ab){2,5}", "xxababab"),
                                               (r"\b\w{3,12}\b", "one three seventeen"), ("(?:x[0-9]{2}){1,4}y", "x12x34y")])
def test_ordinary_patterns_with_modest_counts_still_compile_and_match_as_re_does(pattern, line):
    compiled = pattern_search.compile_pattern(pattern)
    assert bool(compiled.line.search(line)) == bool(re.search(pattern, line))
    assert compiled.line.search(line).group() == re.search(pattern, line).group()


class _TestClock:
    """The clock pattern_search reads, under the test's control: it moves only when the test sets `now`, so how long
    the host takes (a stalled runner, say) cannot use up SEARCH_SECONDS. The time limit's own tests read the real clock."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def perf_counter(self):
        return self.now


@pytest.fixture(autouse=True)
def _test_clock(monkeypatch):
    """Every test in this file is about what a pattern compiles to or matches, not about time, so each reads the
    pattern_search clock from _TestClock, and its caches start empty so that the scans run under that clock."""
    monkeypatch.setattr(pattern_search, "time", _TestClock())
    pattern_search.clear_compiled()
    pattern_search._scanned.cache_clear()
    pattern_search._scanned_literal.cache_clear()


@pytest.fixture(autouse=True)
def _collector_waits():
    """The garbage collector doesn't run by itself during a test of this file. Some of them end at the recursion limit,
    where the clean-up of an object that an earlier test left behind has too little stack left."""
    was_on = gc.isenabled()
    gc.disable()
    yield
    if was_on:
        gc.enable()


def test_the_prepared_patterns_are_held_up_to_a_total_size_as_well_as_a_count(monkeypatch):
    pattern_search.clear_compiled()
    monkeypatch.setattr(pattern_search, "_COMPILED_SIZE", 1000)
    patterns = [f"x{i}a{{100}}" for i in range(20)]  # 104 or 105 each, in two forms
    for pattern in patterns:
        pattern_search.compile_pattern(pattern)
        held = sum(size for _, size in pattern_search._COMPILED.values())
        assert held == pattern_search._compiled_size <= 1000
    assert [key[0] for key in pattern_search._COMPILED] == patterns[-4:]
    big = "y" + "a{400}" * 2  # one pattern past the total on its own is still kept until the next
    pattern_search.compile_pattern(big)
    assert [key[0] for key in pattern_search._COMPILED] == [big]
    pattern_search.clear_compiled()
    assert pattern_search._compiled_size == 0 and not pattern_search._COMPILED



def test_many_large_patterns_in_turn_are_not_all_kept():
    """Thirty different patterns near the size limit, prepared one after another, fit under an address-space ceiling
    that holds only a few of them: neither the prepared-pattern cache nor the regex engine's own cache keeps them all."""
    script = """
import re, sys
sys.path.insert(0, sys.argv[1])
from harness import pattern_search
class StillClock:
    def monotonic(self):
        return 0.0
    perf_counter = monotonic
pattern_search.time = StillClock()  # as in _test_clock: the limit is not what this test checks
pattern_search.compile_pattern(r"\\w")
try:
    import resource
    pages = int(open("/proc/self/statm").read().split()[0])
    ceiling = pages * resource.getpagesize() + 256 * 2**20
    resource.setrlimit(resource.RLIMIT_AS, (ceiling, resource.getrlimit(resource.RLIMIT_AS)[1]))
except (ImportError, OSError, ValueError):
    pass  # Windows has no such ceiling, and macOS no /proc
for i in range(30):
    try:
        pattern_search.compile_pattern("a{%d}" % (99990 - i))
    except BaseException as e:
        print("pattern", i, type(e).__name__, str(e))
        break
else:
    print("all prepared")
"""
    root = str(Path(__file__).resolve().parents[1])
    try:
        done = subprocess.run([sys.executable, "-c", script, root], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        pytest.fail("preparing the patterns ran for more than 120 seconds")
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "all prepared", done.stdout

# A count past what re takes, and nesting deeper than re's parser can recurse.
BAD_COUNT = "a{99999999999999999999}"
DEEP_NESTING = "(" * 1500 + "a" + ")" * 1500
TOO_LARGE = {"a count past what re takes": BAD_COUNT, "nesting too deep": DEEP_NESTING}


@pytest.mark.parametrize("kind", list(TOO_LARGE))
def test_memory_search_and_file_search_give_their_bad_pattern_error_for_a_count_or_nesting_too_large(kind, tmp_path):
    with pytest.raises(ToolError, match="bad regular expression: "):
        _library(tmp_path).memory_search(TOO_LARGE[kind])
    (tmp_path / "notes.txt").write_text("a word here\n", encoding="utf-8")
    with pytest.raises(ToolError, match="bad search pattern: "):  # not searched as text either
        FileOps(tmp_path, context_tokens=32000).search(TOO_LARGE[kind])


@pytest.mark.parametrize(("kind", "message"), [("a count past what re takes", "repetition number is too large"),
                                               ("nesting too deep", "nests too deeply")])
def test_every_tool_says_why_a_count_or_nesting_too_large_is_a_bad_pattern(kind, message, tmp_path):
    _every_tool_refuses(TOO_LARGE[kind], tmp_path, message)


@pytest.mark.parametrize("kind", list(TOO_LARGE))
def test_compiling_a_count_or_nesting_too_large_raises_re_error(kind):
    for compile in (pattern_search.compile_pattern, pattern_search.compile_file_pattern):
        with pytest.raises(re.error):
            compile(TOO_LARGE[kind])


class _LeftBehind:
    """In a cycle of its own, so only the garbage collector clears it. Its clean-up takes a call, and leaves another one
    behind while `going`: whenever the collector runs, there is one to clear."""
    going = False

    def __init__(self, cleared: list[int]):
        self.itself, self.cleared = self, cleared

    def __del__(self):
        self._tidy()

    def _tidy(self):
        self.cleared.append(1)
        if _LeftBehind.going:
            _LeftBehind(self.cleared)


@pytest.fixture
def left_behind(monkeypatch):
    """What an earlier test may leave to the collector, which runs after every few new objects. The list has an entry
    for each that was cleared."""
    cleared: list[int] = []
    thresholds = gc.get_threshold()
    monkeypatch.setattr(_LeftBehind, "going", True)
    _LeftBehind(cleared)
    gc.set_threshold(1)
    try:
        yield cleared
    finally:
        gc.set_threshold(*thresholds)
        _LeftBehind.going = False
        gc.collect()


@pytest.mark.parametrize("compile", [pattern_search.compile_pattern, pattern_search.compile_file_pattern])
def test_nesting_too_deep_is_a_bad_pattern_whatever_is_left_to_the_collector(compile, left_behind):
    """A clean-up near the recursion limit has too little stack left, and pytest's report of that has too little as well:
    it would fail the test that runs just then."""
    with pytest.raises(re.error, match="nests too deeply"):
        compile(DEEP_NESTING)
    assert left_behind == []
    _LeftBehind.going = False
    gc.collect()
    assert left_behind == [1]
