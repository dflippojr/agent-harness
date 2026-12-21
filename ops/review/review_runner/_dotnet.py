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


# ------------------------------------------------------------------------------- stage 2: the publication scan
#
# The scan works on UTF-16 code units, as .NET strings are: a character outside the Basic Multilingual Plane is two
# surrogate code units, so offsets, lengths and regex classes give .NET's answers (\p{L} does not match an astral
# letter, which is two Cs units to .NET). `to_units` splits a Python string that way and `from_units` joins it again.

def to_units(text: str) -> str:
    """A Python string as .NET holds it: each astral character as its two surrogate code units."""
    if all(ord(char) <= 0xFFFF for char in text):
        return text
    out: list[str] = []
    for char in text:
        code = ord(char)
        if code > 0xFFFF:
            code -= 0x10000
            out.append(chr(0xD800 + (code >> 10)))
            out.append(chr(0xDC00 + (code & 0x3FF)))
        else:
            out.append(char)
    return "".join(out)


def from_units(units: str) -> str:
    """The Python string for UTF-16 code units: surrogate pairs joined, a lone surrogate kept as it is."""
    return units.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def _ranges_class(ranges) -> str:
    return "".join(f"\\u{start:04x}" if start == end else f"\\u{start:04x}-\\u{end:04x}" for start, end in ranges)


def _in_ranges(ranges, char: str) -> bool:
    code = ord(char)
    low, high = 0, len(ranges)
    while low < high:
        middle = (low + high) // 2
        start, end = ranges[middle]
        if code < start:
            high = middle
        elif code > end:
            low = middle + 1
        else:
            return True
    return False


def _tables():
    from . import _dotnet_tables

    return _dotnet_tables


_CLASS_TABLES = {"w": "WORD", "d": "DIGIT", "s": "SPACE"}
_PROPERTY_TABLES = {"L": "LETTER", "N": "NUMBER", "M": "MARK", "Cf": "FORMAT"}


def _case_variants(char: str) -> str:
    """The characters .NET's IgnoreCase matching takes for an ASCII letter, or the character alone."""
    if not (char.isascii() and char.isalpha()):
        return char
    lower = char.lower()
    return lower + lower.upper() + _tables().CASE_EXTRAS.get(lower, "")


def _escape_class_char(char: str) -> str:
    return char if char.isalnum() and char.isascii() else f"\\u{ord(char):04x}"


