"""The publication safety scan, ported from run-review.ps1 (#993, stage 2).

A review body is published only when no scan form of it holds an absolute path, a credential or a long token, and no
markup whose reading the forms cannot settle. Every function here takes and returns UTF-16 code units
(`_dotnet.to_units`), as the PowerShell strings are, so offsets, lengths and regex classes give .NET's answers; the
public entry points (`assert_output_safe`, `local_scan_hits`) convert at the edge. Each pattern is the PowerShell
pattern as written, translated by `_dotnet.regex`; the comments that explain the rules are in run-review.ps1.

One rule is the port's own (#986, Decisions: "Fenced hashes"): given `known_hashes`, a long-token match inside literal
code that is a hash the job already has is not a hit (`known_hashes`, `exempt_hashes`). Without them every answer
is PowerShell's.
"""

from __future__ import annotations

import bisect
import functools
import os
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import _dotnet
from ._dotnet import regex as _re


class PublicationFailure(Exception):
    """$script:ReviewPublicationFailure: the body failed the scan; the message is the one the job prints."""

    def __init__(self) -> None:
        super().__init__(PUBLICATION_FAILURE)


PUBLICATION_FAILURE = "Review did not complete: output failed the publication safety scan."
WITHHELD_LINE = "(line withheld by the publication safety scan)"
HTML_COMMENT = "<!--(?:-?>|[\\s\\S]*?(?:--!?>|\\z))"
REPOSITORY = "^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"

# ------------------------------------------------------------------------------------------------ the rules


@dataclass(frozen=True)
class Rule:
    """One entry of Get-ReviewRedactionRules."""

    name: str
    pattern: str
    replacement: str
    maskable: bool
    publish: str | None = None

    @property
    def publish_pattern(self) -> str:
        """Get-ReviewPublishPattern."""
        return self.publish if self.publish is not None else self.pattern

    @property
    def python_replacement(self) -> str:
        return self.replacement.replace("$1", "\\g<1>").replace("$2", "\\g<2>")


def _rules() -> tuple[Rule, ...]:
    credential_names = (
        "(?i)\\b(api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|password)([\"']?\\s*[:=]\\s*)"
    )
    token_value = "(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{6,}|[A-Za-z0-9._~+/=-]{20,}"
    quoted_value = "\"(?![$%{<])[^\"\\s][^\"]*\"|'(?![$%{<])[^'\\s][^']*'"
    long_token_start = "(?<![A-Za-z0-9+/=_-])"
    # PowerShell writes (?<=[a-z][0-9]{0,3}); Python's lookbehind needs a fixed width, so each width is spelled out.
    lookbehind = "(?:(?<=[a-z])|(?<=[a-z][0-9])|(?<=[a-z][0-9]{2})|(?<=[a-z][0-9]{3}))"
    long_token_rest = (
        "(?!(?=[A-Za-z0-9/]*[_-])(?:[A-Za-z/_-]|" + lookbehind + "[0-9](?![A-Za-z]))+(?![A-Za-z0-9+/=_-]))"
        "[A-Za-z0-9+/=_-]{40,}(?![A-Za-z0-9+/=_-])"
    )
    return (
        Rule("bearer", "(?i)\\bBearer\\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", False,
             "(?i)\\bBearer\\s+(?:" + token_value + ")"),
        Rule("credential-assignment", credential_names + "(\"[^\"]*\"|'[^']*'|[^\\s,;]+)", "$1$2[REDACTED]", False,
             credential_names + "(?:" + quoted_value + "|" + token_value + ")"),
        Rule("known-token-prefix",
             "(?i)\\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}"
             "|xox[baprs]-[A-Za-z0-9-]{8,})\\b", "[REDACTED]", False),
        Rule("long-token", long_token_start + long_token_rest, "[REDACTED]", True,
             long_token_start + "(?![A-Za-z]{40,64}(?![A-Za-z0-9+/=_-]))" + long_token_rest),
    )


RULES = _rules()
ABSOLUTE_ROOT = (
    "(?i)(?<![\\p{L}\\p{N}\\p{M}_])[A-Z]:[\\\\/]|\\\\\\\\[^\\s\\\\/]+\\\\|(?<![\\p{L}\\p{N}\\p{M}_:\\\\/])[\\\\/]{2}"
    "[^\\s\\\\/]+[\\\\/]|\\bfile:[\\\\/]"
)
PROFILE_SEGMENT = (
    "(?i)[\\\\/](?:users|home|root|documents and settings)(?![\\p{L}\\p{N}\\p{M}_-])(?!\\.[\\p{L}\\p{N}])"
)
UNKNOWN_ENTITY = "&[A-Za-z][A-Za-z0-9]*;"
ESCAPED_ENTITY_FORMAT = "(entity: {0})"
INVISIBLE = (
    "\\p{Cf}|[\\x00-\\x08\\x0B\\x0E-\\x1F\\x7F-\\x9F\\u00AD\\u034F\\u061C\\u115F\\u1160\\u17B4\\u17B5\\u180B-\\u180F"
    "\\u200B-\\u200F\\u202A-\\u202E\\u2060-\\u206F\\u3164\\uFE00-\\uFE0F\\uFEFF\\uFFA0\\uFFF0-\\uFFF8]"
    "|\\uD82F[\\uDCA0-\\uDCA3]|\\uD834[\\uDD73-\\uDD7A]|[\\uDB40-\\uDB43][\\uDC00-\\uDFFF]|[\\uFDD0-\\uFDEF\\uFFFE\\uFFFF]"
    "|[\\uD83F\\uD87F\\uD8BF\\uD8FF\\uD93F\\uD97F\\uD9BF\\uD9FF\\uDA3F\\uDA7F\\uDABF\\uDAFF\\uDB3F\\uDB7F\\uDBBF\\uDBFF]"
    "[\\uDFFE\\uDFFF]"
)
BIDI = "[\\u061C\\u200E\\u200F\\u202A-\\u202E\\u2066-\\u2069]"
LINE_BREAK = "\\r(?!\\n)|[\\x0B\\x0C\\x85\\u2028\\u2029]"
HIDDEN_TEXT_ELEMENTS = ("bdi", "bdo", "rb", "rp", "rt", "rtc", "ruby", "table", "video")
_MARKUP_FORMAT = (
    "<[A-Za-z][A-Za-z0-9-]*(?:{1}[A-Za-z_:][A-Za-z0-9_.:-]*(?:{0}={0}(?:[^ \\t\\r\\n\"'=<>`]+|'[^'{3}]*'|\"[^\"{3}]*\"))?)*"
    "{0}/?>|</[A-Za-z][A-Za-z0-9-]*{0}>|<!---?>|<!--{2}*?-->|<\\?{2}*?\\?>|<![A-Z][^>{3}]*>|<!\\[CDATA\\[{2}*?\\]\\]>"
)


def _format(template: str, *values: str) -> str:
    out = template
    for index, value in enumerate(values):
        out = out.replace("{" + str(index) + "}", value)
    return out


