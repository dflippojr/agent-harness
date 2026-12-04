"""Matching a pattern the model wrote, with a time limit and off the interpreter lock.

web_fetch's find, session_read's find, memory_search and the file search tool all match a regular expression the
model chose against text it did not write. Some patterns take a very long time on some text, and the standard
library's matcher holds the interpreter lock for a whole match, so running it in a worker thread would still hold up
the event loop. These tools match with the `regex` engine instead: it releases the lock while it works
(`concurrent=True`) and stops at a time limit, which the tool reports as a plain error in fixed wording.

`compile_pattern` checks a pattern with `re` first, so a pattern `re` refuses fails as it always did (re.error,
OverflowError or RecursionError, with that cause), and a pattern `re` accepts but `regex` does not is an re.error.
A `Budget` counts only the time spent matching, so a search over many files is not cut short by reading them.
"""
from __future__ import annotations

import re
import time
from collections.abc import Iterator

import regex

from .fileops import ToolError

SEARCH_SECONDS = 2.0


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

    def search(self, rx: regex.Pattern, text: str) -> regex.Match | None:
        started = time.monotonic()
        try:
            return rx.search(text, timeout=self._timeout(), concurrent=True)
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
