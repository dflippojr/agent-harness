"""Checks for values that decode, or look, fine and that a later step can't take: numbers written as text, a session's
metadata nested too deep for the answers that show it, and, in what a runner says about itself, numbers that JSON or
64 bits can't hold. Each is refused where it comes in, before anything is stored."""
from __future__ import annotations

import sys
from collections.abc import Iterator
from typing import Annotated, Any

from pydantic import Field

NUMBER_DIGITS = 18            # any number this long fits the database's 64-bit integers
LARGEST_POSITION = 2**53 - 1  # the largest whole number every JSON reader keeps exact

# The levels that pydantic's serializer writes into an answer: RECURSION_GUARD_LIMIT in src/recursion_guard.rs of
# pydantic-core. A value inside the innermost object or list counts as a level too.
WINDOWS_ANSWER_LEVELS = 99
ANSWER_LEVELS = WINDOWS_ANSWER_LEVELS if sys.platform == "win32" else 255
METADATA_LEVELS = 64        # objects and lists open at once in a new session's metadata, itself included: the same on
                            # every system, and less than a Server on Windows can answer with
METADATA_TOO_DEEP = f"metadata may nest at most {METADATA_LEVELS} levels deep"
METADATA_NOT_SHOWN = "(not shown: nested too deep for an answer)"

Position = Annotated[int, Field(ge=-LARGEST_POSITION, le=LARGEST_POSITION)]
"""A count or a row position in a query string."""


def whole_number(text: str) -> int | None:
    """The number that `text` spells in at most NUMBER_DIGITS plain digits, or None. `str.isdigit` alone also takes
    digits that `int` refuses, such as a superscript two, and `int` refuses very long numbers."""
    return int(text) if text.isascii() and text.isdigit() and len(text) <= NUMBER_DIGITS else None


def levels_and_values(value: Any) -> Iterator[tuple[int, Any]]:
    """Each value inside a decoded JSON `value`, itself included, with the number of the level it would open: 1 for
    `value` itself. One iterator for each open container, no recursion."""
    open_containers = [iter((value,))]
    while open_containers:
        for item in open_containers[-1]:
            yield len(open_containers), item
            if isinstance(item, (dict, list)):
                open_containers.append(iter(item.values() if isinstance(item, dict) else item))
                break  # its values come next; this container goes on after them
        else:
            open_containers.pop()


def nests_deeper(value: Any, levels: int) -> bool:
    """Whether more than `levels` containers are open at once in a decoded JSON `value`, itself included."""
    return any(level > levels and isinstance(item, (dict, list)) for level, item in levels_and_values(value))


def fits_an_answer(value: Any, around: int = 0) -> bool:
    """Whether this system can write a decoded JSON `value` that stands inside `around` objects or lists."""
    return all(around + level <= ANSWER_LEVELS for level, _ in levels_and_values(value))


def shown_metadata(metadata: dict) -> dict:
    """A stored session's metadata as this system can answer with it, which may be deeper than METADATA_LEVELS: a value
    that nests too deep for that is replaced by a text, and the rest is shown as it is."""
    if fits_an_answer(metadata):
        return metadata
    return {key: value if fits_an_answer(value, around=1) else METADATA_NOT_SHOWN for key, value in metadata.items()}


def unusable(value: Any, levels: int) -> str:
    """Why a decoded JSON `value` can't be kept and shown, or an empty string: it nests deeper than `levels`, or holds
    a number that isn't finite or is outside the range of a signed 64-bit integer."""
    for level, item in levels_and_values(value):
        if isinstance(item, (dict, list)):
            if level > levels:
                return f"nests deeper than {levels} levels"
        elif isinstance(item, (int, float)) and not -2**63 <= item < 2**63:  # NaN compares false too
            return "holds a number that isn't finite or is too large"
    return ""
