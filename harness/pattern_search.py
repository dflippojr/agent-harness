"""Matching a pattern the model wrote, with the standard library's meaning, a time limit, and off the interpreter lock.

web_fetch's find, session_read's find, memory_search and the file search tool all match a regular expression the
model chose against text it did not write. Some patterns take a very long time on some text, and the standard
library's matcher holds the interpreter lock for a whole match, so running it in a worker thread would still hold up
the event loop. These tools match with the `regex` engine instead: it releases the lock while it works
(`concurrent=True`) and stops at a time limit, which the tool reports as a plain error in fixed wording.

What a pattern means is what it means to `re`, which the model writes for. `regex` has its own Unicode tables, word
characters, case folding and extra syntax (fuzzy `{e<=1}`, POSIX classes), so a pattern is never handed to it as
written. `compile_pattern` checks it with `re.compile` (so a pattern `re` refuses fails as it always did, with that
error), parses it with re's own parser, and writes the parse tree out as explicit `regex` syntax in which no part
depends on `regex`'s own definitions:

- every character set, `\\w \\d \\s` and their negations, and every case-insensitive literal becomes an explicit list of
  code point ranges taken from re's own verdict on each code point (cached), so case-insensitivity is built in and
  `regex` runs without IGNORECASE;
- `\\b` and `\\B` become lookarounds on re's word characters; `.`, `^`, `$`, `\\A` and `\\Z` become explicit forms for the
  flags in force where they stand;
- groups, repeats (greedy, lazy, possessive), alternation, lookarounds, atomic groups and conditionals keep their form.

A back-reference under case-insensitivity compares case-folded text, which no set of characters expresses, so it is
refused as a bad pattern; so is any parse node this module does not know. Preparing a pattern (parsing it, compiling it
with re, building the sets and writing it out) counts against the same time limit as matching, and none of it holds
the interpreter lock for long: re builds a set by asking which of all code points it matches, in slices of a few
milliseconds each with the deadline checked between them, and re.compile, which visits every code point of each range
in a set one by one, only sees a pattern whose ranges together span at most MAX_RANGE_POINTS code points. `regex`
compiles a repeat by writing out copies of its body, so nested repeats multiply; it only sees a pattern whose size,
with its repeats unrolled as it unrolls them, is at most MAX_UNROLLED_SIZE. One pattern is prepared at a time, and the
wait for that turn counts against the same time limit.

A pattern too large for the parser's or the compiler's recursion, or with a count past what re takes, is a bad pattern
(re.error) like any other.

A `Budget` counts only the time spent matching, so a search over many files is not cut short by reading them.

`matching_lines` matches line by line. For a pattern whose parse tree uses only constructs that match the same span
within a line as within the whole text (literals, sets, `.`, alternation, plain groups, greedy and lazy repeats,
`^ $ \\b \\B` and back-references, with no inline flags), it first searches the whole text once for candidate lines
and then checks each candidate on its own, which is far cheaper than one time-limited call per line. Anything else
(possessive repeats, atomic groups, lookarounds, conditionals, `\\A \\Z`, inline flags) takes the per-line path.
"""
from __future__ import annotations

import gc
import importlib
import os
import re
import sys
import threading
import time
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Callable, Iterator
from functools import lru_cache
from itertools import accumulate, chain

import regex

from .fileops import FILE_SEARCH_SECONDS, MAX_PATTERN_CHARS, pattern_too_long, search_time_limit
from .fileops import SearchTimeLimit as SearchTimeLimit  # the error a match past its time limit raises

# re's own parser and the case test its compiler uses: the meaning re gives a pattern (private, stable since 3.11)
C = importlib.import_module("re._constants")
P = importlib.import_module("re._parser")
_sre = importlib.import_module("_sre")

