"""The text of an approval card, for a hosted CLI's request.

A card shows this text, and most of it comes from the request: a command, a path, a
reason the model wrote. So a real field starts with `FIELD`, a mark no value can hold, and every line of a longer value
is indented. Line breaks alone would not do: the page wraps long lines, and a value could be padded until a word of its
own starts one. A hidden character (a control, a direction change, a zero width space, a combining mark) is written out
by its number. A tab and a line break at the very end of a value have marks of their own.

Letters that are read from right to left stay as they are, so that a file name in such a script can be read. They can
change the order in which the parts of a line appear, and a card that holds any says so in its first line. Isolating each
value (U+2068) would not do instead: the order also changes inside one value, as between the two names of a copy."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Callable

FIELD = "\u25b8 "  # a small triangle
INDENT = "    "  # the page shows a text as a diff, and hides some of its lines, when one starts with "@@ "
TAB, LINE_END = "\u21e5   ", "\u23ce"  # a tab is a mark and three spaces: the mark alone hides the nesting
SPACE = "\u27e8U+0020\u27e9"  # a space at either end of a path (`path_field`)
# Characters that look like one of the marks or like nothing. Most are known by their Unicode name (`misread`); these are
# the others. No list is complete: what a character looks like depends on the font.
_MARKS = {ord(TAB[0]), ord(LINE_END), 0x21B5, 0x2B90,  # the bent arrows of a return key
          *range(0x25A0, 0x2600), 0x2023, 0x1F896,  # geometric shapes, FIELD's mark among them
          # Canadian syllabics with a triangle or an arrowhead that points right.
          *range(0x1405, 0x140A), *range(0x1412, 0x1417), *range(0x1433, 0x1438), *range(0x1440, 0x1444),
          0x15C6, 0x15C7, 0x15C8, 0x15CC, 0x15CD, 0x15CE, 0x15D2}
_BLANK = {0xFFFC, 0x1D159}  # an object that is not there, and a note without a head
_BRACKETS = {0x27E8, 0x27E9}  # a hidden character is written in them
# Controls, formats and unassigned codes, spaces other than " ", and the combining marks, which draw over the text beside
# them.
_HIDDEN = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs", "Mn", "Mc", "Me"}


def misread(char: str) -> bool:
    """Whether a character can pass for one of the marks of a card or a notification, or for nothing at all, though it is
    a letter or a symbol: a triangle or an arrowhead that points right (not an arrow with a shaft), a filler, a blank."""
    if ord(char) in _MARKS or ord(char) in _BLANK:
        return True
    name = unicodedata.name(char, "")
    words = set(name.split())
    return (bool(words & {"FILLER", "BLANK"}) or "NORMAL SUBGROUP" in name
            or ("RIGHT" in name and "ARROW" not in words and any(kind in name for kind in ("TRIANGLE", "ARROWHEAD"))))


class _Written(dict):
    """`str.translate`'s table, filled as characters turn up."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        hidden = char != " " and (unicodedata.category(char) in _HIDDEN or code in _BRACKETS or misread(char))
        self[code] = text = f"\u27e8U+{code:04X}\u27e9" if hidden else char
        return text


_written = _Written()


def plain(value: str) -> str:
    """A value on one line, with its hidden characters written out. Letters stay as they are, those of another script
    that look alike too (a Cyrillic and a Latin "a"), so two values can still read the same: what an approval answers is
    decided by comparing the arguments, never by how they look."""
    return value.translate(_written)


def statement(text: str) -> str:
    """Something the card says by itself, with no value from the request."""
    return FIELD + text


def field(label: str, value: str) -> str:
    """One field of a card. A value of several lines goes below its label, whose line count says how far it reads. A tab
    and a line break at its very end are marked: both can decide what a command does."""
    return _field(label, value, _shown)


def path_field(label: str, value: str) -> str:
    """The same for a path. A space at either end, or beside a line break, is part of the name and shows as nothing, so
    it is written out by its number, as a hidden character is."""
    return _field(label, value, _shown_path)


