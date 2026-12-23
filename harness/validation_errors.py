"""Bounds for the errors a validation 422 answers with.

FastAPI echoes the rejected input back in each error, so without a bound the answer grows with the request: a large
string comes back up to three times its size once it is escaped, an object with several missing fields comes back once
for each, a list of wrong items gets one error for each item, and a deeply nested value cannot be rendered at all.

`bounded_errors` returns the errors as they are while they are small. Past a bound it replaces only what is over it:

- `input`: INPUT_BYTES of JSON with ASCII escapes (the longest form the answer can take) and NESTING open containers.
  An input over either is replaced by the NOT_SHOWN text. So is one holding anything but what decoding a JSON body
  gives: no encoder is asked to render it. Bytes (a body not declared as JSON) are shown as text.
- `loc`, `msg` and `ctx`, which can quote the input: INPUT_BYTES each. A path keeps its first steps, a message its
  beginning; a context over the bound is left out.
- the whole answer: ANSWER_BYTES. The errors that no longer fit are counted in one last entry.

The work has one bound for the whole answer too: WALK_ITEMS values are looked at, whether they are echoed or not. When
they are spent, the list ends with that same last entry. A string is looked at only when its length is within the
bound, and a container is walked with one iterator for each open level, without recursion.
"""
from __future__ import annotations

import json
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

INPUT_BYTES = 4096
NESTING = 512  # FastAPI's encoder recurses once for each level: well under Python's limit of 1000 frames
ANSWER_BYTES = 64 * 1024
WALK_ITEMS = ANSWER_BYTES // 2
"""Every value (an object key too) takes two bytes of the answer at least, itself and a separator. So an answer within
ANSWER_BYTES never spends this many on what it shows: only values looked at and then refused can."""
NOT_SHOWN = f"(not shown: over {INPUT_BYTES} bytes as JSON, nested over {NESTING} deep, or not JSON)"
_RESERVED_BYTES = 512  # for the brackets around the list and its last entry
_CUT_MESSAGE = INPUT_BYTES // 16  # characters: at most 12 bytes each once escaped
_FIRST_STEP = 32  # characters of the last entry's one path step ("body", "query", ...)
_NOT_A_KEY = object()  # a value of no JSON type, so the walk refuses it
_encode = json.JSONEncoder(ensure_ascii=True).encode


class _Spent(Exception):
    """The answer's WALK_ITEMS are used up."""


class _Walk:
    """Measures values against the one budget of an answer."""

    def __init__(self) -> None:
        self.left = WALK_ITEMS

    def json_size(self, value: Any, limit: int) -> int | None:
        """The bytes `value` takes as compact JSON with ASCII escapes; None when that is over `limit`, when more than
        NESTING containers are open at once, or when it holds anything but what decoding JSON gives. _Spent when the
        budget runs out first."""
        size = -1  # each value counts the comma or colon after it, and the last has none
        stack: list[Iterator[Any]] = [iter((value,))]
        while stack:
            for item in stack[-1]:
                if not self.left:
                    raise _Spent
                self.left -= 1
                kind = type(item)
                if kind is list or kind is dict:
                    if len(stack) > NESTING:
                        return None
                    size += 2 if item else 3  # the last child's own separator stands for one of the brackets
                    if size > limit:
                        return None
                    stack.append(iter(item) if kind is list else _keys_and_values(item))
                    break  # its children come next; this level's iterator goes on after them
                leaf = _leaf_size(kind, item, limit)
                if leaf is None:
                    return None
                size += leaf + 1
                if size > limit:
                    return None
            else:
                stack.pop()
        return size if size <= limit else None


def _keys_and_values(item: dict[Any, Any]) -> Iterator[Any]:
    for key, value in item.items():
        yield key if type(key) is str else _NOT_A_KEY
        yield value


def _leaf_size(kind: type, item: Any, limit: int) -> int | None:
    if kind is str:
        return len(_encode(item)) if len(item) <= limit else None  # nothing longer is copied
    if kind is int:  # one too long for `limit` digits may be too long to convert to text at all
        return len(str(item)) if item.bit_length() <= 3 * limit else None
    if kind is float:
        return len(repr(item)) if math.isfinite(item) else len('"-Infinity"')  # the answer spells it as a string
    if kind is bool:
        return 4 if item else 5
    return 4 if item is None else None


def _bounded_path(walk: _Walk, loc: Iterable[Any]) -> tuple[list[str | int], int]:
    steps: list[str | int] = []
    size = 2
    for step in loc:
        step_size = walk.json_size(step, INPUT_BYTES - size) if type(step) in (str, int) else None
        if step_size is None:
            steps.append(NOT_SHOWN)
            return steps, size + len(NOT_SHOWN) + 2
        steps.append(step)
        size += step_size + 1
    return steps, size


def _bounded_field(walk: _Walk, name: str, value: Any) -> tuple[Any, int] | None:
    """The field's value within its bound, with its size; None to leave the field out."""
    if name == "loc":
        return _bounded_path(walk, value)
    if name == "input" and type(value) is bytes and len(value) <= INPUT_BYTES:
        value = value.decode("utf-8", errors="backslashreplace")
    elif name == "ctx" and type(value) is dict:  # a validator's exception is rendered as its attributes
        value = {key: dict(vars(item)) if isinstance(item, BaseException) else item for key, item in value.items()}
    size = walk.json_size(value, INPUT_BYTES)
    if size is not None:
        return value, size
    if name == "ctx":
        return None
    shown = f"{value[:_CUT_MESSAGE]}... (cut)" if name == "msg" and type(value) is str else NOT_SHOWN
    return shown, len(_encode(shown))


def _bounded_entry(walk: _Walk, error: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    entry: dict[str, Any] = {}
    size = 2
    for name, value in error.items():
        field = _bounded_field(walk, name, value)
        if field is not None:
            entry[name] = field[0]
            size += len(_encode(name)) + 1 + field[1] + 1
    return entry, size


def _rest_not_shown(error: Mapping[str, Any], count: int) -> dict[str, Any]:
    first = [step if type(step) is str and len(step) <= _FIRST_STEP else NOT_SHOWN for step in error["loc"][:1]]
    return {"type": "errors_not_shown", "loc": first, "msg": f"{count} more validation errors are not shown",
            "input": None}


def bounded_errors(errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`errors` as a 422's `detail`, within the bounds in the module docstring."""
    shown: list[dict[str, Any]] = []
    walk = _Walk()
    left = ANSWER_BYTES - _RESERVED_BYTES
    for index, error in enumerate(errors):
        try:
            entry, size = _bounded_entry(walk, error)
        except _Spent:
            size = left + 1
        if size > left:
            shown.append(_rest_not_shown(error, len(errors) - index))
            break
        shown.append(entry)
        left -= size
    return shown