COMMONMARK_MARKUP = _format(_MARKUP_FORMAT, "[ \\t]*", "[ \\t]+", "[^\\r\\n]", "\\r\\n")
# PowerShell anchors this one with \G; Python matches it at the offset instead (re.match with pos).
COMMONMARK_MARKUP_ACROSS_LINES = "(?:" + _format(
    _MARKUP_FORMAT, "[ \\t]*(?:\\r?\\n[ \\t]*)?", "(?:[ \\t]+(?:\\r?\\n[ \\t]*)?|\\r?\\n[ \\t]*)", "[\\s\\S]", ""
) + ")"
LINK_DEPTH = 8
# How deep PowerShell's balancing group nests parentheses in a link destination is unbounded; the Python pattern
# spells out this many levels, and a text nesting deeper fails closed (link-depth) in find_unmodeled_markup.
DESTINATION_DEPTH = 40
CHARACTER_REFERENCE = "&(?:#(?:[xX](?<hex>[0-9A-Fa-f]+)|(?<dec>[0-9]+));?|(?<name>[A-Za-z][A-Za-z0-9]*)(?<semi>;)?)"
HTML5_ENTITIES = {
    "excl": "!", "num": "#", "dollar": "$", "percnt": "%", "apos": "'", "lpar": "(", "rpar": ")", "ast": "*",
    "midast": "*", "plus": "+", "comma": ",", "period": ".", "sol": "/", "colon": ":", "semi": ";", "equals": "=",
    "quest": "?", "commat": "@", "lsqb": "[", "lbrack": "[", "bsol": "\\", "rsqb": "]", "rbrack": "]", "Hat": "^",
    "lowbar": "_", "UnderBar": "_", "grave": "`", "DiacriticalGrave": "`", "lcub": "{", "lbrace": "{", "verbar": "|",
    "vert": "|", "VerticalLine": "|", "rcub": "}", "rbrace": "}", "Tab": "\t", "NewLine": "\n",
}
LEGACY_ENTITIES = tuple(sorted((
    "AElig AMP Aacute Acirc Agrave Aring Atilde Auml COPY Ccedil ETH Eacute Ecirc Egrave Euml GT Iacute Icirc Igrave "
    "Iuml LT Ntilde Oacute Ocirc Ograve Oslash Otilde Ouml QUOT REG THORN Uacute Ucirc Ugrave Uuml Yacute aacute acirc "
    "acute aelig agrave amp aring atilde auml brvbar ccedil cedil cent copy curren deg divide eacute ecirc egrave eth "
    "euml frac12 frac14 frac34 gt iacute icirc iexcl igrave iquest iuml laquo lt macr micro middot nbsp not ntilde "
    "oacute ocirc ograve ordf ordm oslash otilde ouml para plusmn pound quot raquo reg sect shy sup1 sup2 sup3 szlig "
    "thorn times uacute ucirc ugrave uml uuml yacute yen yuml"
).split(), key=len, reverse=True))
C1_REFERENCES = {
    0x80: 0x20AC, 0x82: 0x201A, 0x83: 0x0192, 0x84: 0x201E, 0x85: 0x2026, 0x86: 0x2020, 0x87: 0x2021, 0x88: 0x02C6,
    0x89: 0x2030, 0x8A: 0x0160, 0x8B: 0x2039, 0x8C: 0x0152, 0x8E: 0x017D, 0x91: 0x2018, 0x92: 0x2019, 0x93: 0x201C,
    0x94: 0x201D, 0x95: 0x2022, 0x96: 0x2013, 0x97: 0x2014, 0x98: 0x02DC, 0x99: 0x2122, 0x9A: 0x0161, 0x9B: 0x203A,
    0x9C: 0x0153, 0x9E: 0x017E, 0x9F: 0x0178,
}
HTML5_ENTITY_TABLE_PATH = Path(__file__).resolve().parent.parent / "html5-entities.tsv"


def _link_pattern() -> re.Pattern[str]:
    """$script:ReviewLinkPattern. PowerShell counts a destination's parentheses with a balancing group, which Python
    has not, so the balanced destination is spelled out DESTINATION_DEPTH levels deep: the same matches for every
    text nesting no deeper."""
    unit = "(?:[^\\s()\\\\]|\\\\[^\\r\\n])"
    for _ in range(DESTINATION_DEPTH):
        unit = "(?:[^\\s()\\\\]|\\\\[^\\r\\n]|\\(" + unit + "*\\))"
    escape = "\\\\[\\s\\S]"
    label = "\\[(?<label>(?:[^\\[\\]\\\\]|\\\\[\\s\\S])*)\\]"
    destination = "(?:<(?:[^<>\\r\\n\\\\]|\\\\[^\\r\\n])*>|" + unit + "+)"
    title = "(?:\"(?:[^\"\\\\]|\\\\[\\s\\S])*\"|'(?:[^'\\\\]|\\\\[\\s\\S])*'|\\((?:[^()\\\\]|\\\\[\\s\\S])*\\))"
    return _re(
        f"{escape}|!?{label}(?<target>\\(\\s*(?:{destination})?(?:\\s+{title})?\\s*\\)|\\[(?:[^\\[\\]\\\\]|\\\\[\\s\\S])*\\])"
    )


LINK = _link_pattern()


def _group(match: re.Match[str], name: str) -> bool:
    return match.start(name) >= 0


# ------------------------------------------------------------------------------------------------ entities


def named_entity_text(name: str) -> str | None:
    """Get-ReviewNamedEntityText: the text of &name;, or None when the scan does not know the name."""
    if name in HTML5_ENTITIES:
        return HTML5_ENTITIES[name]
    if name in ("AMP", "COPY", "GT", "LT", "QUOT", "REG"):
        name = name.lower()
    reference = f"&{name};"
    decoded = _dotnet.html_decode(reference)
    return decoded if decoded != reference else None


def _character_reference(match: re.Match[str]) -> str:
    """ConvertFrom-ReviewCharacterReference."""
    name = match.group("name")
    if name:
        if _group(match, "semi"):
            entity = named_entity_text(name)
            return entity if entity is not None else match.group(0)
        for legacy in LEGACY_ENTITIES:
            if name.startswith(legacy):
                return (named_entity_text(legacy) or "") + name[len(legacy):]
        return match.group(0)
    if _group(match, "hex"):
        digits, base = match.group("hex"), 16
    else:
        digits, base = match.group("dec"), 10
    digits = digits.lstrip("0")
    code = 0 if not digits else 0x110000 if len(digits) > 7 else int(digits, base)
    if code == 0 or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        return "\ufffd"
    code = C1_REFERENCES.get(code, code)
    return _dotnet.to_units(chr(code))


def decode_entities(text: str) -> str:
    """ConvertFrom-ReviewEntities: percent escapes, then one pass over character references."""
    return _re(CHARACTER_REFERENCE).sub(_character_reference, _dotnet.unescape_data_string(text))