def _shown(text: str) -> str:
    return "\n".join(TAB.join(map(plain, line.split("\t"))) for line in text.split("\n"))


def _shown_path(text: str) -> str:
    return "\n".join(map(_shown_path_line, text.split("\n")))


def _shown_path_line(text: str) -> str:
    end = len(text.rstrip())
    start = min(len(text) - len(text.lstrip()), end)
    before, after = (SPACE.join(map(_shown, part.split(" "))) for part in (text[:start], text[end:]))
    return before + _shown(text[start:end]) + after


def _field(label: str, value: str, write: Callable[[str], str]) -> str:
    if not value:
        return statement(f"{label} is empty")
    body, end = (value[:-1], LINE_END) if value.endswith("\n") else (value, "")
    lines = write(body).split("\n")
    lines[-1] += end
    if len(lines) == 1:
        return f"{FIELD}{label}: {lines[0]}"
    shown = "\n".join(INDENT + line for line in lines)
    return f"{FIELD}{label} ({len(lines)} lines):\n{shown}"


def with_direction(card: str) -> str:
    """A card with a first line that says when it holds letters or digits which are read from right to left."""
    if card.isascii() or not any(unicodedata.bidirectional(char) in ("R", "AL", "AN") for char in set(card)):
        return card
    return f"{statement(RIGHT_TO_LEFT)}\n{card}"


def tool_card(tool: str, args: dict) -> str:
    """A call of a tool nobody has looked at: its name and its arguments as they are. They are in the order of their
    names: the card's text is compared, and the same call may name them in another order next time."""
    return "\n".join([field("Tool", tool), as_json("Arguments", args) if args else statement("No arguments")])


def as_json(label: str, value: object) -> str:
    return field(label, json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True))


RIGHT_TO_LEFT = "Holds letters that are read from right to left: the parts of a line can appear in another order"
REMARK = "About this request, written by the model"
CODEX_REASON = "Reason from Codex"  # text the model may have written
CODEX_MESSAGE = "Message from Codex"


def with_remark(card: str, remark: str) -> str:
    """A card with what the model says about its request below it, when it says something."""
    return f"{card}\n{field(REMARK, remark)}" if remark else card


def shows(detail: str, card: str) -> bool:
    """Whether a stored approval's text is this card. The remark is left out of it: the model may word it differently when
    it asks again. No value can hold `FIELD`'s mark, so nothing but a remark can start where one does."""
    return detail == card or detail.startswith(f"{card}\n{FIELD}{REMARK}")


def beside(detail: str, card: str) -> tuple[str, str] | None:
    """What an approval's text has below this card: the label and the text of its one field with what the model or its
    CLI says about the request, ("", "") when there is none. None when it is not this card, or has anything else."""
    if detail == card:
        return "", ""
    start = f"{card}\n{FIELD}"
    rest = detail.removeprefix(start)
    if not detail.startswith(start) or FIELD in rest:
        return None
    for label in (REMARK, CODEX_REASON, CODEX_MESSAGE):
        if "\n" not in rest and rest.startswith(f"{label}: "):
            return label, _unmarked(rest.removeprefix(f"{label}: "))
        if lines := re.fullmatch(rf"{label} \(\d+ lines\):((?:\n{INDENT}[^\n]*)+)", rest):
            return label, _unmarked(lines[1].replace(f"\n{INDENT}", "\n")[1:])
    return None


def _unmarked(text: str) -> str:
    """The text of a field with its tabs and its last line break again: no value can hold their marks."""
    return text.replace(TAB, "\t").replace(LINE_END, "\n")


def quoted(value: str) -> str:
    """A value inside a sentence, such as an approval's reason: in quotes, and with its middle left out when it is very
    long."""
    text = plain(value)
    if len(text) > 160:
        text = f"{text[:80]}\u27e8...\u27e9{text[-79:]}"
    return json.dumps(text, ensure_ascii=False)
