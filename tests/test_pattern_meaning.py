"""A find or search pattern means what it means to the standard library's re, in every tool that takes one.

Each tool is compared with a reference computed by `re` itself: web_fetch's find and session_read's find count and
place re.finditer(pattern, text, re.IGNORECASE) matches; memory_search (case-insensitive) and the file search tool
(case-sensitive) list the lines re.search accepts. The cases are where another engine's notion of a word character,
a digit, white space, case folding or brace syntax could differ from re's.
"""
from __future__ import annotations

import asyncio
import re
import warnings

import httpx
import pytest

from harness.config import WebConfig
from harness.fileops import FileOps, ToolError
from harness.web_tools import WebTools
from harness_modules.memory_library import service as memory_service
from harness_modules.search.service import find_passages
from test_daemon import make_cfg

CASES = [
    (r"^\w+$", "\u0301"),                 # a combining mark on its own is not a word character to re
    (r"\w", "x\u00b2y"),                    # superscript two
    (r"\w+", "\u00bd and \u2153"),          # vulgar fractions
    (r"^\w+$", "e\u0301"),
    (r"\bfoo\b", "foo\u00b2bar foo\u0301 foo"),
    (r"\B", "ab \u00b2 c"),
    (r"\B", ""),                          # from Python 3.14 re also matches \B in an empty string
    (r"[^\W\d]+", "ab12\u00b2\u0301cd"),
    (r"\s", "a\x1cb\x1fc"),
    (r"\S+$", "a\x1c"),
    (r"\d", "a\U00011de0b7"),
    (r"\D+", "\U00011de0"),
    (r"i", "\u0131 i I \u0130"),
    (r"I", "\u0131"),
    (r"\u0131", "i I"),
    (r"k", "\u212a K k"),
    (r"[a-z]+", "\u212a\u017f\u0131"),
    (r"s", "\u017f S"),
    (r"(?i)STRASSE", "stra\u00dfe strasse"),
    (r"(dog){e<=1}", "dog{e<=1} dg dog"),
    (r"a{,2}b", "aaab a{,2}b"),
    (r"[[:alpha:]]+", "a:b [[:alpha:]] c"),
    (r"(?a)\w+", "\u00e9t\u00e9 x"),
    (r"(?a:\s)", "a\x1cb c"),
    (r"x*", "axxb"),
    (r"", "ab"),
    (r"\b", "ab c"),
    (r"$", "ab"),
    (r"\Z", "ab"),
    (r"^", "ab"),
    (r"(?s:.)", "a\u2028b"),
    (r".", "\u0085\u2028"),
    (r"(a|ab)(c|bcd)(d*)", "abcd"),
    (r"(?P<q>['\"]).*?(?P=q)", "say 'hi' and \"yo\""),
    (r"(?<=\w)\u0301", "e\u0301 \u0301"),
    (r"(?>a+)b", "aaab"),
    (r"a++b", "aaab"),
    (r"(a)?(?(1)b|c)", "ab c"),
    (r"[\u00e0-\u00ff]+", "\u00c0\u00e0\u00ff\u0178"),
    # a scoped type flag replaces the ASCII/Unicode mode it is nested in
    (r"(?a)(?u:\w+)", "\u00e9t\u00e9 x"),
    (r"(?a:\w(?u:\w)\w)", "a\u00e9b a\u00e9\u00e9"),
    (r"(?a)(?u:\b)\u00e9", "x\u00e9 \u00e9"),
    (r"(?a)(?u:[\w]+)", "\u00e9\u00e8"),
    (r"(?a:(?u:(?a:\w)\w))", "a\u00e9 \u00e9a"),
    (r"(?a)(?u:\s)", "a\x85b"),
    (r"(?a)(?u:\d)", "\u0663"),
    (r"(?a)(?iu:\u00e9)", "\u00c9"),
    (r"(?ai)(?u:k)", "\u212a"),
    (r"(?u)(?a:\w+)", "\u00e9x"),
    (r"(?a)\w(?u:\W)", "a\u00e9 a!"),
    (r"(?a)(?u:\B\w)", "\u00e9\u00e9 ab"),
    # re's search filters start positions by the leading set built with the global flags (see start_filter)
    (r"(?a)(?u:\s)*x", "\x85x"),
    (r"(?a)(?u:\s+)", "a\x85 b"),
    (r"(?a)x(?u:\s)", "x\x85"),
    (r"(?a)(?u:\d)?\d", "\u06633"),
    (r"(?a)(?u:[\d\s])", "\u0663 \x85"),
    (r"(?a)(?u:(?a:\w))", "\u00e9a"),
    (r"(?a:(?u:\w))", "\u00e9"),
]