@dataclass
class DecodedMap:
    """Get-ReviewEntityDecodedMap's answer: the decoded text and the raw span of each decoded code unit."""

    text: str
    starts: list[int]
    ends: list[int]


def entity_decoded_map(text: str) -> DecodedMap | None:
    """Get-ReviewEntityDecodedMap: decode_entities, with the raw span each decoded unit came from, or None."""
    starts: list[int] = []
    ends: list[int] = []
    built: list[str] = []
    position = 0
    for run in re.finditer("(?:%[0-9A-Fa-f]{2})+", text):
        for i in range(position, run.start()):
            built.append(text[i])
            starts.append(i)
            ends.append(i + 1)
        value = run.group(0)
        escapes = len(value) // 3
        index = 0
        while index < escapes:
            lead = int(value[index * 3 + 1:index * 3 + 3], 16)
            count = 4 if 0xF0 <= lead <= 0xF4 else 3 if 0xE0 <= lead <= 0xEF else 2 if 0xC2 <= lead <= 0xDF else 1
            count = min(count, escapes - index)
            piece = _dotnet.unescape_data_string(value[index * 3:index * 3 + count * 3])
            if count > 1 and _dotnet.culture_starts_with(piece, "%"):
                count = 1
                piece = _dotnet.unescape_data_string(value[index * 3:index * 3 + 3])
            start = run.start() + index * 3
            for unit in piece:
                built.append(unit)
                starts.append(start)
                ends.append(start + count * 3)
            index += count
        position = run.end()
    for i in range(position, len(text)):
        built.append(text[i])
        starts.append(i)
        ends.append(i + 1)
    unescaped = "".join(built)
    if unescaped != _dotnet.unescape_data_string(text):
        return None
    decoded_starts: list[int] = []
    decoded_ends: list[int] = []
    built = []
    position = 0
    for reference in _re(CHARACTER_REFERENCE).finditer(unescaped):
        for i in range(position, reference.start()):
            built.append(unescaped[i])
            decoded_starts.append(starts[i])
            decoded_ends.append(ends[i])
        decoded_reference = _character_reference(reference)
        position = reference.end()
        if decoded_reference == reference.group(0):
            position = reference.start()
            continue
        start = starts[reference.start()]
        end = ends[reference.end() - 1]
        for unit in decoded_reference:
            built.append(unit)
            decoded_starts.append(start)
            decoded_ends.append(end)
    for i in range(position, len(unescaped)):
        built.append(unescaped[i])
        decoded_starts.append(starts[i])
        decoded_ends.append(ends[i])
    decoded = "".join(built)
    if decoded != decode_entities(text):
        return None
    return DecodedMap(decoded, decoded_starts, decoded_ends)


@functools.lru_cache(maxsize=1)
def html5_entity_table() -> tuple[dict[str, str], tuple[str, ...]] | None:
    """Get-ReviewHtml5EntityTable: the HTML Standard's named references and its legacy names, longest first."""
    try:
        table: dict[str, str] = {}
        for line in HTML5_ENTITY_TABLE_PATH.read_text(encoding="utf-8").split("\n"):
            if line == "":
                continue
            fields = line.rstrip("\r").split("\t")
            if len(fields) != 2:
                return None
            table[fields[0]] = "".join(_dotnet.to_units(chr(int(code, 16))) for code in fields[1].split(" "))
    except (OSError, ValueError):
        return None
    if not table:
        return None
    legacy = tuple(sorted((name for name in table if not name.endswith(";")), key=len, reverse=True))
    return table, legacy


def rendered_entity_text(name: str, table: tuple[dict[str, str], tuple[str, ...]]) -> str:
    """Get-ReviewRenderedEntityText: what HTML5 renders &name; as in text."""
    entities, legacy_names = table
    if f"{name};" in entities:
        return entities[f"{name};"]
    for legacy in legacy_names:
        if name.startswith(legacy):
            return entities[legacy] + name[len(legacy):] + ";"
    return f"&{name};"


# --------------------------------------------------------------------------------------------- scan forms

def _decode_form(value: str) -> str:
    return _dotnet.normalize_kc(_re(INVISIBLE, ignore_case=True).sub("", decode_entities(value)))


def _unescape_form(value: str) -> str:
    return _re("\\\\(?=[!-/:-@\\[-`{-~])", ignore_case=True).sub("", value)


def rendered_text(text: str, drop_all_brackets: bool = False) -> str:
    """ConvertTo-ReviewRenderedText."""
    rendered = text
    if drop_all_brackets or "]:" in rendered:
        rendered = re.sub("[\\[\\]]", "", rendered)
    rendered = re.sub("[*`~]", "", rendered)
    return _re("(?<![\\p{L}\\p{N}])_+|_+(?![\\p{L}\\p{N}])").sub("", rendered)


def named_scan_forms(text: str, plain_text: bool = False) -> list[tuple[str, str]]:
    """Get-ReviewNamedScanForms: (name, text) of each distinct scan form, in order."""
    decoded = _decode_form(text)
    forms = [("raw", text), ("decoded", decoded), ("unescaped", _unescape_form(decoded))]
    if not plain_text:
        markdown = remove_markup(text)
        forms.append(("rendered", rendered_text(_unescape_form(_decode_form(remove_link_targets(markdown).text)))))
        forms.append(("literal", rendered_text(_unescape_form(_decode_form(markdown)))))
        forms.append(("html", _decode_form(remove_markup(text, html=True))))
    seen: set[str] = set()
    out = []
    for name, value in forms:
        if value not in seen:
            seen.add(value)
            out.append((name, value))
    return out


def scan_forms(text: str, plain_text: bool = False) -> list[str]:
    """Get-ReviewScanForms."""
    return [value for _name, value in named_scan_forms(text, plain_text)]


@dataclass
class Mapped:
    """Invoke-ReviewMappedReplace's answer: the text and the raw offset of each unit; Remaining for link targets."""

    text: str
    map: list[int] | None
    remaining: re.Match[str] | None = None


def mapped_replace(text: str, offsets: list[int] | None, pattern: re.Pattern[str],
                   keep: Callable[[re.Match[str]], tuple[int, int] | None]) -> Mapped:
    """Invoke-ReviewMappedReplace: replace each match with the span `keep` returns, carrying the offsets along."""
    if offsets is None:
        offsets = list(range(len(text)))
    pieces: list[str] = []
    out_map: list[int] = []
    at = 0
    for match in pattern.finditer(text):
        pieces.append(text[at:match.start()])
        out_map.extend(offsets[at:match.start()])
        kept = keep(match)
        if kept:
            start, end = kept
            pieces.append(text[start:end])
            out_map.extend(offsets[start:end])
        at = match.end()
    pieces.append(text[at:])
    out_map.extend(offsets[at:])
    return Mapped("".join(pieces), out_map)


def _keep_label(match: re.Match[str]) -> tuple[int, int] | None:
    if _group(match, "label"):
        # An empty label keeps nothing, as an empty PowerShell group is falsy.
        return match.span("label") if match.end("label") > match.start("label") else None
    return match.span()


