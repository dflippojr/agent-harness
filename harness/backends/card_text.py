"""The text of an approval card, for a hosted CLI's request.

A card shows this text, and most of it comes from the request: a command, a path, a
reason the model wrote. So a real field starts with `FIELD`, a mark no value can hold, and every line of a longer value
is indented. Line breaks alone would not do: the page wraps long lines, and a value could be padded until a word of its
own starts one. A hidden character (a control, a direction change, a zero width space, a combining mark) is written out
by its number."""

from __future__ import annotations

import json
import re
import unicodedata

FIELD = "\u25b8 "  # a small triangle
INDENT = "    "  # the page shows a text as a diff, and hides some of its lines, when one starts with "@@ "
_BLANK = {0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0}  # shown as a space, though they count as letters or symbols
# FIELD's mark and the ones that look like it, and the brackets a hidden character is written in.
_MARKS = {*range(0x25A0, 0x2600), 0x2023, 0x23F5, 0x27A2, 0x27A3, 0x27A4, 0x2B9A, 0x2B9E, 0x2BC8, 0x1F782, 0x27E8, 0x27E9}
# Controls, formats and unassigned codes, spaces other than " ", and the combining marks, which draw over the text beside
# them.
_HIDDEN = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs", "Mn", "Mc", "Me"}


class _Written(dict):
    """`str.translate`'s table, filled as characters turn up."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        hidden = char != " " and (code in _BLANK or code in _MARKS or unicodedata.category(char) in _HIDDEN)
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
    """One field of a card. A value of several lines goes below its label, whose line count says how far it reads (a
    line break at its very end is left out, and a tab is four spaces there: the arguments, which are compared, have
    both)."""
    lines = value.split("\n")
    if len(lines) > 1 and not lines[-1]:
        lines.pop()
    if not value:
        return statement(f"{label} is empty")
    if len(lines) == 1:
        return f"{FIELD}{label}: {plain(lines[0])}"
    shown = "\n".join(INDENT + INDENT.join(map(plain, line.split("\t"))) for line in lines)
    return f"{FIELD}{label} ({len(lines)} lines):\n{shown}"


def tool_card(tool: str, args: dict) -> str:
    """A call of a tool nobody has looked at: its name and its arguments as they are. They are in the order of their
    names: the card's text is compared, and the same call may name them in another order next time."""
    return "\n".join([field("Tool", tool), as_json("Arguments", args) if args else statement("No arguments")])


def as_json(label: str, value: object) -> str:
    return field(label, json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True))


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
            return label, rest.removeprefix(f"{label}: ")
        if lines := re.fullmatch(rf"{label} \(\d+ lines\):((?:\n{INDENT}[^\n]*)+)", rest):
            return label, lines[1].replace(f"\n{INDENT}", "\n")[1:]
    return None


def quoted(value: str) -> str:
    """A value inside a sentence, such as an approval's reason: in quotes, and with its middle left out when it is very
    long."""
    text = plain(value)
    if len(text) > 160:
        text = f"{text[:80]}\u27e8...\u27e9{text[-79:]}"
    return json.dumps(text, ensure_ascii=False)