# A back-reference compares text; under case-insensitivity it compares case-folded text, which these tools refuse.
CASE_INSENSITIVE_REFUSED = {r"(?P<q>['\"]).*?(?P=q)"}


def _refused_when_case_insensitive(pattern: str) -> bool:
    return pattern in CASE_INSENSITIVE_REFUSED


def _reference_spans(pattern: str, text: str, context: int = 400, limit: int = 12):
    spans: list[list[int]] = []
    total = 0
    for m in re.finditer(pattern, text, re.IGNORECASE):
        total += 1
        lo, hi = max(0, m.start() - context), min(len(text), m.end() + context)
        if spans and lo <= spans[-1][1]:
            spans[-1][1] = hi
        elif len(spans) < limit:
            spans.append([lo, hi])
    return total, [(lo, hi) for lo, hi in spans]


def _reference_lines(pattern: str, text: str, flags: int) -> list[int]:
    return [n for n, line in enumerate(text.split("\n"), 1) if re.search(pattern, line, flags)]


def _listed_lines(out: str) -> list[int]:
    return [] if out == "no matches" else [int(row.split(":")[1]) for row in out.splitlines() if row.count(":") >= 2]


async def _public(host, port):
    return ["93.184.216.34"]


@pytest.fixture(autouse=True)
def _quiet_nested_set_warnings():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)  # re warns that "[[" may change meaning one day
        yield


@pytest.mark.parametrize(("pattern", "text"), CASES)
def test_session_read_find_counts_and_places_matches_as_re_does(pattern, text):
    if _refused_when_case_insensitive(pattern):
        with pytest.raises(ToolError, match="bad find pattern"):
            find_passages(text, pattern)
        return
    assert find_passages(text, pattern) == _reference_spans(pattern, text)