def remove_link_targets(text: str, offsets: list[int] | None = None) -> Mapped:
    """Remove-ReviewLinkTargets: keep the text of links and images, innermost first, LINK_DEPTH passes."""
    # As in PowerShell, the map stays None when no pass changes the text and none was given.
    result = Mapped(text, offsets)
    for _ in range(LINK_DEPTH):
        following = mapped_replace(result.text, result.map, LINK, _keep_label)
        if following.text == result.text:
            break
        result = following
    remaining = next((m for m in LINK.finditer(result.text) if _group(m, "label")), None)
    return Mapped(result.text, result.map, remaining)


def _keep_escape(match: re.Match[str]) -> tuple[int, int] | None:
    return match.span() if match.group(0)[0] == "\\" else None


def remove_markup_mapped(text: str) -> Mapped:
    """Remove-ReviewMarkup -Mapped."""
    return mapped_replace(text, None, _re("\\\\[\\s\\S]|" + COMMONMARK_MARKUP), _keep_escape)


def remove_markup(text: str, html: bool = False, document: bool = False) -> str:
    """Remove-ReviewMarkup: the markup a reader does not see, by CommonMark or (html) as an HTML5 tokenizer reads it."""
    if not html:
        return remove_markup_mapped(text).text
    lines = []
    for line in [text] if document else text.split("\n"):
        out: list[str] = []
        index = 0
        while True:
            following = _dotnet.culture_index_of(line, "<", index)
            if following < 0:
                out.append(line[index:])
                break
            out.append(line[index:following])
            token = html_token(line, following)
            if token:
                index = following + token.length
            else:
                out.append("<")
                index = following + 1
        lines.append("".join(out))
    return "\n".join(lines)


@dataclass
class HtmlToken:
    """Get-ReviewHtmlToken's answer."""

    length: int
    complete: bool
    name: str = ""
    attributes: list[str] = field(default_factory=list)


_SPACE = " \t\n\r\f"


def _is_ascii_letter_ci(char: str) -> bool:
    """`$char -match '[A-Za-z]'`: case-insensitive, so the Kelvin sign is a letter too."""
    return (char.isascii() and char.isalpha()) or char == "\u212a"


def html_token(text: str, start: int) -> HtmlToken | None:
    """Get-ReviewHtmlToken: the markup an HTML5 tokenizer reads from the < at start, or None when it is text."""
    length = len(text)

    def token(end: int, name: str = "", attributes: list[str] | None = None) -> HtmlToken:
        return HtmlToken(min(end, length) - start, end <= length, name, list(attributes or []))

    def to_close(origin: int) -> int:
        end = _dotnet.culture_index_of(text, ">", min(origin, length))
        return length + 1 if end < 0 else end + 1

    if start + 1 >= length:
        return None
    following = text[start + 1]
    if following == "!":
        if not text.startswith("<!--", start):
            return token(to_close(start + 2))
        for abrupt in ("<!-->", "<!--->"):
            if text.startswith(abrupt, start):
                return token(start + len(abrupt))
        end = re.search("--!?>", text[start + 4:])
        if end:
            return token(start + 4 + end.end())
        return token(length + 1)
    if following == "?":
        return token(to_close(start + 2))
    name_start = start + 1
    if following == "/":
        if start + 2 >= length:
            return None
        if text[start + 2] == ">":
            return token(start + 3)
        if not _is_ascii_letter_ci(text[start + 2]):
            return token(to_close(start + 2))
        name_start = start + 2
    elif not _is_ascii_letter_ci(following):
        return None
    index = name_start
    while index < length and text[index] not in _SPACE and text[index] not in "/>":
        index += 1
    name = _dotnet.lower_invariant(text[name_start:index]) if name_start == start + 1 else ""
    attributes: list[str] = []
    while index < length:
        char = text[index]
        if char == ">":
            return token(index + 1, name, attributes)
        if char == "/" or char in _SPACE:
            index += 1
            continue
        attribute_start = index
        index += 1
        while index < length and text[index] not in _SPACE and text[index] not in "/>=":
            index += 1
        attributes.append(_dotnet.lower_invariant(text[attribute_start:index]))
        while index < length and text[index] in _SPACE:
            index += 1
        if index >= length or text[index] != "=":
            continue
        index += 1
        while index < length and text[index] in _SPACE:
            index += 1
        if index >= length:
            break
        quote = text[index]
        if quote in "\"'":
            index = text.find(quote, index + 1)
            if index < 0:
                break
            index += 1
        else:
            while index < length and text[index] not in _SPACE and text[index] != ">":
                index += 1
    return token(length + 1, name, attributes)


# --------------------------------------------------------------------------------------------- Markdown

@dataclass
class MarkdownLine:
    """One record of Get-ReviewMarkdownLines."""

    start: int
    text: str
    fenced: bool
    fence: bool
    html: bool
    last: bool


_HTML_BLOCK_ENDS = (
    ("^<(?i:script|pre|style|textarea)(?:[\\s>]|$)", "(?i)</(?:script|pre|style|textarea)>"),
    ("^<!--", "-->"),
    ("^<\\?", "\\?>"),
    ("^<!\\[CDATA\\[", "\\]\\]>"),
    ("^<![A-Za-z]", ">"),
)