SEARCH_SECONDS = 2.0
# file search and memory_search match line by line across a whole workspace or library, and a pattern that needs the
# per-line path costs a few microseconds a line, so 2 s runs out on a workspace of a few hundred thousand lines. The
# event loop stays free either way (the match releases the interpreter lock); this budget only bounds how long their
# worker thread is busy. Past it they give the same time limit error, which asks for a narrower pattern.
# FILE_SEARCH_SECONDS (10 s) comes from harness/fileops.py, which the Mac runner's file search shares.
# The longest a pattern may be once written out (line and whole-text forms together). Each \\b or \\w carries re's
# whole word set (a few thousand characters), and regex.compile takes time and memory in proportion to the text, so
# the cap bounds both; it is checked as each piece is written, before the text is joined.
MAX_WRITTEN_CHARS = 128 * 1024
# The longest pattern a tool takes, MAX_PATTERN_CHARS (8192, from harness/fileops.py), is checked before re.compile
# sees it: the parse and the writing out are linear in it.
# The most code points the ranges of a pattern's sets may span together (the part below U+10000, which re.compile
# visits one by one, about 35 ns each), checked on re's parse tree before re.compile sees the pattern.
MAX_RANGE_POINTS = 1 << 22
_BMP_END = 0xFFFF
# The largest a pattern may be with its repeats unrolled, in parse nodes, where a set counts one more for each item
# (_unrolled_size). regex.compile makes one copy of a repeat's body when the least count is 0 or the count is exactly
# one, and otherwise one more than the least count; the most and an open end add nothing (measured on regex
# 2026.12.10: x{1000000} and x{1000000,} cost the same, x{1,1000000} and x{0,1000000} cost one or two copies). A
# pattern at this size compiles in under 0.1 s, in both of its written forms.
MAX_UNROLLED_SIZE = 100_000
# A position is written out as several nodes (_Writer.at): \\b and \\B as four lookarounds on the word set, ^ and $
# as an alternation or a lookahead. Their sizes follow what each costs regex.compile next to a literal.
_POSITION_SIZE = {C.AT_BOUNDARY: 14, C.AT_NON_BOUNDARY: 14, C.AT_BEGINNING: 6, C.AT_END: 8}
# re builds a set by matching it over all code points, a C call that holds the interpreter lock; it does so a slice at
# a time. A code point the set does not hold is compared with each of its items (about 0.5 ns each), so a slice holds at
# most _SLICE_WORK item comparisons, whatever the slices before it cost; within that bound the size follows how long
# the last slice took, aiming at _SLICE_SECONDS.
_SLICE_FIRST, _SLICE_MOST = 256, 1 << 16
_SLICE_WORK = 2_000_000
_SLICE_SECONDS = 0.002
_CACHED_SET_TEXT = 512  # longer set texts are written out each time rather than kept in the cache
_INLINE_CLASS = 64  # a longer class is defined once per pattern, (?(DEFINE)...) at the end, and called by name
_CATEGORY_TEXT = {C.CATEGORY_DIGIT: r"\d", C.CATEGORY_NOT_DIGIT: r"\D", C.CATEGORY_SPACE: r"\s",
                  C.CATEGORY_NOT_SPACE: r"\S", C.CATEGORY_WORD: r"\w", C.CATEGORY_NOT_WORD: r"\W"}
_SET_FLAGS = re.IGNORECASE | re.ASCII  # the flags that change which code points a set holds
_LINE_SAFE_OPS = {C.LITERAL, C.NOT_LITERAL, C.ANY, C.IN, C.BRANCH, C.SUBPATTERN, C.MAX_REPEAT, C.MIN_REPEAT, C.AT,
                  C.GROUPREF}
_LINE_SAFE_AT = {C.AT_BEGINNING, C.AT_END, C.AT_BOUNDARY, C.AT_NON_BOUNDARY}
_EMPTY_B = sys.version_info >= (3, 14)  # from 3.14 re's \B also matches in an empty string


# DIAGNOSTIC (not for merging): per-step times of a preparation, kept in PREP_TIMINGS and written to stderr when
# HARNESS_PREP_TIMING=1. Each step records its wall time and the preparing thread's own CPU time (wall/cpu).
PREP_TIMINGS: list[dict] = []
_rec_local = threading.local()
_gc_state = {"total": 0.0, "longest": 0.0, "started": 0.0}


def _gc_callback(phase, info):
    if phase == "start":
        _gc_state["started"] = time.perf_counter()
    elif _gc_state["started"]:
        took = time.perf_counter() - _gc_state["started"]
        _gc_state["total"] += took
        _gc_state["longest"] = max(_gc_state["longest"], took)


def _timing_on() -> bool:
    return os.environ.get("HARNESS_PREP_TIMING") == "1"


class _Rec:
    def __init__(self):
        self.started = time.perf_counter()
        self.cpu = time.thread_time()
        self.steps: list[tuple[str, float, float]] = []
        self.extra: dict[str, object] = {"threads": threading.active_count(),
                                         "lock_held_at_entry": _PREPARING.locked()}
        self.gc_total = _gc_state["total"]
        self.deadline_perf: float | None = None
        self.depth = 0


class _Step:
    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        self.wall, self.cpu = time.perf_counter(), time.thread_time()

    def __exit__(self, kind, value, tb):
        rec = getattr(_rec_local, "rec", None)
        if rec is not None:
            rec.steps.append((self.name + ("!" if kind else ""), time.perf_counter() - self.wall,
                              time.thread_time() - self.cpu))


def _rec_begin() -> None:
    if not _timing_on():
        return
    rec = getattr(_rec_local, "rec", None)
    if rec is None:
        if _gc_callback not in gc.callbacks:
            gc.callbacks.append(_gc_callback)
        rec = _rec_local.rec = _Rec()
    rec.depth += 1


def _rec_end(outcome: str) -> None:
    rec = getattr(_rec_local, "rec", None)
    if rec is None:
        return
    rec.depth -= 1
    if rec.depth:
        return
    _rec_local.rec = None
    end = time.perf_counter()
    entry = {"total": end - rec.started, "total_cpu": time.thread_time() - rec.cpu, "outcome": outcome,
             "past_deadline": (end - rec.deadline_perf) if rec.deadline_perf is not None else None,
             "gc": _gc_state["total"] - rec.gc_total, "gc_longest_ever": _gc_state["longest"],
             "steps": rec.steps, **rec.extra}
    PREP_TIMINGS.append(entry)
    print("prep-timing " + format_timing(entry), file=sys.stderr, flush=True)


