""".NET string semantics that run-review.ps1's answers depend on, so the port gives the same answers.

The review workflow runs PowerShell 7 on self-hosted Linux runners, in whatever culture the runner service has. The
case-insensitive rules here are the invariant culture's (LANG=C.UTF-8). In en-US, -match also takes U+0130 for i, so
following the invariant culture refuses a little more, never less.
"""

from __future__ import annotations

import re

# Char.IsWhiteSpace, which String.Trim and String.IsNullOrWhiteSpace use, and the same set as .NET's regex \s:
# [\f\n\r\t\v\x85\p{Z}]. Python's own \s and str.strip() also take \x1c-\x1f, which .NET does not.
WHITESPACE = (
    "\t\n\x0b\x0c\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
# The regex class for WHITESPACE, used wherever the PowerShell pattern says \s.
WS = "[\\t\\n\\x0b\\x0c\\r \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]"

# .NET's case-insensitive regex (RegexOptions.IgnoreCase, which -match uses) also matches the Kelvin sign for k. In
# the invariant culture it adds nothing else for an ASCII letter (U+0130 matches i only in cultures such as en-US),
# while Python's re.IGNORECASE adds U+0131 and U+017F as well, so patterns spell their letters out instead.
_EXTRA_CASES = {"k": "\u212a"}


def trim(text: str) -> str:
    """String.Trim()."""
    return text.strip(WHITESPACE)


def is_blank(text: str | None) -> bool:
    """[string]::IsNullOrWhiteSpace."""
    return text is None or trim(text) == ""


def lower_invariant(text: str) -> str:
    """String.ToLowerInvariant(): the simple one-to-one lower case of each character.

    Python's str.lower() applies the full mapping, which turns U+0130 into two characters; .NET leaves it as it is.
    """
    return "".join(lowered if len(lowered := char.lower()) == 1 else char for char in text)


def equals_ignore_case(left: str, right: str) -> bool:
    """PowerShell's -eq for two strings, by code point: equal once both are lower-cased.

    PowerShell compares with the culture's collation, which also ignores characters such as a soft hyphen; this does
    not, so it says "not equal" where PowerShell would say "equal" for those.
    """
    return lower_invariant(left) == lower_invariant(right)


def loosely_equals_ignore_case(left: str, right: str) -> bool:
    """Whether two strings could be equal to PowerShell's culture-aware -eq, compared by ASCII letters and digits.

    For a check where "equal" is the cautious answer, such as an empty range forcing a full review. Collation ignores
    many characters (controls, format characters, variation selectors), so this keeps only ASCII letters and digits,
    case-insensitively, with the Kelvin sign and U+0130/U+0131 read as k and i. It calls equal at least everything
    PowerShell does for the ASCII values it compares here (a SHA, a compare status).
    """
    return _ascii_key(left) == _ascii_key(right)


def _ascii_key(text: str) -> str:
    lowered = lower_invariant(text).translate(_DOTTED_I)
    return "".join(char for char in lowered if char.isascii() and char.isalnum())


_DOTTED_I = str.maketrans({"\u0130": "i", "\u0131": "i"})


def utf16_length(text: str) -> int:
    """String.Length: the count of UTF-16 code units, two for a character outside the Basic Multilingual Plane."""
    return len(text) + sum(1 for char in text if ord(char) > 0xFFFF)


def utf8_byte_count(text: str) -> int:
    """UTF8Encoding.GetByteCount: a lone surrogate counts as its three-byte replacement character."""
    return len(text.encode("utf-8", "surrogatepass"))


def ignore_case(pattern: str) -> str:
    """A regex pattern whose ASCII letters match as .NET's case-insensitive matching does.

    Each letter outside a character class becomes a class of both cases, plus the Kelvin sign for k. Escapes such as
    \\s pass through, and character classes are copied as written, so a class spells out both cases itself (and
    \\u212a where it holds k).
    """
    out: list[str] = []
    index = 0
    in_class = False
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            out.append(pattern[index:index + 2])
            index += 2
            continue
        if in_class or char == "[":
            in_class = char != "]"
            out.append(char)
        elif char.isascii() and char.isalpha():
            lower = char.lower()
            out.append(f"[{lower}{lower.upper()}{_EXTRA_CASES.get(lower, '')}]")
        else:
            out.append(char)
        index += 1
    return "".join(out)


def compile_dotnet(pattern: str, *, ignore_case_letters: bool = False) -> re.Pattern[str]:
    """Compile a PowerShell regex pattern: \\s as .NET's whitespace, and ASCII letters case-insensitive on request.

    The patterns here use no \\s inside a character class and no escaped backslash before an s.
    """
    if ignore_case_letters:
        pattern = ignore_case(pattern)
    return re.compile(pattern.replace("\\s", WS))
