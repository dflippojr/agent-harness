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
refused as a bad pattern; so is any parse node this module does not know. Building the sets counts against the same
time limit as matching.

A `Budget` counts only the time spent matching, so a search over many files is not cut short by reading them.

`matching_lines` matches line by line. For a pattern whose parse tree uses only constructs that match the same span
within a line as within the whole text (literals, sets, `.`, alternation, plain groups, greedy and lazy repeats,
`^ $ \\b \\B` and back-references, with no inline flags), it first searches the whole text once for candidate lines
and then checks each candidate on its own, which is far cheaper than one time-limited call per line. Anything else
(possessive repeats, atomic groups, lookarounds, conditionals, `\\A \\Z`, inline flags) takes the per-line path.
"""
from __future__ import annotations

import importlib
import re
import sys
import threading
import time
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Iterator
from functools import lru_cache
from itertools import accumulate

import regex

from .fileops import ToolError

# re's own parser and the case test its compiler uses: the meaning re gives a pattern (private, stable since 3.11)
C = importlib.import_module("re._constants")
P = importlib.import_module("re._parser")
_sre = importlib.import_module("_sre")

SEARCH_SECONDS = 2.0
# file search and memory_search match line by line across a whole workspace or library, and a pattern that needs the
# per-line path costs a few microseconds a line, so 2 s runs out on a workspace of a few hundred thousand lines. The
# event loop stays free either way (the match releases the interpreter lock); this budget only bounds how long their
# worker thread is busy. Past it they give the same time limit error, which asks for a narrower pattern.
FILE_SEARCH_SECONDS = 10.0
# The longest a pattern may be once written out (line and whole-text forms together). Each \\b or \\w carries re's
# whole word set (a few thousand characters), and regex.compile takes time and memory in proportion to the text, so
# the cap bounds both; it is checked as each piece is written, before the text is joined.
MAX_WRITTEN_CHARS = 128 * 1024
# The longest pattern a tool takes, checked before re.compile sees it: the parse and the writing out are linear in it.
MAX_PATTERN_CHARS = 8192
_CACHED_SET_TEXT = 512  # longer set texts are written out each time rather than kept in the cache
_INLINE_CLASS = 64  # a longer class is defined once per pattern, (?(DEFINE)...) at the end, and called by name
_CATEGORY_TEXT = {C.CATEGORY_DIGIT: r"\d", C.CATEGORY_NOT_DIGIT: r"\D", C.CATEGORY_SPACE: r"\s",
                  C.CATEGORY_NOT_SPACE: r"\S", C.CATEGORY_WORD: r"\w", C.CATEGORY_NOT_WORD: r"\W"}
_SET_FLAGS = re.IGNORECASE | re.ASCII  # the flags that change which code points a set holds
_LINE_SAFE_OPS = {C.LITERAL, C.NOT_LITERAL, C.ANY, C.IN, C.BRANCH, C.SUBPATTERN, C.MAX_REPEAT, C.MIN_REPEAT, C.AT,
                  C.GROUPREF}
_LINE_SAFE_AT = {C.AT_BEGINNING, C.AT_END, C.AT_BOUNDARY, C.AT_NON_BOUNDARY}
_EMPTY_B = sys.version_info >= (3, 14)  # from 3.14 re's \B also matches in an empty string


def _combine_flags(flags: int, add: int, delete: int) -> int:
    """The flags inside a scoped group, as re's compiler combines them: a type flag (ASCII, UNICODE, LOCALE) added
    there replaces the inherited type rather than joining it."""
    if add & P.TYPE_FLAGS:
        flags &= ~P.TYPE_FLAGS
    return (flags | add) & ~delete


class SearchTimeLimit(ToolError):
    """A match ran past its time limit."""


def _expired(seconds: float) -> SearchTimeLimit:
    return SearchTimeLimit(f"the pattern ran past its time limit ({seconds:g} seconds of matching); "
                           "use a simpler or more specific pattern")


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


def _scan(set_text: str, flags: int) -> str:
    """The class holding exactly the code points re's `[set_text]` matches under `flags`."""
    rx = re.compile(f"[{set_text}]+", flags)
    return _class([(m.start(), m.end() - 1) for m in rx.finditer(_all_code_points())])


_scanned = lru_cache(maxsize=1024)(_scan)  # at most 1024 classes of a few thousand characters each


