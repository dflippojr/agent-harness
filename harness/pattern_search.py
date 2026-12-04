"""Matching a pattern the model wrote, with a time limit and off the interpreter lock.

web_fetch's find, session_read's find, memory_search and the file search tool all match a regular expression the
model chose against text it did not write. Some patterns take a very long time on some text, and the standard
library's matcher holds the interpreter lock for a whole match, so running it in a worker thread would still hold up
the event loop. These tools match with the `regex` engine instead: it releases the lock while it works
(`concurrent=True`) and stops at a time limit, which the tool reports as a plain error in fixed wording.

`compile_pattern` checks a pattern with `re` first, so a pattern `re` refuses fails as it always did (re.error,
OverflowError or RecursionError, with that cause), and a pattern `re` accepts but `regex` does not is an re.error.
A `Budget` counts only the time spent matching, so a search over many files is not cut short by reading them.

`matching_lines` finds the lines a pattern matches without one engine call per line (each call with a time limit
costs far more than a stdlib match): it searches the whole text in multiline mode for candidates and checks each
candidate line on its own. A per-line match is also a whole-text match unless the pattern can look past a line's
edges (\\A, \\Z, \\z, \\G or a lookaround), so those patterns are matched line by line instead.
"""
from __future__ import annotations

import re
import time
from bisect import bisect_right
from collections.abc import Iterator
from itertools import accumulate

import regex

from .fileops import ToolError

SEARCH_SECONDS = 2.0
# Pattern text that can make a match depend on what lies past a line's edges; a backslash pair before it only makes
# the check stricter than needed, never looser.
_EDGE_SENSITIVE = ("\\A", "\\Z", "\\z", "\\G", "(?=", "(?!", "(?<=", "(?<!")


class SearchTimeLimit(ToolError):
    """A match ran past its time limit."""


def compile_pattern(pattern: str, ignore_case: bool = False) -> regex.Pattern:
    re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    try:
        return regex.compile(pattern, regex.VERSION0 | (regex.IGNORECASE if ignore_case else 0))
    except Exception as e:  # noqa: BLE001 - any refusal by the second engine is a bad pattern
        raise re.error(str(e)) from e


class Budget:
    """The matching time one tool call may use (SEARCH_SECONDS, read when the call starts)."""

    def __init__(self, seconds: float | None = None):
        self.seconds = SEARCH_SECONDS if seconds is None else seconds
        self.left = self.seconds

    def _expired(self) -> SearchTimeLimit:
        return SearchTimeLimit(f"the pattern ran past its time limit ({self.seconds:g} seconds of matching); "
                               "use a simpler or more specific pattern")

    def _timeout(self) -> float:
        if self.left <= 0:
            raise self._expired()
        return self.left

    def search(self, rx: regex.Pattern, text: str, pos: int = 0) -> regex.Match | None:
        started = time.monotonic()
        try:
            return rx.search(text, pos, timeout=self._timeout(), concurrent=True)
        except TimeoutError:
            self.left = 0
            raise self._expired() from None
        finally:
            self.left -= time.monotonic() - started

    def finditer(self, rx: regex.Pattern, text: str) -> Iterator[regex.Match]:
        """Every match in order. The time between matches counts too, so the caller's work per match is bounded."""
        started = time.monotonic()
        try:
            for m in rx.finditer(text, timeout=self._timeout(), concurrent=True):
                if time.monotonic() - started >= self.left:
                    raise self._expired()
                yield m
        except TimeoutError:
            raise self._expired() from None
        finally:
            self.left -= time.monotonic() - started


def matching_lines(rx: regex.Pattern, lines: list[str], budget: Budget) -> Iterator[int]:
    """The indexes of the lines `rx.search(line)` matches, in order. `lines` hold no LF (split_file_lines)."""
    if any(token in rx.pattern for token in _EDGE_SENSITIVE):
        for i, line in enumerate(lines):
            if budget.search(rx, line):
                yield i
        return
    whole = regex.compile(rx.pattern, rx.flags | regex.MULTILINE)
    text = "\n".join(lines)
    starts = [0, *accumulate(len(line) + 1 for line in lines)][:len(lines)]
    pos = 0
    while lines:
        m = budget.search(whole, text, pos)
        if m is None:
            return
        i = bisect_right(starts, m.start()) - 1
        if budget.search(rx, lines[i]):
            yield i
        if i + 1 >= len(lines):
            return
        pos = starts[i + 1]


def find_passages(text: str, pattern: str, context: int = 400, limit: int = 12) -> tuple[int, list[tuple[int, int]]]:
    """(total matches, merged (start, end) spans around the first `limit` of them), case-insensitive. A pattern that
    does not compile raises what compile_pattern raises; one that runs past the time limit raises SearchTimeLimit."""
    rx = compile_pattern(pattern, ignore_case=True)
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