def markdown_lines(text: str) -> list[MarkdownLine]:
    """Get-ReviewMarkdownLines: each line with its offset, and whether it is fenced code, a fence or maybe raw HTML."""
    lines = text.split("\n")
    out: list[MarkdownLine] = []
    offset = 0
    fence: str | None = None
    html_end: str | None = None
    for number, raw in enumerate(lines):
        line = raw.rstrip("\r")
        fenced = delimiter = html = False
        if fence:
            close = _re("^ {0,3}(`{3,}|~{3,})[ \\t]*$").search(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
                fence = None
                delimiter = True
            else:
                fenced = True
        elif html_end:
            html = True
            if html_end != "blank":
                if _dotnet.match_ci(line, html_end):
                    html_end = None
            elif _dotnet.match_ci(line, "^[ \\t]*$"):
                html_end = None
                html = False
        elif _dotnet.match_ci(line, "^(?:`{3,}[^`]*|~{3,}.*)$"):
            fence = re.match("(`+|~+)", line).group(0)  # type: ignore[union-attr]
            delimiter = True
        else:
            inner = _re("^[ \\t]*(?:(?:>|[-+*]|\\d{1,9}[.)])[ \\t]*)*", ignore_case=True).sub("", line, count=1)
            if _dotnet.culture_starts_with(inner, "<"):
                html = True
                html_end = "blank"
                for begin, end in _HTML_BLOCK_ENDS:
                    if _dotnet.match_ci(inner, begin):
                        html_end = None if _dotnet.match_ci(inner[1:], end) else end
                        break
        out.append(MarkdownLine(offset, line, fenced, delimiter, html, number == len(lines) - 1))
        offset += len(raw) + 1
    return out


def _line_at(starts: Sequence[int], offset: int) -> int:
    return bisect.bisect_right(starts, offset) - 1


def _paren_depth_beyond(text: str, depth: int) -> int:
    """The offset of the first ( nested deeper than depth, or -1 (see DESTINATION_DEPTH)."""
    level = 0
    for index, char in enumerate(text):
        if char == "(":
            level += 1
            if level > depth:
                return index
        elif char == ")" and level:
            level -= 1
    return -1


@dataclass
class Find:
    """A rule found at an offset: what Find-ReviewUnmodeledMarkup and Find-ReviewRendererMarkup return."""

    rule: str
    offset: int
    length: int


def find_unmodeled_markup(text: str) -> Find | None:
    """Find-ReviewUnmodeledMarkup: the first raw HTML or link whose reading the scan forms cannot settle."""
    lines = markdown_lines(text)
    starts = [line.start for line in lines]
    across = _re(COMMONMARK_MARKUP_ACROSS_LINES)
    one_line = _re("(?:" + COMMONMARK_MARKUP + ")")
    for line in lines:
        if line.fenced:
            continue
        at = _dotnet.culture_index_of(line.text, "<")
        while at >= 0:
            offset = line.start + at
            spanning = across.match(text, offset)
            if spanning and "\n" in spanning.group(0):
                return Find("raw-html", offset, len(spanning.group(0)))
            token = html_token(line.text, at)
            if token:
                if not token.complete and line.html and not line.last:
                    return Find("raw-html", offset, token.length)
                common = one_line.match(line.text, at)
                if common and (len(common.group(0)) != token.length or "`" in common.group(0)):
                    return Find("raw-html", offset, len(common.group(0)))
                if token.name and (_culture_in(HIDDEN_TEXT_ELEMENTS, token.name) or _culture_in(token.attributes, "dir")):
                    return Find("raw-html", offset, token.length)
            at = _dotnet.culture_index_of(line.text, "<", at + 1)
    deep = _paren_depth_beyond(text, DESTINATION_DEPTH)
    if deep >= 0:
        return Find("link-depth", deep, 1)
    code_ranges: list[tuple[int, int]] | None = None
    for link in LINK.finditer(text):
        if not _group(link, "label") or lines[_line_at(starts, link.start())].fenced:
            continue
        if code_ranges is None:
            code_ranges = literal_code_ranges(text)
        if in_literal_code(link.start(), link.end(), code_ranges):
            continue
        runs = [len(run.group(0)) for run in re.finditer("`+", link.group("label"))]
        unpaired = False
        for index in range(len(runs)):
            if runs[index] < 0:
                continue
            closer = next((j for j in range(index + 1, len(runs)) if runs[j] == runs[index]), None)
            if closer is not None:
                runs[closer] = -1
            else:
                unpaired = True
        target = link.group("target") or ""
        if unpaired or "`" in target:
            return Find("link-target", link.start(), len(link.group(0)))
    markdown = remove_markup_mapped(text)
    links = remove_link_targets(markdown.text, markdown.map)
    if links.remaining and links.map is not None:
        first = links.map[links.remaining.start()]
        last = links.map[links.remaining.end() - 1]
        return Find("link-depth", first, last - first + 1)
    return None


def _culture_in(values: Iterable[str], value: str) -> bool:
    """`$values -contains $value`: PowerShell compares with ICU collation, which ignores some characters
    (_dotnet_tables.EQUALS_IGNORED); dotted and dotless i also count as i, so this calls equal at least as often."""
    return any(_collation_key(item) == _collation_key(value) for item in values)


def _collation_key(value: str) -> str:
    tables = _dotnet._tables()
    kept = "".join(char for char in value if not _dotnet._in_ranges(tables.EQUALS_IGNORED, char))
    return _dotnet.lower_invariant(kept).replace("\u0130", "i").replace("\u0131", "i")


_FENCE_INFO = "^[ \\t]*(?:(?:>|[-+*]|\\d{1,9}[.)])[ \\t]*)*(?:`{3,}|~{3,})(?<info>.*)$"
_MATH = "\\$\\$|(?<![A-Za-z0-9])\\$(?=\\S)(?:(?!\\r?\\n[ \\t]*\\r?\\n)[\\s\\S])*?(?<=\\S)\\$(?![A-Za-z0-9])"
_ANY_REFERENCE = "&(?:#[xX][0-9A-Fa-f]+|#[0-9]+|[A-Za-z][A-Za-z0-9]*);?"


def find_renderer_markup(text: str) -> Find | None:
    """Find-ReviewRendererMarkup: the first math or Mermaid GitHub may draw in the browser, or a fence info string
    the scan cannot read."""
    lines = markdown_lines(text)
    for line in lines:
        if line.fenced:
            continue
        fence = _re(_FENCE_INFO).search(line.text)
        if not fence:
            continue
        info = _dotnet.trim(fence.group("info"))
        rule = None
        if _dotnet.match_ci(info, "^(?i:math|mermaid)$"):
            rule = _dotnet.lower_invariant(info)
        elif info and not _dotnet.match_ci(info, "^[A-Za-z0-9][A-Za-z0-9_+#.-]*$"):
            rule = "fence-info"
        if rule:
            return Find(rule, line.start + fence.start(), len(fence.group(0)))
    prose = list(text)
    for line in lines:
        if line.fenced or line.fence:
            for index in range(line.start, line.start + len(line.text)):
                prose[index] = " "

    def dollar(match: re.Match[str]) -> str:
        if decode_entities(match.group(0)) == "$":
            return "#" * (len(match.group(0)) - 1) + "$"
        return match.group(0)

    prose_text = _re(_ANY_REFERENCE).sub(dollar, "".join(prose))
    spans = code_spans(lines)
    if spans is not None:
        chars = list(prose_text)
        for start, span_length in spans:
            for index in range(start, start + span_length):
                chars[index] = "#"
        prose_text = "".join(chars)
    math = _re(_MATH).search(prose_text)
    if math:
        return Find("math", math.start(), len(math.group(0)))
    return None


def code_spans(lines: Sequence[MarkdownLine]) -> list[tuple[int, int]] | None:
    """Get-ReviewCodeSpans: each certain inline code span as (offset, length) with its delimiters, or None."""
    spans: list[tuple[int, int]] = []
    tokens = _re("\\\\[\\s\\S]|" + COMMONMARK_MARKUP + "|<[^<>\\s]*>|`+")
    for line in lines:
        if line.fenced or line.fence:
            continue
        line_spans: list[tuple[int, int]] = []
        piped = False
        at = 0
        text = line.text
        while True:
            token = tokens.search(text, at)
            if not token:
                break
            at = token.end()
            value = token.group(0)
            if value[0] == "\\":
                # -eq '\`' compares with ICU collation, which reads U+1FEF as a backtick.
                if value in ("\\`", "\\\u1fef") and at < len(text) and text[at] == "`":
                    return None
                continue
            if value[0] == "<":
                if "`" in value:
                    return None
                continue
            rest = text[at:]
            closer = re.search(f"(?<!`)`{{{len(value)}}}(?!`)", rest)
            if not closer:
                return None
            if "|" in rest[:closer.start()]:
                piped = True
            at += closer.end()
            line_spans.append((line.start + token.start(), at - token.start()))
        if not piped and not line.html:
            spans.extend(line_spans)
    return spans


def literal_code_ranges(text: str) -> list[tuple[int, int]]:
    """Get-ReviewLiteralCodeRanges: the raw text GitHub shows as literal code, as [start, end) offsets."""
    lines = markdown_lines(text)
    ranges: list[tuple[int, int]] = []
    excluded: list[tuple[int, int]] = []
    paragraphs: list[int] = []
    definition = False
    paragraph = 0
    for line in lines:
        if line.fenced:
            ranges.append((line.start, line.start + len(line.text)))
        if not _dotnet.match_ci(line.text, "\\S"):
            definition = False
            paragraph = line.start + len(line.text)
        elif "]:" in line.text:
            definition = True
        paragraphs.append(paragraph)
        if definition:
            excluded.append((line.start, line.start + len(line.text) + 1))
    for link in LINK.finditer(text):
        if _group(link, "target"):
            excluded.append(link.span("target"))
    starts = [line.start for line in lines]

    def may_be_target(opener: int) -> bool:
        index = _line_at(starts, opener)
        before = text[paragraphs[index]:opener]
        for opened in re.finditer("\\]\\(", before):
            rest = before[opened.start() + 2:]
            close = _dotnet.culture_index_of(rest, ")")
            if close < 0 or _dotnet.match_ci(rest[:close], "[\"'(<\\\\]"):
                return True
        return False

    spans = code_spans(lines)
    if spans is not None:
        for start, length in spans:
            if in_literal_code(start, start + 1, excluded) or may_be_target(start):
                continue
            delimiter = len(re.match("`+", text[start:start + length]).group(0))  # type: ignore[union-attr]
            ranges.append((start + delimiter, start + length - delimiter))
    return ranges


def in_literal_code(start: int, end: int, ranges: Iterable[tuple[int, int]]) -> bool:
    """Test-ReviewInLiteralCode."""
    return any(start >= low and end <= high for low, high in ranges)


# ------------------------------------------------------------------------------------ known hashes (#986)
#
# #986 (Decisions, "Fenced hashes"): inside literal code, a long-token match may be published when it is exactly 40
# or 64 lowercase hex characters, optionally prefixed sha1:, sha256: or sha256-, and that exact string (prefix
# included) is already a whole token of the reviewed diff or one of the PR's own commit SHAs. PR authors write the
# diff, so the match is exact, case-sensitive and whole-token: a hash inside a longer token never counts.

# A whole token of the long-token rule's characters, shaped as a hash. The sha1: and sha256: prefixes end in a colon,
# which the long-token rule does not read as part of the token, so its match is the hex alone; sha256- is part of it.
_HASH = re.compile(
    "(?<![A-Za-z0-9+/=_-])(?:sha1:|sha256:|sha256-)?(?:[0-9a-f]{64}|[0-9a-f]{40})(?![A-Za-z0-9+/=_-])"
)
_COMMIT_SHA = re.compile("[0-9a-f]{40}|[0-9a-f]{64}")


def known_hashes(diff: str = "", commit_shas: Iterable[str] = ()) -> frozenset[str]:
    """The hashes a review may quote in literal code: each whole hash-shaped token of the diff, read after the +, -
    or space that marks a diff line, and each commit SHA that is exactly 40 or 64 lowercase hex (others are
    dropped, never normalised)."""
    found = {sha for sha in commit_shas if _COMMIT_SHA.fullmatch(sha)}
    for line in diff.split("\n"):
        if line[:1] in ("+", "-", " "):
            line = line[1:]
        found.update(match.group(0) for match in _HASH.finditer(line))
    return frozenset(found)


@dataclass(frozen=True)
class Exemption:
    """What the known hashes excuse in a text. `token_text` is the text with each excused hash blanked (same length,
    same lines), and the long-token rule's forms are derived from it, so a form that moves text cannot carry an
    excuse to another copy. `counts` says how many copies of each token were blanked: all that GitHub's rendered
    text, which keeps no positions, may excuse."""

    token_text: str
    counts: Counter[str]


def exempt_hashes(text: str, known: Collection[str]) -> Exemption | None:
    """Blank each whole hash-shaped token in literal code whose string is known, or None when there is none. The
    blanked part is the token the long-token rule matches: a sha1: or sha256: prefix is outside it."""
    found = [match for match in _HASH.finditer(text) if match.group(0) in known] if known else []
    if not found:
        return None
    ranges = literal_code_ranges(text)
    blanked = list(text)
    counts: Counter[str] = Counter()
    for match in found:
        if in_literal_code(match.start(), match.end(), ranges):
            token = match.group(0).split(":", 1)[-1]
            blanked[match.end() - len(token):match.end()] = "." * len(token)
            counts[token] += 1
    return Exemption("".join(blanked), counts) if counts else None


def first_unexempt(pattern: str, text: str, exempt: Counter[str] | None = None) -> re.Match[str] | None:
    """The first match of the pattern once the exempt matches are spent; with none, the first match."""
    if not exempt:
        return _re(pattern).search(text)
    left = Counter(exempt)
    for match in _re(pattern).finditer(text):
        if left[match.group(0)] <= 0:
            return match
        left[match.group(0)] -= 1
    return None


def unknown_entity_matches(text: str, decoded: DecodedMap) -> list[re.Match[str]]:
    """Get-ReviewUnknownEntityMatches: the unknown references outside literal code."""
    found = list(_re(UNKNOWN_ENTITY).finditer(decoded.text))
    if not found:
        return []
    ranges = literal_code_ranges(text)
    return [
        match for match in found
        if not in_literal_code(decoded.starts[match.start()], decoded.ends[match.end() - 1], ranges)
    ]


def ordinal_unique(values: Iterable[str]) -> list[str]:
    """Get-ReviewOrdinalUnique."""
    seen: set[str] = set()
    return [value for value in values if not (value in seen or seen.add(value))]


# --------------------------------------------------------------------------------------------- citations

_GIT_ESCAPES = {97: 7, 98: 8, 116: 9, 110: 10, 118: 11, 102: 12, 114: 13, 34: 34, 92: 92}


def git_quoted_path(path: str) -> str:
    """ConvertFrom-ReviewGitQuotedPath: a core.quotepath name decoded, or the input when it is malformed."""
    if not _dotnet.culture_starts_with(path, '"'):
        return path
    if not _dotnet.culture_ends_with(path, '"') or len(path) < 2:
        return path
    inner = _dotnet.from_units(path[1:-1])
    encoded = "".join("\ufffd" if 0xD800 <= ord(char) <= 0xDFFF else char for char in inner).encode("utf-8")
    decoded = bytearray()
    index = 0
    while index < len(encoded):
        if encoded[index] != 92:
            decoded.append(encoded[index])
            index += 1
            continue
        index += 1
        if index >= len(encoded):
            return path
        following = encoded[index]
        if following in _GIT_ESCAPES:
            decoded.append(_GIT_ESCAPES[following])
            index += 1
            continue
        if not 48 <= following <= 55:
            return path
        octal = chr(following)
        count = 1
        while count < 3 and index + 1 < len(encoded) and 48 <= encoded[index + 1] <= 55:
            index += 1
            octal += chr(encoded[index])
            count += 1
        value = int(octal, 8)
        if value > 255:
            return path
        decoded.append(value)
        index += 1
    return _dotnet.to_units(decoded.decode("utf-8", errors="replace"))


_RELATIVE = "(^[\\s`\"'()\\[\\]{}*<>=:]*[/\\\\]|:|[\\r\\n]|(^|[/\\\\])\\.\\.([/\\\\]|$))"


def repository_paths(index_paths: Iterable[str], diff_paths: Iterable[str] = ()) -> list[str]:
    """Get-ReviewRepositoryPaths, given the lines of `git ls-files --cached` (core.quotepath=true) already read: every
    spelling of each known relative name. `list_index_paths` reads them as PowerShell does."""
    known: list[str] = []
    for path in [git_quoted_path(path) for path in index_paths] + list(diff_paths):
        if not path:
            continue
        normalized = _dotnet.normalize_kc(path)
        spellings = [path, normalized, rendered_text(normalized), rendered_text(normalized, drop_all_brackets=True)]
        if not any(not spelling or _dotnet.match_ci(spelling, _RELATIVE) for spelling in spellings):
            known.extend(spellings)
    return ordinal_unique(known)


def list_index_paths(workspace: str) -> list[str]:
    """The `git ls-files --cached` lines Get-ReviewRepositoryPaths reads, or none when git fails."""
    import subprocess

    if not workspace:
        return []
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotepath=true", "-C", workspace,
             "ls-files", "--cached"],
            capture_output=True, check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    text = result.stdout.decode("utf-8", errors="replace")
    return [_dotnet.to_units(line.rstrip("\r")) for line in text.split("\n") if line.rstrip("\r")]


