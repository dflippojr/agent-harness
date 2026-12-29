"""Checks for values that decode, or look, fine and that a later step can't take: numbers written as text, a session's
metadata nested so deep that no answer can hold it, and, in what a runner says about itself, numbers that JSON or 64 bits
can't hold. Each is refused where it comes in, before anything is stored."""
from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any

from pydantic import Field

NUMBER_DIGITS = 18            # any number this long fits the database's 64-bit integers
LARGEST_POSITION = 2**53 - 1  # the largest whole number every JSON reader keeps exact

METADATA_LEVELS = 255       # objects and lists open at once in a session's metadata, itself included: the deepest an
                            # answer can hold (pydantic's serializer stops there)
METADATA_TOO_DEEP = f"metadata may nest at most {METADATA_LEVELS} levels deep"
METADATA_NOT_SHOWN = f"(not shown: nested over {METADATA_LEVELS} levels deep)"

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


def shown_metadata(metadata: dict) -> dict:
    """A session's metadata as an answer can hold it: a value that nests too deep is replaced by a text, and the rest
    is shown as it is."""
    if not nests_deeper(metadata, METADATA_LEVELS):
        return metadata
    return {key: METADATA_NOT_SHOWN if nests_deeper(value, METADATA_LEVELS - 1) else value
            for key, value in metadata.items()}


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