def translate(pattern: str, *, ignore_case: bool = False) -> str:
    """A .NET regex pattern as a Python `re` pattern with the same meaning on UTF-16 code units.

    It handles what the scan's patterns use: \\s \\S \\d \\w \\b \\z \\p{L|N|M|Cf} with .NET's class tables (inside
    and outside character classes, but no negated escape inside a class except [\\s\\S]), named groups, and inline
    (?i) or (?i:...) with .NET's case equivalents, also for letters and ranges in classes. Balancing groups and
    variable-width lookbehind are not supported; the callers write those out.
    """
    tables = _tables()
    out: list[str] = []
    index = 0
    case_stack = [ignore_case]
    group_case: list[bool] = []
    length = len(pattern)

    def escape_class(code: str) -> str | None:
        table = _CLASS_TABLES.get(code)
        return _ranges_class(getattr(tables, table)) if table else None

    while index < length:
        char = pattern[index]
        folding = case_stack[-1]
        if char == "\\":
            code = pattern[index + 1]
            if code == "p":
                close = pattern.index("}", index)
                out.append(f"[{_ranges_class(getattr(tables, _PROPERTY_TABLES[pattern[index + 3:close]]))}]")
                index = close + 1
                continue
            if code in "sdw":
                out.append(f"[{escape_class(code)}]")
            elif code in "SDW":
                out.append(f"[^{escape_class(code.lower())}]")
            elif code == "b":
                word = f"[{_ranges_class(tables.BOUNDARY_WORD)}]"
                out.append(f"(?:(?<={word})(?!{word})|(?<!{word})(?={word}))")
            elif code == "z":
                out.append("\\Z")
            elif code == "u":
                out.append(pattern[index:index + 6])
                index += 6
                continue
            elif code == "x":
                out.append(pattern[index:index + 4])
                index += 4
                continue
            else:
                out.append(pattern[index:index + 2])
            index += 2
            continue
        if char == "[":
            if pattern.startswith("[\\s\\S]", index):
                out.append("[\\u0000-\\uffff]")
                index += 6
                continue
            end, body = _translate_class(pattern, index, folding, escape_class)
            out.append(body)
            index = end
            continue
        if char == "(":
            if pattern.startswith("(?i)", index):
                case_stack[-1] = True
                index += 4
                continue
            if pattern.startswith("(?i:", index):
                group_case.append(True)
                case_stack.append(True)
                out.append("(?:")
                index += 4
                continue
            if pattern.startswith("(?<", index) and pattern[index + 3] not in "=!":
                out.append("(?P<")
                index += 3
                group_case.append(False)
                case_stack.append(folding)
                continue
            group_case.append(False)
            case_stack.append(folding)
            out.append(char)
            index += 1
            continue
        if char == ")":
            if group_case:
                group_case.pop()
                case_stack.pop()
            out.append(char)
            index += 1
            continue
        if folding and char.isascii() and char.isalpha():
            out.append(f"[{_case_variants(char)}]")
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _translate_class(pattern: str, start: int, folding: bool, escape_class) -> tuple[int, str]:
    index = start + 1
    negated = pattern[index] == "^"
    if negated:
        index += 1
    items: list[str] = []
    first = True
    while True:
        char = pattern[index]
        if char == "]" and not first:
            index += 1
            break
        first = False
        if char == "\\":
            code = pattern[index + 1]
            if code == "p":
                close = pattern.index("}", index)
                items.append(_ranges_class(getattr(_tables(), _PROPERTY_TABLES[pattern[index + 3:close]])))
                index = close + 1
                continue
            expanded = escape_class(code) if code in "sdw" else None
            if expanded is not None:
                items.append(expanded)
                index += 2
                continue
            if code == "u":
                literal, index = chr(int(pattern[index + 2:index + 6], 16)), index + 6
            elif code == "x":
                literal, index = chr(int(pattern[index + 2:index + 4], 16)), index + 4
            else:
                literal = {"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v"}.get(code, code)
                index += 2
        else:
            literal = char
            index += 1
        if pattern[index] == "-" and pattern[index + 1] != "]":
            index += 1
            high = pattern[index]
            if high == "\\":
                code = pattern[index + 1]
                if code == "u":
                    high, index = chr(int(pattern[index + 2:index + 6], 16)), index + 6
                elif code == "x":
                    high, index = chr(int(pattern[index + 2:index + 4], 16)), index + 4
                else:
                    high = {"t": "\t", "n": "\n", "r": "\r"}.get(code, code)
                    index += 2
            else:
                index += 1
            items.append(f"{_escape_class_char(literal)}-{_escape_class_char(high)}")
            if folding:
                for code_point in range(ord(literal), ord(high) + 1):
                    variant = chr(code_point)
                    if variant.isascii() and variant.isalpha():
                        items.append("".join(_escape_class_char(c) for c in _case_variants(variant)))
            continue
        variants = _case_variants(literal) if folding else literal
        items.append("".join(_escape_class_char(c) for c in variants))
    return index, "[" + ("^" if negated else "") + "".join(items) + "]"


_COMPILED: dict[tuple[str, bool], re.Pattern[str]] = {}


def regex(pattern: str, *, ignore_case: bool = False) -> re.Pattern[str]:
    """`translate`, compiled once."""
    key = (pattern, ignore_case)
    compiled = _COMPILED.get(key)
    if compiled is None:
        compiled = _COMPILED[key] = re.compile(translate(pattern, ignore_case=ignore_case))
    return compiled


def match_ci(text: str, pattern: str) -> bool:
    """PowerShell's `$text -match $pattern`: case-insensitive."""
    return regex(pattern, ignore_case=True).search(text) is not None


def replace_ci(text: str, pattern: str, replacement: str) -> str:
    """PowerShell's `$text -replace $pattern, $replacement` with a literal replacement: case-insensitive."""
    return regex(pattern, ignore_case=True).sub(lambda _match: replacement, text)


def culture_index_of(text: str, needle: str, start: int = 0) -> int:
    """String.IndexOf(needle, start) in the invariant culture, for a one-character ASCII needle.

    ICU does not match the needle where a character it combines with follows it (a combining mark): `<` + U+0338
    is no `<` to it. The characters are the ones .NET reported (_dotnet_tables.FOLLOW_BLOCKERS).
    """
    blockers = _tables().FOLLOW_BLOCKERS[needle]
    index = text.find(needle, start)
    while index >= 0 and index + 1 < len(text) and _in_ranges(blockers, text[index + 1]):
        index = text.find(needle, index + 1)
    return index


def culture_starts_with(text: str, prefix: str) -> bool:
    """String.StartsWith(prefix) in the invariant culture, for a one-character ASCII prefix.

    ICU skips the characters it gives no weight (controls, format characters and others) before the prefix, and
    does not match it where a combining mark follows it; both sets are the ones .NET reported (_dotnet_tables).
    """
    tables = _tables()
    index = 0
    while index < len(text) and _in_ranges(tables.STARTS_IGNORED, text[index]):
        index += 1
    if not text.startswith(prefix, index):
        return False
    after = index + len(prefix)
    return after >= len(text) or not _in_ranges(tables.STARTS_BLOCKERS[prefix], text[after])