def _dotnet_escape(text: str) -> str:
    """Regex.Escape, in the pattern syntax `_dotnet.regex` reads."""
    out = []
    for char in text:
        if char in "\\*+?|{[()^$.# ":
            out.append("\\" + char)
        elif char in "\t\n\r\f":
            out.append({"\t": "\\t", "\n": "\\n", "\r": "\\r", "\f": "\\f"}[char])
        else:
            out.append(char)
    return "".join(out)


def _citation_pattern(path: str) -> re.Pattern[str]:
    path_pattern = _dotnet_escape(path).replace("/", "[/\\\\](?:\\.[/\\\\])*")
    return _re(
        "(?<![\\p{L}\\p{N}\\p{M}_./\\\\-])(?:\\.[/\\\\])*" + path_pattern
        + "(?![\\p{L}\\p{N}\\p{M}_/\\\\-])(?!\\.(?!\\s|$))"
    )


def remove_repository_citations(text: str, paths: Sequence[str]) -> str:
    """Remove-ReviewRepositoryCitations: each known path, longest first, as [REPOSITORY PATH]."""
    for path in sorted(paths, key=len, reverse=True):
        # The path's longest separator-free piece must be in the text for its pattern to match, which skips
        # compiling the patterns of the names a review never cites.
        if max(path.split("/"), key=len) not in text:
            continue
        text = _citation_pattern(path).sub("[REPOSITORY PATH]", text)
    return text