@lru_cache(maxsize=4096)
def _scanned_literal(cp: int, flags: int) -> str:
    """The class holding exactly the code points re matches with the one-character pattern chr(cp) under `flags`."""
    rx = re.compile(re.escape(chr(cp)), flags)
    points = [m.start() for m in rx.finditer(_all_code_points())]
    return _class([(point, point) for point in points])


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
        return self.cls(_scanned(set_text, flags) if len(set_text) <= _CACHED_SET_TEXT else _scan(set_text, flags))

    def literal(self, cp: int, flags: int) -> str:
        self.tick()
        return self.cls(_scanned_literal(cp, flags & _SET_FLAGS))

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


def _compile_regex(text: str) -> regex.Pattern:
    try:
        return regex.compile(text, regex.VERSION0)
    except Exception as e:  # noqa: BLE001 - a form the engine refuses (a count too large) is a bad pattern
        raise re.error(f"the pattern can't be matched here: {e}") from e


_COMPILED: OrderedDict[tuple[str, int], Compiled] = OrderedDict()  # at most 64 entries of MAX_WRITTEN_CHARS
_COMPILED_ENTRIES = 64
_COMPILED_LOCK = threading.Lock()


def check_length(pattern: str, limit: int | None = None) -> None:
    """re.error for a pattern longer than MAX_PATTERN_CHARS (or `limit`), before anything compiles it."""
    limit = MAX_PATTERN_CHARS if limit is None else limit
    if len(pattern) > limit:
        raise re.error(f"the pattern is longer than {MAX_PATTERN_CHARS} characters; use a shorter pattern")


def _prepare(pattern: str, flags: int, seconds: float) -> Compiled:
    deadline = time.monotonic() + seconds  # re.compile, parsing and writing out all count
    re.compile(pattern, flags)
    writer = _Writer(seconds, deadline)
    writer.tick()
    tree = P.parse(pattern, flags)
    writer.tick()
    base = tree.state.flags
    line_text = writer.write(tree, base, whole=False)
    inline_flags = (base ^ flags) & ~re.UNICODE
    whole_text = writer.write(tree, base, whole=True) if not inline_flags and _line_safe(tree) else None
    # Both texts are written (and counted against the cap) before either is compiled.
    return Compiled(pattern, _compile_regex(line_text), _compile_regex(whole_text) if whole_text else None)


def compile_pattern(pattern: str, ignore_case: bool = False, escaped: bool = False,
                    budget: Budget | None = None) -> Compiled:
    """`pattern` with re's meaning, ready for Budget and matching_lines. Raises re.error for a pattern longer than
    MAX_PATTERN_CHARS (checked first; twice that for a pattern re.escape made from one within it), what re.compile
    raises for a pattern re refuses, re.error for one this module refuses, and SearchTimeLimit if preparing it
    (re.compile, parsing and writing out) runs past SEARCH_SECONDS, or past what `budget` has left: preparing then
    counts against `budget`, as matching does (a cached pattern costs nothing)."""
    check_length(pattern, 2 * MAX_PATTERN_CHARS if escaped else None)
    flags = re.IGNORECASE if ignore_case else 0
    key = (pattern, flags)
    with _COMPILED_LOCK:
        hit = _COMPILED.get(key)
        if hit is not None:
            _COMPILED.move_to_end(key)
            return hit
    if budget is None:
        compiled = _prepare(pattern, flags, SEARCH_SECONDS)
    else:
        started = time.monotonic()
        try:
            compiled = _prepare(pattern, flags, budget._timeout())
        finally:
            budget.spend(time.monotonic() - started)
        budget.check()  # compiling the written-out pattern has no deadline check of its own
    with _COMPILED_LOCK:
        _COMPILED[key] = compiled
        while len(_COMPILED) > _COMPILED_ENTRIES:
            _COMPILED.popitem(last=False)
    return compiled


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

    def remaining(self) -> float:
        return max(0.0, self.left)

    def check(self) -> None:
        """SearchTimeLimit if no time is left (before work such as preparing a pattern)."""
        self._timeout()

    def spend(self, seconds: float) -> None:
        """Count work other than matching (preparing a pattern) against this budget."""
        self.left -= seconds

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


class Deadline(Budget):
    """A Budget that counts wall-clock time from its creation (SEARCH_SECONDS, read then): waiting and matching
    both count. A policy decision has one (harness/policy_checks.py)."""

    def __init__(self, seconds: float | None = None):
        super().__init__(seconds)
        self.deadline = time.monotonic() + self.seconds

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def expired(self) -> SearchTimeLimit:
        return _expired(self.seconds)

    def _timeout(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise _expired(self.seconds)
        return left

    def spend(self, seconds: float) -> None:
        """Nothing to add: the deadline already counts all elapsed time."""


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