def culture_ends_with(text: str, suffix: str) -> bool:
    """String.EndsWith(suffix) in the invariant culture, for a one-character ASCII suffix: ignored characters after it
    are skipped (_dotnet_tables.ENDS_IGNORED)."""
    ignored = _tables().ENDS_IGNORED
    end = len(text)
    while end > 0 and _in_ranges(ignored, text[end - 1]):
        end -= 1
    return text.endswith(suffix, 0, end)


def loosely_in(values, value: str) -> bool:
    """PowerShell's `$values -contains $value`, calling equal whatever ICU collation might (see loosely_equals)."""
    return any(loosely_equals_ignore_case(item, value) for item in values)


def unescape_data_string(text: str) -> str:
    """Uri.UnescapeDataString on UTF-16 code units: %XX escapes decoded, an invalid UTF-8 sequence kept escaped."""
    if "%" not in text:
        return text
    out: list[str] = []
    index = 0
    length = len(text)

    def byte_at(position: int) -> int | None:
        if position + 2 < length and text[position] == "%" and _is_hex(text[position + 1]) and _is_hex(text[position + 2]):
            return int(text[position + 1:position + 3], 16)
        return None

    while index < length:
        value = byte_at(index)
        if value is None:
            out.append(text[index])
            index += 1
            continue
        if value < 0x80:
            out.append(chr(value))
            index += 3
            continue
        need, low, minimum = _utf8_lead(value)
        if need:
            code = value & (0x3F >> need)
            position = index + 3
            valid = True
            for step in range(need):
                follow = byte_at(position)
                lower = low if step == 0 else 0x80
                upper = 0xBF
                if step == 0 and value == 0xED:
                    upper = 0x9F
                if step == 0 and value == 0xF4:
                    upper = 0x8F
                if follow is None or not lower <= follow <= upper:
                    valid = False
                    break
                code = (code << 6) | (follow & 0x3F)
                position += 3
            if valid and code >= minimum:
                out.append(to_units(chr(code)))
                index = position
                continue
        out.append(text[index:index + 3])
        index += 3
    return "".join(out)


def _is_hex(char: str) -> bool:
    return char in "0123456789abcdefABCDEF"


def _utf8_lead(value: int) -> tuple[int, int, int]:
    """For a UTF-8 lead byte: continuation bytes, the lowest first continuation, and the lowest code point."""
    if 0xC2 <= value <= 0xDF:
        return 1, 0x80, 0x80
    if value == 0xE0:
        return 2, 0xA0, 0x800
    if 0xE1 <= value <= 0xEF:
        return 2, 0x80, 0x800
    if value == 0xF0:
        return 3, 0x90, 0x10000
    if 0xF1 <= value <= 0xF4:
        return 3, 0x80, 0x10000
    return 0, 0, 0


def html_decode(text: str) -> str:
    """WebUtility.HtmlDecode on UTF-16 code units: references that end in ; (numeric, or an HTML 4 name)."""
    if "&" not in text:
        return text
    names = _tables().HTML_DECODE_NAMES
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char != "&":
            out.append(char)
            index += 1
            continue
        end = -1
        for position in range(index + 1, length):
            if text[position] in ";&":
                end = position
                break
        if end > 0 and text[end] == ";":
            entity = text[index + 1:end]
            decoded = _numeric_reference(entity) if len(entity) > 1 and entity[0] == "#" else names.get(entity)
            if decoded is not None:
                out.append(decoded)
                index = end + 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


_INTEGER_STYLE = re.compile(f"{WS}*([+-]?)([0-9]+){WS}*\\Z".replace("\\s", WS))


def _numeric_reference(entity: str) -> str | None:
    if entity[1:2] in ("x", "X"):
        digits = entity[2:]
        if not digits or any(not _is_hex(char) for char in digits):
            return None
        value = int(digits, 16)
        if value > 0xFFFFFFFF:
            return None
    else:
        # uint.TryParse with NumberStyles.Integer: whitespace around, and a sign.
        found = _INTEGER_STYLE.match(entity[1:])
        if not found:
            return None
        value = int(found.group(2))
        if found.group(1) == "-" and value != 0:
            return None
        if value > 0xFFFFFFFF:
            return None
    if value < 0xD800 or 0xDFFF < value <= 0x10FFFF:
        return to_units(chr(value))
    return None


def normalize_kc(units: str) -> str:
    """String.Normalize(FormKC) on UTF-16 code units; a lone surrogate raises, as .NET's does."""
    text = from_units(units)
    if any(0xD800 <= ord(char) <= 0xDFFF for char in text):
        raise ValueError("Invalid Unicode code point found")
    import unicodedata

    return to_units(unicodedata.normalize("NFKC", text))