# --------------------------------------------------------------------------------------------- rule hits

def character_classes(value: str) -> str:
    """Get-ReviewCharacterClasses."""
    classes = [("lowercase", "[a-z]"), ("uppercase", "[A-Z]"), ("digit", "[0-9]"), ("other", "[^A-Za-z0-9]")]
    return "+".join(name for name, pattern in classes if re.search(pattern, value))


_URL = "(?i)\\bhttps?://[^\\s<>\"`?#]+"


def segment_urls(text: str) -> str:
    return _re(_URL).sub(lambda url: url.group(0).replace("/", " "), text)


def rule_hits(text: str, known_paths: Sequence[str] = (), plain_text: bool = False, form_prefix: str = "",
              credentials_only: bool = False, *, token_text: str | None = None,
              exempt: Counter[str] | None = None) -> list[str]:
    """Get-ReviewRuleHits: one log line per form a credential, absolute-root, profile-segment or long-token rule
    matches, never the matched text.

    For known hashes (#986): the long-token forms are derived from `token_text` (`Exemption.token_text`) instead of
    the text, and `exempt` (`Exemption.counts`) excuses that many long-token matches in each form, for text that keeps
    no positions. The other rules always read the text itself.
    """
    hits: list[str] = []
    credential_rules = [rule for rule in RULES if not rule.maskable]
    maskable_rules = [rule for rule in RULES if rule.maskable]

    def check(rule_name: str, form_name: str, form_text: str, pattern: str, excused: Counter[str] | None = None) -> None:
        match = first_unexempt(pattern, form_text, excused)
        if form_prefix:
            form_name = form_prefix if form_name == "raw" else f"{form_prefix}-{form_name}"
        if match:
            classes = f", classes {character_classes(match.group(0))}" if rule_name == "long-token" else ""
            hits.append(f"rule {rule_name} matched the {form_name} form at offset {match.start()} "
                        f"(length {len(match.group(0))}{classes})")

    for name, form in named_scan_forms(text, plain_text):
        if not credentials_only:
            check("absolute-root", name, form, ABSOLUTE_ROOT)
        for rule in credential_rules:
            check(rule.name, name, form, rule.publish_pattern)
    if not credentials_only:
        masked_text = remove_repository_citations(text, known_paths)
        for name, form in named_scan_forms(masked_text, plain_text):
            check("profile-segment", name, remove_repository_citations(form, known_paths), PROFILE_SEGMENT)
        token_source = masked_text if token_text is None else remove_repository_citations(token_text, known_paths)
        for name, form in named_scan_forms(segment_urls(token_source), plain_text):
            masked = remove_repository_citations(form, known_paths)
            for rule in maskable_rules:
                check(rule.name, name, masked, rule.publish_pattern, exempt)
    return hits


def github_form_hits(html: str, known_paths: Sequence[str] = (), exempt: Counter[str] | None = None) -> list[str]:
    """Get-ReviewGitHubFormHits: the rules over the text a reader sees in GitHub's rendered HTML. The rendered text
    keeps no code ranges, so `exempt` is what the reviewed text's literal code excused, and no more copies."""
    text = _dotnet.html_decode(remove_markup(html, html=True, document=True))
    hits = []
    for name, form in (("github", text), ("github-decoded", decode_entities(text))):
        match = _re(BIDI).search(form)
        if match:
            hits.append(f"rule bidi-control matched the {name} form at offset {match.start()} (length {len(match.group(0))})")
    return hits + rule_hits(text, known_paths, plain_text=True, form_prefix="github", exempt=exempt)


