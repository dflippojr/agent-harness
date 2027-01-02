"""Finds the line of each failed test among the locations of a log (`path:line: in name`), for harness/verify.py.

A location fits a failure when one of their paths holds the other, and one of their tests' names holds the other. The
first that fits counts. Each path and each name is looked up once for the whole log, by the characters it ends with.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

END = 8         # how many of its last characters a word is looked up by
# The most steps for one log: this many for each of its characters, but never fewer than LEAST_STEPS. A step is a look for
# an end in a text, for a word with that end, or at a location where a path and a name that fit could meet. At the limit,
# the failures that are left have no line, and no failure has one while the names are still being looked up. They are
# listed all the same.
# Large suites took 0.1 to 8.1 steps for a character. The limit can be reached where very many names or paths are in each
# other, where a part of a name is repeated very often, or where hundreds of very short function names meet very long test
# parameters. For example, of the failed tests test_0, test_1, ... in tests/test_api.py and 10 in such a file of each of
# many packages, all 9,000 had their line with 450 packages, and 10,043 of 12,000 with 600.
STEPS_PER_CHARACTER = 10
LEAST_STEPS = 5_000_000
KEPT = 20       # the steps for a pair that fits, as it takes memory
AGAIN = 3       # the steps for each further place of the pair, as it takes time


class _TooMany(Exception):
    """The steps for this log are used up."""


class _Steps:
    def __init__(self, size: int) -> None:
        self.left = max(LEAST_STEPS, STEPS_PER_CHARACTER * size)

    def take(self, number: int) -> None:
        self.left -= number
        if self.left < 0:
            raise _TooMany


def lines_of(tests: list[tuple[str, str]], locations: list[tuple[str, int, str]], size: int) -> list[int | None]:
    """For each failed test, as (path, name), the line of the first of `locations`, as (path, line, name), that fits.
    None without one, and for those that are left when the steps for a log of `size` characters are used up."""
    at_path: dict[str, int] = {}                # path -> its first location
    at_name: dict[str, dict[str, int]] = {}     # name -> path -> the first location with both
    for n, (path, _line, name) in enumerate(locations):
        at_path.setdefault(path, n)
        at_name.setdefault(name, {}).setdefault(path, n)
    lines: dict[tuple[str, str], int] = {}
    steps = _Steps(size)
    try:
        paths = _fitting({path for path, _name in tests}, at_path, steps)
        names = _fitting({name for _path, name in tests if name}, at_name, steps)
        for path, name in dict.fromkeys(tests):
            fits = []
            near = paths.get(path, set())
            for at in [at_name[other] for other in names.get(name, ())] if name else [at_path]:
                few, many = (at, near) if len(at) < len(near) else (near, at)
                steps.take(1 + len(few))
                fits += [at[other] for other in few if other in many]
            if fits:
                lines[path, name] = locations[min(fits)][1]
    except _TooMany:
        pass
    return [lines.get(test) for test in tests]


def _fitting(words: Iterable[str], others: Iterable[str], steps: _Steps) -> dict[str, set[str]]:
    """For each of `words` with any, those of `others` that it holds or that hold it."""
    fits: dict[str, set[str]] = {}
    for other, word in _inside(others, words, steps):
        fits.setdefault(word, set()).add(other)
    for word, other in _inside(words, others, steps):
        fits.setdefault(word, set()).add(other)
    return fits


def _inside(words: Iterable[str], texts: Iterable[str], steps: _Steps) -> Iterator[tuple[str, str]]:
    """Each (word, text) where the text holds the word, once."""
    known = set(words)
    # The end of a word -> the lengths of the words with that end.
    # Tuples of numbers, which the garbage collection doesn't go through.
    lengths: dict[str, tuple[int, ...]] = {}
    for end, length in {(word[-END:], len(word)) for word in known}:
        lengths[end] = (*lengths.get(end, ()), length)
    sizes = {len(end) for end in lengths}
    for text in texts:
        seen: set[str] = set()
        steps.take(len(text) * len(sizes))
        for size in sizes:
            places: Iterable[int] = range(size, len(text) + 1)
            if size < END:      # the end is the whole word, so one place of it is enough
                places = {end: at for at in places if (end := text[at - size:at]) in lengths}.values()
            for at in places:
                for length in lengths.get(text[at - size:at], ()):
                    steps.take(1)
                    if length <= at:
                        steps.take(length // 32)
                        word = text[at - length:at]
                        if word in seen:
                            steps.take(AGAIN)
                        elif word in known:
                            steps.take(KEPT)
                            seen.add(word)
                            yield word, text