def _rec_extra(**values) -> None:
    rec = getattr(_rec_local, "rec", None)
    if rec is None:
        return
    for key, value in values.items():
        if key.endswith("_n"):  # summed over the scans of one preparation
            rec.extra[key] = rec.extra.get(key, 0) + value
        elif key.endswith("_s"):  # the most over the scans of one preparation
            rec.extra[key] = max(rec.extra.get(key, 0.0), value)
        else:
            rec.extra[key] = value


def _rec_deadline(deadline_monotonic: float) -> None:
    rec = getattr(_rec_local, "rec", None)
    if rec is not None:
        rec.deadline_perf = time.perf_counter() + (deadline_monotonic - time.monotonic())


def format_timing(entry: dict) -> str:
    steps = " ".join(f"{name}={wall:.3f}/{cpu:.3f}" for name, wall, cpu in entry["steps"])
    extra = " ".join(f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}" for k, v in entry.items()
                     if k not in ("steps", "total", "total_cpu", "outcome", "past_deadline"))
    past = entry["past_deadline"]
    return (f"outcome={entry['outcome']} total={entry['total']:.3f}/{entry['total_cpu']:.3f} "
            f"past_deadline={'-' if past is None else f'{past:.3f}'} | {steps} | {extra}")


def _combine_flags(flags: int, add: int, delete: int) -> int:
    """The flags inside a scoped group, as re's compiler combines them: a type flag (ASCII, UNICODE, LOCALE) added
    there replaces the inherited type rather than joining it."""
    if add & P.TYPE_FLAGS:
        flags &= ~P.TYPE_FLAGS
    return (flags | add) & ~delete


_expired = search_time_limit


class Compiled:
    """A pattern written out for `regex`: `line` has re's meaning; `whole`, when set, finds candidate lines."""

    __slots__ = ("pattern", "line", "whole")

    def __init__(self, pattern: str, line: regex.Pattern, whole: regex.Pattern | None):
        self.pattern, self.line, self.whole = pattern, line, whole


def _esc(cp: int) -> str:
    return f"\\U{cp:08x}"


def _member(cp: int) -> str:
    """A code point, in a class or on its own: as itself when that cannot mean anything else, otherwise escaped."""
    c = chr(cp)
    if cp < 0x80:
        return c if c.isalnum() else _esc(cp)
    return c if c.isprintable() and not 0xD800 <= cp <= 0xDFFF else _esc(cp)


def _class(ranges: list[tuple[int, int]]) -> str:
    if not ranges:
        return "(?!)"
    return "[" + "".join(_member(lo) if lo == hi else f"{_member(lo)}-{_member(hi)}" for lo, hi in ranges) + "]"


@lru_cache(maxsize=1)
def _all_code_points() -> str:
    # Built in slices: one join over all of them is a single call of about 0.1 s that holds the interpreter lock.
    step = 0x10000
    return "".join(["".join(map(chr, range(lo, min(lo + step, sys.maxunicode + 1))))
                    for lo in range(0, sys.maxunicode + 1, step)])