@pytest.mark.parametrize(("pattern", "text"), CASES)
def test_web_fetch_find_counts_matches_as_re_does(pattern, text):
    if not pattern or text != text.strip():
        pytest.skip("web_fetch strips a page's outer white space, and an empty find pages instead of finding")
    web = WebTools(WebConfig(enabled=True), resolver=_public,
                   transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    if _refused_when_case_insensitive(pattern):
        with pytest.raises(ToolError, match="bad find pattern"):
            asyncio.run(web.web_fetch("https://example.com/page", find=pattern))
        return
    out = asyncio.run(web.web_fetch("https://example.com/page", find=pattern))
    total, spans = _reference_spans(pattern, text)
    if total:
        assert f"({total} matches for {pattern!r}" in out
        for lo, hi in spans:
            assert f"--- characters {lo}-{hi} ---" in out
    else:
        assert "No matches" in out


@pytest.mark.parametrize(("pattern", "text"), CASES)
def test_memory_search_lists_the_lines_re_accepts(pattern, text, tmp_path):
    cfg = make_cfg(tmp_path).memory_library
    cfg.clone_dir = str(tmp_path)
    cfg.categories = ["work"]
    (tmp_path / "categories" / "work").mkdir(parents=True)
    body = f"{text}\nunrelated line\n{text.upper()}\n"
    (tmp_path / "categories" / "work" / "notes.md").write_text(body, encoding="utf-8")
    if _refused_when_case_insensitive(pattern):
        with pytest.raises(ToolError, match="bad regular expression"):
            memory_service.MemoryLibrary(cfg).memory_search(pattern)
        return
    out = memory_service.MemoryLibrary(cfg).memory_search(pattern)
    assert _listed_lines(out) == _reference_lines(pattern, body.removesuffix("\n"), re.IGNORECASE)


@pytest.mark.parametrize(("pattern", "text"), CASES)
def test_file_search_lists_the_lines_re_accepts(pattern, text, tmp_path):
    body = f"{text}\nunrelated line\n{text.upper()}\n"
    (tmp_path / "notes.txt").write_text(body, encoding="utf-8", newline="")
    out = FileOps(tmp_path, context_tokens=32000).search(pattern, max_matches=500)
    assert _listed_lines(out) == _reference_lines(pattern, body.removesuffix("\n"), 0)


def test_a_backreference_in_a_case_insensitive_find_is_refused():
    """A case-insensitive backreference compares case-folded text, which a set of characters cannot express."""
    with pytest.raises(ToolError, match="bad find pattern"):
        find_passages("aA", r"(a)\1")


def test_writing_out_a_case_insensitive_pattern_counts_against_the_time_limit(monkeypatch):
    """Each cased character of a case-insensitive pattern is looked up across all code points once; a pattern of
    many such characters ends in the time limit error rather than running on."""
    from harness import pattern_search
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", 0.05)
    pattern_search._scanned_literal.cache_clear()
    letters = "".join(chr(cp) for cp in range(0x10A0, 0x10C6))  # Georgian capitals: each needs its own lookup
    with pytest.raises(pattern_search.SearchTimeLimit, match="time limit"):
        pattern_search.compile_pattern(letters, ignore_case=True)


def test_a_pattern_that_writes_out_too_long_is_refused_quickly_without_much_memory():
    """Each \\b is written out as lookarounds on the full word set; thousands of them are refused as a bad pattern
    before the text is built, not after. It runs in a child process so that a pattern which is not refused cannot
    hold the test run."""
    import subprocess
    import sys
    from pathlib import Path

    script = """
import re, sys, time, tracemalloc
sys.path.insert(0, sys.argv[1])
from harness import pattern_search
pattern_search.compile_pattern(r"\\w")
tracemalloc.start()
started = time.perf_counter()
try:
    pattern_search.compile_pattern(r"\\b" * 2000)
    outcome = "compiled"
except re.error as e:
    outcome = "refused: " + str(e)
except Exception as e:
    outcome = type(e).__name__ + ": " + str(e)
print(outcome)
print(time.perf_counter() - started)
print(tracemalloc.get_traced_memory()[1])
"""
    root = str(Path(__file__).resolve().parents[1])
    try:
        done = subprocess.run([sys.executable, "-c", script, root], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("compiling the pattern ran for more than 60 seconds")
    outcome, elapsed, peak = done.stdout.strip().splitlines()[-3:]
    assert outcome.startswith("refused:") and "too long" in outcome, outcome
    assert float(elapsed) < 1.0, f"refusing took {float(elapsed):.2f}s"
    assert int(peak) < 16 * 2**20, f"refusing allocated {peak} bytes at its peak"


def test_file_search_reports_a_refused_pattern_instead_of_searching_its_text(tmp_path):
    """Only a pattern re itself cannot compile is searched as literal text; one re accepts but this search refuses
    (a case-insensitive back-reference) is an error, not a silent search for its characters."""
    (tmp_path / "notes.txt").write_text("aA\n(?i)(a)\\1\n", encoding="utf-8")
    files = FileOps(tmp_path, context_tokens=32000)
    with pytest.raises(ToolError, match="back-reference"):
        files.search(r"(?i)(a)\1")
    assert _listed_lines(files.search("(unclosed")) == []  # re refuses it: searched as text, as before
    (tmp_path / "notes.txt").write_text("call(unclosed\n", encoding="utf-8")
    assert _listed_lines(files.search("(unclosed")) == [1]


MULTI_LINE_TEXTS = ["ab\ncd\n", "ab\ncd", "\nab\n\ncd\n\n"]
MULTI_LINE_PATTERNS = [r"ab$", r"cd$", r"cd\Z", r"^cd", r"(?m)^cd$", r"(?m)$", r"\A", r"$", r"\Z", r"^", r".+",
                       r"(?s).+", r"(?m)^$", r"b\n^c", r"(?m)b\n^c", r"\n", r"\s+", r"[^a]+", r"\B", r"\b",
                       r"(?m:^)\w", r"(?-m:^)\w", r"(?ms)^.*?$"]


@pytest.mark.parametrize("text", MULTI_LINE_TEXTS)
@pytest.mark.parametrize("pattern", MULTI_LINE_PATTERNS)
def test_a_find_over_text_of_several_lines_matches_as_re_does(pattern, text):
    assert find_passages(text, pattern) == _reference_spans(pattern, text)


def test_every_written_fragment_counts_against_the_cap_before_regex_compiles(monkeypatch):
    """Group parentheses and other wrappers count too: a pattern of empty groups has no characters to match but
    writes out longer than the cap, and is refused before regex.compile runs (the source length limit and the
    preparation deadline are lifted here so the written-out cap is what decides: re.compile and parsing alone take
    about a second for these 80,000-character patterns)."""
    from harness import pattern_search
    monkeypatch.setattr(pattern_search, "MAX_PATTERN_CHARS", 10**6)
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", 120.0)
    compiled: list[int] = []
    real = pattern_search._compile_regex
    monkeypatch.setattr(pattern_search, "_compile_regex", lambda text: compiled.append(len(text)) or real(text))
    # (re parses an empty (?:) to nothing at all, so it has nothing to write out.)
    for pattern in ("()" * 40000, "(|)" * 30000, "(?=)" * 40000, "(?>)" * 40000, "(?:x){0,1}" * 15000,
                    "()" + "(?(1)|)" * 30000):
        with pytest.raises(re.error, match="too long"):
            pattern_search.compile_pattern(pattern)
    assert compiled == []


def test_writing_out_checks_the_deadline_at_every_node(monkeypatch):
    """A pattern with nothing to look up still stops at the deadline: the check runs at every node, empty ones too."""
    from harness import pattern_search
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", 0.0)
    with pytest.raises(pattern_search.SearchTimeLimit):
        pattern_search.compile_pattern("()" * 100)


LONG_PATTERNS = {"a long comment": "(?#" + "x" * 9000 + ")word", "a long class": "[" + "ab" * 4600 + "]"}


@pytest.mark.parametrize("kind", list(LONG_PATTERNS))
def test_every_tool_refuses_a_pattern_longer_than_the_source_limit(kind, tmp_path):
    pattern = LONG_PATTERNS[kind]
    web = WebTools(WebConfig(enabled=True), resolver=_public,
                   transport=httpx.MockTransport(lambda r: httpx.Response(200, text="a word here")))
    with pytest.raises(ToolError, match="bad find pattern: .*longer than 8192"):
        asyncio.run(web.web_fetch("https://example.com/page", find=pattern))
    with pytest.raises(ToolError, match="bad find pattern: .*longer than 8192"):
        find_passages("a word here", pattern)
    cfg = make_cfg(tmp_path).memory_library
    cfg.clone_dir = str(tmp_path)
    cfg.categories = ["work"]
    (tmp_path / "categories" / "work").mkdir(parents=True)
    (tmp_path / "categories" / "work" / "notes.md").write_text("a word here\n", encoding="utf-8")
    with pytest.raises(ToolError, match="bad regular expression: .*longer than 8192"):
        memory_service.MemoryLibrary(cfg).memory_search(pattern)
    (tmp_path / "notes.txt").write_text("a word here\n", encoding="utf-8")
    with pytest.raises(ToolError, match="bad search pattern: .*longer than 8192"):
        FileOps(tmp_path, context_tokens=32000).search(pattern)


def test_a_long_pattern_is_refused_before_either_engine_compiles(monkeypatch, tmp_path):
    from harness import pattern_search
    assert pattern_search.MAX_PATTERN_CHARS == 8192
    seen: list[int] = []
    real_compile = re.compile
    monkeypatch.setattr(re, "compile", lambda p, *a, **k: seen.append(len(p)) or real_compile(p, *a, **k))
    monkeypatch.setattr(pattern_search, "_compile_regex", lambda text: seen.append(-len(text)))
    with pytest.raises(re.error, match="longer than 8192"):
        pattern_search.compile_pattern("()" * 40000)
    (tmp_path / "notes.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(ToolError, match="longer than 8192"):  # also before file search's own first re.compile
        FileOps(tmp_path, context_tokens=32000).search("(" * 9000)
    assert [n for n in seen if abs(n) > 8192] == []


def test_the_preparation_deadline_covers_re_compile_and_parsing(monkeypatch):
    """The time limit for preparing a pattern starts before re.compile, so a slow parse counts against it."""
    from harness import pattern_search
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", 0.05)
    real_parse = pattern_search.P.parse

    def slow_parse(*args, **kwargs):
        import time
        time.sleep(0.2)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(pattern_search.P, "parse", slow_parse)
    with pytest.raises(pattern_search.SearchTimeLimit):
        pattern_search.compile_pattern("a slow pattern to prepare, used once")