def local_scan_hits_units(text: str, known_paths: Sequence[str] = (), credentials_only: bool = False, *,
                          known_hashes: Collection[str] = frozenset()) -> list[str]:
    """Get-ReviewLocalScanHits on UTF-16 code units."""
    hits: list[str] = []

    def check(rule_name: str, form_name: str, form_text: str, pattern: str) -> None:
        match = _re(pattern).search(form_text)
        if match:
            hits.append(f"rule {rule_name} matched the {form_name} form at offset {match.start()} (length {len(match.group(0))})")

    entity_decoded = decode_entities(text)
    check("bidi-control", "raw", text, BIDI)
    check("bidi-control", "decoded", entity_decoded, BIDI)
    check("line-break", "raw", text, LINE_BREAK)
    check("line-break", "decoded", entity_decoded, LINE_BREAK)
    if _re(UNKNOWN_ENTITY).search(entity_decoded):
        decoded = entity_decoded_map(text)
        if decoded is None:
            unknown = _re(UNKNOWN_ENTITY).search(entity_decoded)
        else:
            unknown = next(iter(unknown_entity_matches(text, decoded)), None)
        if unknown:
            hits.append(f"rule unknown-entity matched the decoded form at offset {unknown.start()} "
                        f"(length {len(unknown.group(0))})")
    if not credentials_only:
        unmodeled = find_unmodeled_markup(text)
        if unmodeled:
            hits.append(f"rule {unmodeled.rule} matched the raw form at offset {unmodeled.offset} (length {unmodeled.length})")
        for name, form in named_scan_forms(text, plain_text=True):
            renderer = find_renderer_markup(form)
            if renderer:
                hits.append(f"rule {renderer.rule} matched the {name} form at offset {renderer.offset} "
                            f"(length {renderer.length})")
    exemption = exempt_hashes(text, known_hashes)
    hits.extend(rule_hits(text, known_paths, credentials_only=credentials_only,
                          token_text=exemption.token_text if exemption else None))
    return hits


def local_scan_hits(text: str, known_paths: Sequence[str] = (), credentials_only: bool = False, *,
                    known_hashes: Collection[str] = frozenset()) -> list[str]:
    """Get-ReviewLocalScanHits: every check of the publication gate that runs without GitHub's renderer."""
    return local_scan_hits_units(_dotnet.to_units(text), [_dotnet.to_units(path) for path in known_paths],
                                 credentials_only, known_hashes=known_hashes)


class RendererError(Exception):
    """Invoke-ReviewMarkdownRender's TimeoutException or InvalidOperationException: a message without the text."""


Renderer = Callable[[str], str]


def assert_output_safe_units(text: str, known_paths: Sequence[str] = (), renderer: Renderer | None = None,
                             credentials_only: bool = False, *, known_hashes: Collection[str] = frozenset()) -> list[str]:
    """Assert-ReviewOutputSafe on UTF-16 code units: returns [] when the text passes, and otherwise raises
    ScanRejected, whose `warnings` hold the lines PowerShell writes before it throws.

    `renderer` returns GitHub's HTML for a body (Invoke-ReviewMarkdownRender), raising RendererError when it fails;
    it is called only when every local check passes. `known_hashes` (`known_hashes`) excuses those hashes in
    literal code (#986).
    """
    hits = local_scan_hits_units(text, known_paths, credentials_only, known_hashes=known_hashes)
    if not credentials_only and not hits:
        html = None
        try:
            if renderer is None:
                raise RendererError("GitHub's renderer could not be started")
            html = renderer(text)
        except RendererError as error:
            hits.append(f"rule markdown-render failed: {error}, so the github form was not scanned")
        except Exception:  # noqa: BLE001 - any other error may quote what it was sent, so only this is logged
            hits.append("rule markdown-render failed: GitHub's renderer failed, so the github form was not scanned")
        if html is not None:
            exemption = exempt_hashes(text, known_hashes)
            hits.extend(github_form_hits(html, known_paths, exemption.counts if exemption else None))
    if hits:
        raise ScanRejected([f"Publication safety scan: {hit}." for hit in ordinal_unique(hits)])
    return []


class ScanRejected(PublicationFailure):
    """A PublicationFailure carrying the warnings Assert-ReviewOutputSafe writes before it throws."""

    def __init__(self, warnings: list[str]) -> None:
        super().__init__()
        self.warnings = warnings


def assert_output_safe(text: str, known_paths: Sequence[str] = (), renderer: Renderer | None = None,
                       credentials_only: bool = False, *, known_hashes: Collection[str] = frozenset()) -> None:
    """Assert-ReviewOutputSafe: raise ScanRejected (a PublicationFailure) with its warnings when the text fails."""
    units_renderer = None if renderer is None else (lambda units: _dotnet.to_units(renderer(_dotnet.from_units(units))))
    assert_output_safe_units(_dotnet.to_units(text), [_dotnet.to_units(path) for path in known_paths],
                             units_renderer, credentials_only, known_hashes=known_hashes)


# --------------------------------------------------------------------------------------------- diagnostics

def diagnostic_line_encodes_secret(line: str, rules: Sequence[Rule] = RULES) -> bool:
    """Test-ReviewDiagnosticLineEncodesSecret."""
    for form in scan_forms(line, plain_text=True):
        if _dotnet.match_ci(form, ABSOLUTE_ROOT) or _dotnet.match_ci(form, PROFILE_SEGMENT):
            return True
        redacted = form
        for rule in rules:
            redacted = _re(rule.pattern, ignore_case=True).sub(rule.python_replacement, redacted)
        if redacted != form:
            return True
    return False


def diagnostic_tail(stderr: str | None, max_lines: int = 20, max_characters: int = 2048,
                    newline: str = os.linesep) -> str:
    """Get-ReviewDiagnosticTail on UTF-16 code units: the last lines of a backend's stderr, redacted.
    `newline` joins them, as [Environment]::NewLine does: \\n on the Linux runners, \\r\\n on Windows."""
    if _dotnet.is_blank(stderr):
        return ""
    assert stderr is not None
    tail = "\n".join(re.split("\r?\n", stderr)[-max_lines:])
    for rule in RULES:
        tail = _re(rule.pattern, ignore_case=True).sub(rule.python_replacement, tail)
    lines = []
    for line in tail.split("\n"):
        cut = -1
        for pattern in (ABSOLUTE_ROOT, PROFILE_SEGMENT):
            match = _re(pattern).search(line)
            if match and (cut < 0 or match.start() < cut):
                cut = match.start()
        if cut >= 0:
            line = line[:cut] + "[REDACTED PATH]"
        lines.append("[REDACTED LINE]" if diagnostic_line_encodes_secret(line) else line)
    redacted = newline.join(lines)
    if len(redacted) > max_characters:
        redacted = redacted[len(redacted) - max_characters:]
    return redacted