def _scan(set_text: str, flags: int, tick: Callable[[], None]) -> str:
    """The class holding exactly the code points re's `[set_text]` matches under `flags`. re matches it over all code
    points a slice at a time (a bounded amount of work each, whatever the set), and `tick` checks the deadline before
    each."""
    with _Step("scan_re_compile"):
        rx = re.compile(f"[{set_text}]+", flags)
    with _Step("code_points"):
        points = _all_code_points()
    runs: list[list[int]] = []
    items = set_text.count("\\") + 1  # _set_text escapes each item: at least one backslash per item
    most = min(_SLICE_MOST, max(_SLICE_FIRST, _SLICE_WORK // items))
    pos, size = 0, _SLICE_FIRST
    slices, longest, longest_cpu, scan_started = 0, 0.0, 0.0, time.perf_counter()
    try:
        while pos < len(points):
            tick()
            end = min(len(points), pos + size)
            started = time.perf_counter()
            started_cpu = time.thread_time()
            for m in rx.finditer(points, pos, end):
                if runs and runs[-1][1] == m.start() - 1:  # a run that crosses the slice edge
                    runs[-1][1] = m.end() - 1
                else:
                    runs.append([m.start(), m.end() - 1])
            took = time.perf_counter() - started
            slices += 1
            if took > longest:
                longest, longest_cpu = took, time.thread_time() - started_cpu
            pos = end
            if took < _SLICE_SECONDS / 2:
                size = min(size * 2, most)
            elif took > _SLICE_SECONDS * 2:
                size = max(size // 2, _SLICE_FIRST)
    finally:
        _rec_extra(scan_slices_n=slices, scan_longest_slice_s=longest, scan_longest_slice_cpu_s=longest_cpu,
                   scan_loop_s=time.perf_counter() - scan_started, scan_slice_most=most, scan_reached=pos)
    return _class([(lo, hi) for lo, hi in runs])


class _Cache:
    """Classes worked out by _scan, the newest `size` of them. A missing one is worked out outside the lock, under
    the deadline of the preparation that asks for it."""

    def __init__(self, size: int):
        self.size = size
        self.items: OrderedDict[tuple[str, int], str] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, set_text: str, flags: int, tick: Callable[[], None]) -> str:
        key = (set_text, flags)
        with self.lock:
            hit = self.items.get(key)
            if hit is not None:
                self.items.move_to_end(key)
                return hit
        value = _scan(set_text, flags, tick)
        with self.lock:
            self.items[key] = value
            while len(self.items) > self.size:
                self.items.popitem(last=False)
        return value

    def cache_clear(self) -> None:
        with self.lock:
            self.items.clear()


_scanned = _Cache(1024)  # at most 1024 classes of up to a few thousand characters each
_scanned_literal = _Cache(4096)  # the class of each case-insensitive literal, which is a few characters


def _set_text(items) -> tuple[str, bool]:
    """re's text for a parsed set, and whether it holds a category (\\w \\d \\s or a negation)."""
    parts, negate, has_category = [], False, False
    for op, av in items:
        if op is C.NEGATE:
            negate = True
        elif op is C.LITERAL:
            parts.append(_esc(av))
        elif op is C.RANGE:
            parts.append(f"{_esc(av[0])}-{_esc(av[1])}")
        elif op is C.CATEGORY and av in _CATEGORY_TEXT:
            parts.append(_CATEGORY_TEXT[av])
            has_category = True
        else:
            raise _refuse(f"the set item {op}")
    return ("^" if negate else "") + "".join(parts), has_category


def _refuse(what: str) -> re.error:
    return re.error(f"{what} can't be matched with its standard meaning here")


class _Writer:
    """Writes a parse tree out as regex syntax. Every fragment goes through `put`, which counts it against
    MAX_WRITTEN_CHARS and checks the deadline before it is kept, and the fragments are joined only at the end; `tick`
    checks the deadline at every node, empty ones too. A long class is counted once, when it is first defined."""

    def __init__(self, seconds: float, deadline: float):
        self.seconds = seconds
        self.deadline = deadline
        self.written = 0
        self.out: list[str] = []
        self.defined: dict[str, str] = {}
        self.scans: dict[tuple[str, int], str] = {}  # the long sets this preparation worked out, for both forms

    def tick(self) -> None:
        if time.monotonic() > self.deadline:
            raise _expired(self.seconds)

    def count(self, size: int) -> None:
        self.written += size
        if self.written > MAX_WRITTEN_CHARS:
            raise re.error(f"the pattern is too long once written out for matching (more than {MAX_WRITTEN_CHARS} "
                           "characters); use a shorter pattern or fewer \\b, \\w, \\d or \\s")
        self.tick()

    def put(self, *fragments: str) -> None:
        for fragment in fragments:
            self.count(len(fragment))
            self.out.append(fragment)

    def write(self, tree, flags: int, whole: bool) -> str:
        """The pattern text, with each long class defined once after it. The definitions come last, so the groups
        they need are numbered after every group of the pattern, whose numbers stay re's."""
        self.out, self.defined = [], {}
        self.start_filter(tree, flags)
        self.items(tree, flags, whole)
        if self.defined:
            self.put("(?(DEFINE)")
            for text, name in self.defined.items():
                self.out.append(f"(?P<{name}>{text})")  # counted by cls when it was defined
            self.put(")")
        return "".join(self.out)

    def cls(self, text: str) -> str:
        """A class, or a call to its definition when it is long; a definition is counted once, here."""
        if len(text) <= _INLINE_CLASS:
            return text
        name = self.defined.get(text)
        if name is None:
            name = f"_c{len(self.defined)}"
            self.count(len(text) + len(f"(?P<{name}>)"))
            self.defined[text] = name
        return f"(?&{name})"

    def scan(self, set_text: str, flags: int) -> str:
        self.tick()
        flags &= _SET_FLAGS
        if len(set_text) <= _CACHED_SET_TEXT:
            return self.cls(_scanned.get(set_text, flags, self.tick))
        key = (set_text, flags)
        if key not in self.scans:
            self.scans[key] = _scan(set_text, flags, self.tick)
        return self.cls(self.scans[key])

    def literal(self, cp: int, flags: int) -> str:
        self.tick()
        return self.cls(_scanned_literal.get(_esc(cp), flags & _SET_FLAGS, self.tick))

    def word(self, flags: int) -> str:
        return self.scan(r"\w", flags & re.ASCII)

    def items(self, items, flags: int, whole: bool) -> None:
        for op, av in items:
            self.node(op, av, flags, whole)

    def set(self, items, flags: int) -> str:
        text, has_category = _set_text(items)
        return f"[{text}]" if not (has_category or flags & re.IGNORECASE) else self.scan(text, flags)

    def start_filter(self, tree, flags: int) -> None:
        """re's search skips to positions whose character is in the pattern's leading set, and its compiler builds
        that set with the pattern's global flags even when the set sits in a group with another ASCII/Unicode mode
        (re/_compiler.py, _compile_info). Where that differs from the set's own meaning, the same filter goes first
        as a lookahead; elsewhere it adds nothing and is left out."""
        if tree.getwidth()[0] == 0:
            return
        items, inner = tree, flags
        while True:
            self.tick()
            if not len(items):
                return
            op, av = items[0]
            if op is not C.SUBPATTERN:
                break
            inner = _combine_flags(inner, av[1], av[2])
            items = av[3]
        if op is not C.IN or (inner & P.TYPE_FLAGS) == (flags & P.TYPE_FLAGS):
            return
        text, has_category = _set_text(av)
        if not has_category:
            return
        if inner & re.IGNORECASE:  # re builds no filter from a set that holds a cased character
            for item, value in av:
                if item is C.LITERAL and self.cased(value, inner):
                    return
                if item is C.RANGE and (value[1] > 0xFFFF or any(self.cased(cp, inner)
                                                                  for cp in range(value[0], value[1] + 1))):
                    return
        self.put("(?=", self.scan(text, flags & re.ASCII), ")")

    def cased(self, cp: int, flags: int) -> bool:
        if not flags & re.IGNORECASE:
            return False
        return _sre.ascii_iscased(cp) if flags & re.ASCII else _sre.unicode_iscased(cp)

    def at(self, code, flags: int, whole: bool) -> None:
        if code is C.AT_BEGINNING:
            self.put(r"(?:\A|(?<=\n))" if whole or flags & re.MULTILINE else r"\A")
        elif code is C.AT_END:
            self.put(r"(?=\n|\Z)" if whole or flags & re.MULTILINE else r"(?=\n?\Z)")
        elif code is C.AT_BEGINNING_STRING:
            self.put(r"\A")
        elif code is C.AT_END_STRING:
            self.put(r"\Z")
        elif code is C.AT_BOUNDARY:
            w = self.word(flags)
            self.put("(?:(?<=", w, ")(?!", w, ")|(?<!", w, ")(?=", w, "))")
        elif code is C.AT_NON_BOUNDARY:
            w = self.word(flags)
            if not _EMPTY_B:
                self.put(r"(?!\A\Z)")
            self.put("(?:(?<=", w, ")(?=", w, ")|(?<!", w, ")(?!", w, "))")
        else:
            raise _refuse(f"the position {code}")

    def node(self, op, av, flags: int, whole: bool) -> None:
        self.tick()
        if op is C.LITERAL:
            self.put(self.literal(av, flags) if self.cased(av, flags) else _member(av))
        elif op is C.NOT_LITERAL:
            self.put(self.scan("^" + _esc(av), flags) if self.cased(av, flags) else f"[^{_esc(av)}]")
        elif op is C.ANY:
            self.put(f"[{_esc(0)}-{_esc(sys.maxunicode)}]" if flags & re.DOTALL else r"[^\n]")
        elif op is C.IN:
            self.put(self.set(av, flags))
        elif op is C.AT:
            self.at(av, flags, whole)
        elif op is C.GROUPREF:
            if flags & re.IGNORECASE:
                raise _refuse("a back-reference in a case-insensitive search")
            self.put(f"(?:\\g<{av}>)")
        elif op is C.BRANCH:
            self.put("(?:")
            for i, alt in enumerate(av[1]):
                if i:
                    self.put("|")
                self.items(alt, flags, whole)
            self.put(")")
        elif op is C.SUBPATTERN:
            group, add, delete, sub = av
            self.put("(" if group is not None else "(?:")
            self.items(sub, _combine_flags(flags, add, delete), whole)
            self.put(")")
        elif op in (C.MAX_REPEAT, C.MIN_REPEAT, C.POSSESSIVE_REPEAT):
            lo, hi, sub = av
            self.put("(?:")
            self.items(sub, flags, whole)
            count = f"{{{lo},}}" if hi == C.MAXREPEAT else f"{{{lo},{hi}}}"
            self.put(")", count, {C.MAX_REPEAT: "", C.MIN_REPEAT: "?", C.POSSESSIVE_REPEAT: "+"}[op])
        elif op in (C.ASSERT, C.ASSERT_NOT):
            direction, sub = av
            kind = ("=" if op is C.ASSERT else "!") if direction > 0 else ("<=" if op is C.ASSERT else "<!")
            self.put(f"(?{kind}")
            self.items(sub, flags, whole)
            self.put(")")
        elif op is C.ATOMIC_GROUP:
            self.put("(?>")
            self.items(av, flags, whole)
            self.put(")")
        elif op is C.GROUPREF_EXISTS:
            group, yes, no = av
            self.put(f"(?({group})")
            self.items(yes, flags, whole)
            if no is not None:
                self.put("|")
                self.items(no, flags, whole)
            self.put(")")
        else:
            raise _refuse(f"the construct {op}")


def _line_safe(items) -> bool:
    """Whether every node matches the same span within a line as within the whole text (module docstring)."""
    for op, av in items:
        if op not in _LINE_SAFE_OPS:
            return False
        if op is C.AT and av not in _LINE_SAFE_AT:
            return False
        if op is C.SUBPATTERN and (av[1] or av[2] or not _line_safe(av[3])):
            return False
        if op is C.BRANCH and not all(_line_safe(alt) for alt in av[1]):
            return False
        if op in (C.MAX_REPEAT, C.MIN_REPEAT) and not _line_safe(av[2]):
            return False
    return True


def _range_points(tree) -> int:
    """How many code points below U+10000 the ranges in the sets of a parse tree span together."""
    total, pending = 0, [tree]
    while pending:
        for op, av in pending.pop():
            if op is C.IN:
                total += sum(min(item[1], _BMP_END) - item[0] + 1
                             for kind, item in av if kind is C.RANGE and item[0] <= _BMP_END)
            elif op is C.SUBPATTERN:
                pending.append(av[3])
            elif op is C.BRANCH:
                pending.extend(av[1])
            elif op in (C.MAX_REPEAT, C.MIN_REPEAT, C.POSSESSIVE_REPEAT):
                pending.append(av[2])
            elif op in (C.ASSERT, C.ASSERT_NOT):
                pending.append(av[1])
            elif op is C.ATOMIC_GROUP:
                pending.append(av)
            elif op is C.GROUPREF_EXISTS:
                pending.extend(branch for branch in av[1:] if branch is not None)
    return total


def _copies(lo: int, hi: int) -> int:
    """How many copies of a repeat's body regex.compile makes (MAX_UNROLLED_SIZE)."""
    return 1 if lo == 0 or hi == 1 else lo + 1


def _unrolled_size(tree) -> int:
    """The size of a parse tree with its repeats unrolled as regex.compile unrolls them: one for each node, one more
    for each item of a set, and a repeat's body times _copies. Past MAX_UNROLLED_SIZE it stops counting and gives
    MAX_UNROLLED_SIZE + 1. Iterative, so a deep tree costs no recursion."""
    over = MAX_UNROLLED_SIZE + 1
    stack = [[iter(tree), 1, 0]]  # each: the nodes of one list, what its size is multiplied by, its size so far
    while True:
        frame = stack[-1]
        node = next(frame[0], None)
        if node is None:
            stack.pop()
            size = frame[1] * frame[2]
            if not stack:
                return min(size, over)
            stack[-1][2] += size
            if stack[-1][2] > MAX_UNROLLED_SIZE:  # a size never shrinks on its way up
                return over
            continue
        op, av = node
        frame[2] += _POSITION_SIZE.get(av, 1) if op is C.AT else 1
        child, times = None, 1
        if op is C.IN:
            frame[2] += len(av)
        elif op is C.SUBPATTERN:
            child = av[3]
        elif op is C.BRANCH:
            child = chain.from_iterable(av[1])
        elif op in (C.MAX_REPEAT, C.MIN_REPEAT, C.POSSESSIVE_REPEAT):
            child, times = av[2], _copies(av[0], av[1])
        elif op in (C.ASSERT, C.ASSERT_NOT):
            child = av[1]
        elif op is C.ATOMIC_GROUP:
            child = av
        elif op is C.GROUPREF_EXISTS:
            child = chain.from_iterable(branch for branch in av[1:] if branch is not None)
        if frame[2] > MAX_UNROLLED_SIZE:
            return over
        if child is not None:
            stack.append([iter(child), times, 0])


def _check_tree(tree) -> None:
    """re.error for a parse tree whose set ranges span more than MAX_RANGE_POINTS code points, or whose size with its
    repeats unrolled is over MAX_UNROLLED_SIZE; for any other, re.compile and regex.compile are quick."""
    if _range_points(tree) > MAX_RANGE_POINTS:
        raise re.error(f"the character ranges in the pattern span more than {MAX_RANGE_POINTS} characters; "
                       "use fewer or narrower ranges")
    if _unrolled_size(tree) > MAX_UNROLLED_SIZE:
        raise re.error(f"the pattern is too large once its repeats are unrolled (more than {MAX_UNROLLED_SIZE} "
                       "parts); use smaller repeat counts or fewer nested repeats")


def _parse(pattern: str, flags: int):
    """re's parse tree of `pattern` (re's errors for a pattern it refuses), checked by _check_tree."""
    tree = P.parse(pattern, flags)
    _check_tree(tree)
    return tree


def _bad_pattern(error: OverflowError | RecursionError) -> re.error:
    """The bad pattern error for a count past what re takes (OverflowError) or nesting past the parser's or the
    compiler's recursion (RecursionError)."""
    if isinstance(error, RecursionError):
        return re.error("the pattern nests too deeply; use fewer nested groups")
    return re.error(str(error) or "a repeat count in the pattern is too large")


def _compile_regex(text: str) -> regex.Pattern:
    """`text` compiled by regex, which keeps no copy of its own: _COMPILED alone decides what stays."""
    try:
        return regex.compile(text, regex.VERSION0, cache_pattern=False)
    except Exception as e:  # noqa: BLE001 - a form the engine refuses (a count too large) is a bad pattern
        raise re.error(f"the pattern can't be matched here: {e}") from e


# The patterns prepared lately, with each one's unrolled size times the forms compiled: at most _COMPILED_ENTRIES of
# them, and at most _COMPILED_SIZE in all (the newest is always kept). That is one limit's worth: a pattern near
# MAX_UNROLLED_SIZE, in two forms, is kept only while it is the newest; ordinary patterns are a few hundred at most.
_COMPILED: OrderedDict[tuple[str, int], tuple[Compiled, int]] = OrderedDict()
_COMPILED_ENTRIES = 64
_COMPILED_SIZE = MAX_UNROLLED_SIZE
_compiled_size = 0
_COMPILED_LOCK = threading.Lock()
# One pattern is prepared at a time, whichever threads ask (the tools prepare in the default worker pool): a pattern
# near the size limit takes a large share of the process's resident size while regex compiles it. Waiting for the
# turn counts against the call's own preparation time limit. Only preparing takes a turn; matching does not.
_PREPARING = threading.Lock()


def check_length(pattern: str, limit: int | None = None) -> None:
    """re.error for a pattern longer than MAX_PATTERN_CHARS (or `limit`), before anything compiles it."""
    limit = MAX_PATTERN_CHARS if limit is None else limit
    if len(pattern) > limit:
        raise pattern_too_long()


def _prepare(pattern: str, flags: int, seconds: float, deadline: float) -> tuple[Compiled, int]:
    """The compiled pattern and its size for the cache (its unrolled size for each form compiled). Parsing,
    re.compile and writing out count against `deadline`, as the wait for the turn to prepare did."""
    writer = _Writer(seconds, deadline)
    with _Step("parse"):
        tree = P.parse(pattern, flags)
    with _Step("check_tree"):
        _check_tree(tree)
    writer.tick()
    with _Step("re_compile"):
        re.compile(pattern, flags)  # the errors re gives only once it has parsed a pattern (a look-behind's width)
    writer.tick()
    base = tree.state.flags
    with _Step("write_line"):
        line_text = writer.write(tree, base, whole=False)
    inline_flags = (base ^ flags) & ~re.UNICODE
    with _Step("write_whole"):
        whole_text = writer.write(tree, base, whole=True) if not inline_flags and _line_safe(tree) else None
    # Both texts are written (and counted against the cap) before either is compiled.
    with _Step("regex_compile_line"):
        line_rx = _compile_regex(line_text)
    with _Step("regex_compile_whole"):
        whole_rx = _compile_regex(whole_text) if whole_text else None
    compiled = Compiled(pattern, line_rx, whole_rx)
    return compiled, _unrolled_size(tree) * (2 if whole_text else 1)


def compile_pattern(pattern: str, ignore_case: bool = False, escaped: bool = False) -> Compiled:
    """`pattern` with re's meaning, ready for Budget and matching_lines. Raises re.error for a pattern longer than
    MAX_PATTERN_CHARS (checked first; twice that for a pattern re.escape made from one within it), what re.compile
    raises for a pattern re refuses, re.error for one this module refuses, and SearchTimeLimit if preparing it
    (re.compile, parsing and writing out) runs past SEARCH_SECONDS. A count past what re takes, or nesting too deep to
    parse or compile, is re.error too."""
    _rec_begin()
    outcome = "error"
    try:
        result = _compile_pattern(pattern, ignore_case, escaped)
        outcome = "prepared"
        return result
    except SearchTimeLimit:
        outcome = "time_limit"
        raise
    except re.error:
        outcome = "bad_pattern"
        raise
    except (OverflowError, RecursionError) as e:
        outcome = "bad_pattern"
        raise _bad_pattern(e) from e
    finally:
        _rec_end(outcome)


def _compile_pattern(pattern: str, ignore_case: bool, escaped: bool) -> Compiled:
    global _compiled_size
    check_length(pattern, 2 * MAX_PATTERN_CHARS if escaped else None)
    flags = re.IGNORECASE if ignore_case else 0
    key = (pattern, flags)
    with _COMPILED_LOCK:
        hit = _COMPILED.get(key)
        if hit is not None:
            _COMPILED.move_to_end(key)
            _rec_extra(cache_hit=True)
            return hit[0]
    seconds = SEARCH_SECONDS
    deadline = time.monotonic() + seconds
    _rec_deadline(deadline)
    with _Step("lock_wait"):
        got = _PREPARING.acquire(timeout=max(0.0, deadline - time.monotonic()))
    if not got:
        raise _expired(seconds)
    try:  # the cache is updated before the next preparation starts, so what it lets go is gone by then
        with _COMPILED_LOCK:
            hit = _COMPILED.get(key)  # prepared by another thread while this one waited
            if hit is not None:
                _COMPILED.move_to_end(key)
                return hit[0]
        compiled, size = _prepare(pattern, flags, seconds, deadline)
        with _Step("cache_update"), _COMPILED_LOCK:
            old = _COMPILED.pop(key, None)
            _compiled_size += size - (old[1] if old else 0)
            _COMPILED[key] = (compiled, size)
            while len(_COMPILED) > 1 and (len(_COMPILED) > _COMPILED_ENTRIES or _compiled_size > _COMPILED_SIZE):
                _compiled_size -= _COMPILED.popitem(last=False)[1][1]
    finally:
        _PREPARING.release()
    return compiled


def clear_compiled() -> None:
    """Forget every prepared pattern."""
    global _compiled_size
    with _COMPILED_LOCK:
        _COMPILED.clear()
        _compiled_size = 0


def compile_file_pattern(pattern: str) -> Compiled:
    """File search's pattern: `pattern` with re's meaning, or its text as written when re refuses it (a ToolError
    caller says so). Raises re.error for a pattern longer than MAX_PATTERN_CHARS or one this module refuses, and
    SearchTimeLimit as compile_pattern does, and re.error for a count past what re takes or nesting too deep to parse
    or compile (not searched as text). re only sees the pattern after the checks that keep its work short."""
    _rec_begin()
    outcome = "error"
    try:
        result = _compile_file_pattern(pattern)
        outcome = "prepared"
        return result
    except SearchTimeLimit:
        outcome = "time_limit"
        raise
    except re.error:
        outcome = "bad_pattern"
        raise
    except (OverflowError, RecursionError) as e:
        outcome = "bad_pattern"
        raise _bad_pattern(e) from e
    finally:
        _rec_end(outcome)


def _compile_file_pattern(pattern: str) -> Compiled:
    check_length(pattern)
    try:
        with _Step("file_parse"):
            tree = P.parse(pattern, 0)
    except re.error:
        return compile_pattern(re.escape(pattern), escaped=True)
    with _Step("file_check_tree"):
        _check_tree(tree)
    try:
        with _Step("file_re_compile"):
            re.compile(pattern)
    except re.error:
        return compile_pattern(re.escape(pattern), escaped=True)
    return compile_pattern(pattern)


class LineSearch:
    """File search's matcher on the Server (harness.fileops.FileOps takes it by default): compile_file_pattern, then
    matching_lines under one Budget.for_files for the whole search."""

    def __init__(self, pattern: str):
        self.compiled = compile_file_pattern(pattern)
        self.budget = Budget.for_files()

    def lines(self, lines: list[str]) -> Iterator[int]:
        return matching_lines(self.compiled, lines, self.budget)

    def close(self) -> None:
        """Nothing to release."""


class Budget:
    """The matching time one tool call may use (SEARCH_SECONDS, or FILE_SEARCH_SECONDS through for_files, read when
    the call starts)."""

    def __init__(self, seconds: float | None = None):
        self.seconds = SEARCH_SECONDS if seconds is None else seconds
        self.left = self.seconds

    @classmethod
    def for_files(cls) -> Budget:
        """The budget of a search over many files (FILE_SEARCH_SECONDS, read when the call starts)."""
        return cls(FILE_SEARCH_SECONDS)

    def _timeout(self) -> float:
        if self.left <= 0:
            raise _expired(self.seconds)
        return self.left

    def search(self, rx: regex.Pattern, text: str, pos: int = 0) -> regex.Match | None:
        started = time.monotonic()
        try:
            return rx.search(text, pos, timeout=self._timeout(), concurrent=True)
        except TimeoutError:
            self.left = 0
            raise _expired(self.seconds) from None
        finally:
            self.left -= time.monotonic() - started

    def finditer(self, rx: regex.Pattern, text: str) -> Iterator[regex.Match]:
        """Every match in order. The time between matches counts too, so the caller's work per match is bounded."""
        started = time.monotonic()
        try:
            for m in rx.finditer(text, timeout=self._timeout(), concurrent=True):
                if time.monotonic() - started >= self.left:
                    raise _expired(self.seconds)
                yield m
        except TimeoutError:
            raise _expired(self.seconds) from None
        finally:
            self.left -= time.monotonic() - started


def matching_lines(compiled: Compiled, lines: list[str], budget: Budget) -> Iterator[int]:
    """The indexes of the lines re.search(pattern, line) matches, in order. `lines` hold no LF (split_file_lines)."""
    if compiled.whole is None:
        for i, line in enumerate(lines):
            if budget.search(compiled.line, line):
                yield i
        return
    text = "\n".join(lines)
    starts = [0, *accumulate(len(line) + 1 for line in lines)][:len(lines)]
    pos = 0
    while lines:
        m = budget.search(compiled.whole, text, pos)
        if m is None:
            return
        i = bisect_right(starts, m.start()) - 1
        if budget.search(compiled.line, lines[i]):
            yield i
        if i + 1 >= len(lines):
            return
        pos = starts[i + 1]


def find_passages(text: str, pattern: str, context: int = 400, limit: int = 12) -> tuple[int, list[tuple[int, int]]]:
    """(total matches, merged (start, end) spans around the first `limit` of them), case-insensitive. A pattern that
    does not compile raises what compile_pattern raises; one that runs past the time limit raises SearchTimeLimit."""
    rx = compile_pattern(pattern, ignore_case=True).line
    spans: list[list[int]] = []
    total = 0
    for m in Budget().finditer(rx, text):
        total += 1
        lo, hi = max(0, m.start() - context), min(len(text), m.end() + context)
        if spans and lo <= spans[-1][1]:
            spans[-1][1] = hi
        elif len(spans) < limit:
            spans.append([lo, hi])
    return total, [(lo, hi) for lo, hi in spans]
