"""Line withholding and entity escaping for a review that fails the publication scan, ported from run-review.ps1
(#993, stage 2; #974 and #998 there).

Like `scan`, every function here works on UTF-16 code units; `publish_review` converts at the edge.
"""

from __future__ import annotations

import bisect
import functools
import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field

from . import _dotnet, scan
from ._dotnet import regex as _re


def rule_hit_lines(text: str, known_paths: Sequence[str] = (), *, token_text: str | None = None) -> set[int] | None:
    """Get-ReviewRuleHitLines: the 0-based lines holding a path, credential or token match in any scan form of the
    whole text, or None when a form does not keep the raw text's lines. The long-token forms are derived from
    `token_text` when given (`scan.Exemption`, #986)."""
    line_count = len(text.split("\n"))
    hit_lines: set[int] = set()

    def mark(form_text: str, patterns: Sequence[str]) -> bool:
        form_lines = form_text.split("\n")
        if len(form_lines) != line_count:
            return False
        for index, line in enumerate(form_lines):
            if any(_re(pattern).search(line) for pattern in patterns):
                hit_lines.add(index)
        return True

    unmasked = [scan.ABSOLUTE_ROOT] + [rule.publish_pattern for rule in scan.RULES if not rule.maskable]
    maskable = [rule.publish_pattern for rule in scan.RULES if rule.maskable]
    for _name, form in scan.named_scan_forms(text):
        if not mark(form, unmasked):
            return None
    masked_text = scan.remove_repository_citations(text, known_paths)
    for _name, form in scan.named_scan_forms(masked_text):
        if not mark(scan.remove_repository_citations(form, known_paths), [scan.PROFILE_SEGMENT]):
            return None
    token_source = masked_text if token_text is None else scan.remove_repository_citations(token_text, known_paths)
    for _name, form in scan.named_scan_forms(scan.segment_urls(token_source)):
        if not mark(scan.remove_repository_citations(form, known_paths), maskable):
            return None
    return hit_lines


class MarkerCommentError(scan.PublicationFailure):
    """Remove-ReviewSuppliedMarkers' refusal: a marker comment that crosses a line or never closes."""

    warning = ("Publication safety scan: a review marker comment in the review text crosses a line or never closes, "
               "so it cannot be removed.")


def remove_supplied_markers(text: str) -> str:
    """Remove-ReviewSuppliedMarkers: every one-line HTML comment naming agent-review removed, until none is left."""
    comment = _re(scan.HTML_COMMENT)
    marker = "(?i)agent\\W*review"

    def drop(match: re.Match[str]) -> str:
        value = match.group(0)
        if (_dotnet.match_ci(value, marker) and not _dotnet.match_ci(value, "[\\r\\n]")
                and _dotnet.match_ci(value, "--!?>\\z")):
            return ""
        return value

    while True:
        before = text
        text = comment.sub(drop, text)
        if text == before:
            break
    for match in comment.finditer(text):
        if _dotnet.match_ci(match.group(0), marker):
            raise MarkerCommentError()
    return text


def definition_state(rest: str) -> str:
    """Get-ReviewDefinitionState: 'maybe-title', 'title:<close>' or '' after a link reference definition."""
    parts = _re("^[ \\t]*(?:<[^>]*>|\\S+)(?:[ \\t]+([\"'(])(.*))?$").search(rest)
    if not parts or parts.start(1) < 0:
        return "maybe-title"
    close = ")" if parts.group(1) == "(" else parts.group(1)
    if _dotnet.culture_ends_with(parts.group(2).rstrip(_dotnet.WHITESPACE), close):
        return ""
    return f"title:{close}"


_HIDDEN_ELEMENTS = "".join(
    f"|<{name}\\b[\\s\\S]*?(?:</{name}[^>]*>|\\z)" for name in ("script", "style", "textarea", "title", "template")
)[1:]


def substantive_lines(text: str, *, powershell_parity: bool = False) -> int:
    """The number of lines of `text` that say something a reader can see: visible content (#986).

    Measure-ReviewSubstantiveLines decides it with a denylist: it removes what renders as nothing (comments, tags,
    hidden elements, empty links, invisible characters, container markers, headings, definitions) and counts a line
    that still holds any \\p{L} or \\p{N}. This port keeps that reading, and a line counts only when it also passes
    the allowlist in `has_visible_content`: a letter or decimal digit in the text a reader sees. Both must agree, so
    the port never counts a line PowerShell does not, and a review it publishes PowerShell would publish too.
    powershell_parity=True drops the allowlist and returns exactly what PowerShell does (the parity tests).
    """
    literal: list[str] = []
    fence = ""
    for line in re.split("\r?\n", text):
        opened = _re("^[ \\t]*(?:(?:>|[-*+]|[0-9]{1,9}[.)])[ \\t]*)*(`{3,}|~{3,})").search(line)
        if fence:
            if (opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence)
                    and _dotnet.match_ci(line, "^[^`~]*[`~]+[ \\t]*$")):
                fence = ""
            else:
                line = re.sub("[<>&]", " ", line)
        elif opened and not (opened.group(1)[0] == "`" and "`" in line[opened.end():]):
            fence = opened.group(1)
        else:
            line = _blank_code_span_markup(line)
        literal.append(line)
    visible = _re(scan.HTML_COMMENT).sub("", "\n".join(literal))
    # PowerShell closes the element with a case-insensitive back reference (</\1); each name is spelled out here.
    visible = _re(_HIDDEN_ELEMENTS, ignore_case=True).sub("", visible)
    visible = _re(
        "</?[A-Za-z][A-Za-z0-9-]*(?:\\s(?:\"[^\"]*\"|'[^']*'|[^<>\"'])*)?/?>|<![A-Za-z\\[][^>]*>|<\\?[\\s\\S]*?(?:\\?>|\\z)"
    ).sub("", visible)
    visible = scan.decode_entities(re.sub("!?\\[[ \\t]*\\]\\([^)]*\\)", "", visible))
    visible = _re(scan.INVISIBLE, ignore_case=True).sub("", visible)
    count = 0
    definition = ""
    lines = re.split("\r?\n", visible)
    for index, line in enumerate(lines):
        if index + 1 < len(lines):
            current = _dotnet.replace_ci(line, "^(?:[ \\t]*>)+", "")
            following = _dotnet.replace_ci(lines[index + 1], "^(?:[ \\t]*>)+", "")
            if _dotnet.match_ci(current, "\\S") and _dotnet.match_ci(following, "^[ \\t]*(?:=+|-+)[ \\t]*$"):
                list_item = _dotnet.match_ci(current, "^[ \\t]*(?:[-*+]|[0-9]{1,9}[.)])(?:[ \\t]|$)")
                if not (list_item and _dotnet.match_ci(following, "^[-=]")):
                    continue
        indented = _dotnet.match_ci(_dotnet.replace_ci(line, "^(?:[ \\t]{0,3}>)+", ""), "^(?: {4}|\\t)")
        while True:
            before = line
            line = _dotnet.replace_ci(
                line, "^[ \\t]*(?:>|[-*+](?=[ \\t]|$)|[0-9]{1,9}[.)](?=[ \\t]|$)|\\[[ xX]\\](?=[ \\t]|$))", ""
            )
            if line == before:
                break
        if not _dotnet.match_ci(line, "\\S"):
            definition = "footnote-gap" if definition.startswith("footnote") else ""
            continue
        if definition == "footnote" or (definition == "footnote-gap" and indented):
            continue
        if definition.startswith("title:"):
            if definition[6:] in line:
                definition = ""
            continue
        if definition == "destination":
            definition = definition_state(line)
            continue
        if definition == "maybe-title" and _dotnet.match_ci(line, "^[ \\t]*[\"'(]"):
            definition = definition_state("<> " + _dotnet.trim(line))
            continue
        definition = ""
        found = _re("^[ \\t]*\\[([^\\]]*)\\]:(.*)$", ignore_case=True).search(line)
        if found:
            label, rest = found.group(1), found.group(2)
            if _dotnet.culture_starts_with(label, "^"):
                definition = "footnote"
            elif not _dotnet.match_ci(rest, "\\S"):
                definition = "destination"
            else:
                definition = definition_state(rest)
            continue
        if _dotnet.match_ci(line, "^[ \\t]*(?:#{1,6}(?:[ \\t]|$)|`{3,}|~{3,})"):
            continue
        if _dotnet.match_ci(line, "[\\p{L}\\p{N}]") and (powershell_parity or has_visible_content(line)):
            count += 1
    return count


# The allowlist of visible content (#986): letters (Lu, Ll, Lt, Lm, Lo) and decimal digits (Nd). Nothing else
# counts: no other numbers (superscripts, circled or Roman numerals), marks, symbols, punctuation, spaces, controls,
# format characters, private-use or unassigned code points, and no surrogate half, so a letter outside the Basic
# Multilingual Plane counts no more than it does in PowerShell, whose \p{L} sees UTF-16 code units.
VISIBLE_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Nd"})
_NAMED_REFERENCE = re.compile("&([A-Za-z][A-Za-z0-9]*);")


def has_visible_content(line: str) -> bool:
    """Whether one line, as Measure-ReviewSubstantiveLines leaves it, holds a letter or digit in visible text (#986).

    The line is first read as a reader sees it: a link or image keeps only its text (an inline destination, title or
    reference label is not shown), every named reference HTML5 knows is decoded (&ZeroWidthSpace; is invisible,
    although PowerShell's decoder leaves it as letters), and invisible characters go once more. It then counts only
    when a character of VISIBLE_CATEGORIES is left. If the HTML5 entity table cannot be read, nothing counts.
    """
    table = scan.html5_entity_table()
    if table is None:
        return False
    text = scan.remove_link_targets(line).text
    text = _NAMED_REFERENCE.sub(lambda match: scan.rendered_entity_text(match.group(1), table), text)
    text = _re(scan.INVISIBLE, ignore_case=True).sub("", text)
    return any(unicodedata.category(char) in VISIBLE_CATEGORIES for char in text)


def _blank_code_span_markup(line: str) -> str:
    """PowerShell's -replace of (?<![\\`])(`+)(?!`)(.+?)(?<!`)\\1(?!`) in Measure-ReviewSubstantiveLines, which turns
    <, > and & into spaces inside each code span on a line, without the regex's quadratic backtracking.

    The regex opens at a whole run of backticks that no backslash precedes and closes at the next run of exactly the
    same length after it (a closer can only be a whole run, and the lazy content takes the first one). An opener
    with no closer opens nothing, and the search goes on from the next run; after a span it goes on past the closer.
    """
    runs = [(match.start(), match.end() - match.start()) for match in re.finditer("`+", line)]
    by_length: dict[int, list[int]] = {}
    for position, (_, length) in enumerate(runs):
        by_length.setdefault(length, []).append(position)
    out: list[str] = []
    copied = 0
    index = 0
    while index < len(runs):
        start, length = runs[index]
        if start > 0 and line[start - 1] == "\\":
            index += 1
            continue
        same = by_length[length]
        following = bisect.bisect_right(same, index)
        if following == len(same):
            index += 1
            continue
        closer = same[following]
        end = runs[closer][0]
        out.append(line[copied:start + length])
        out.append(re.sub("[<>&]", " ", line[start + length:end]))
        copied = end
        index = closer + 1
    out.append(line[copied:])
    return "".join(out)


@dataclass
class Withheld:
    """Get-ReviewWithheldOutput's answer."""

    text: str
    lines: list[int]
    kept_lines: int


def withheld_output(text: str, known_paths: Sequence[str] = (), *, powershell_parity: bool = False,
                    known_hashes: Collection[str] = frozenset()) -> Withheld | None:
    """Get-ReviewWithheldOutput: each line a path, credential or token rule rejects replaced whole, or None.

    kept_lines counts visible content (`substantive_lines`); powershell_parity=True counts as PowerShell does.
    `known_hashes` excuses those hashes in the text's literal code (#986).
    """
    exemption = scan.exempt_hashes(text, known_hashes)
    token_text = exemption.token_text if exemption else None
    token_lines = re.split("\r?\n", token_text) if token_text is not None else None
    context_lines = rule_hit_lines(text, known_paths, token_text=token_text)
    if context_lines is None:
        return None
    lines = re.split("\r?\n", text)
    withheld: list[int] = []
    kept: list[str] = []
    for index, line in enumerate(lines):
        if _dotnet.is_blank(line):
            kept.append("")
            continue
        token_line = token_lines[index] if token_lines is not None else None
        if index not in context_lines and not scan.rule_hits(line, known_paths, token_text=token_line):
            kept.append(line)
            continue
        kept.append("")
        prefix = re.match("[ \t]*(?:>[ \t]*)*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?", line).group(0)  # type: ignore[union-attr]
        lines[index] = prefix + scan.WITHHELD_LINE
        withheld.append(index + 1)
    return Withheld("\n".join(lines), withheld, substantive_lines("\n".join(kept), powershell_parity=powershell_parity))


def content_rule_names() -> list[str]:
    """Get-ReviewContentRuleNames: the path, credential and token rules, the only ones whose lines can be withheld."""
    return ["absolute-root", "profile-segment"] + [rule.name for rule in scan.RULES]


def rejections_only_from(text: str, body: str, known_paths: Sequence[str], rules: Sequence[str], *,
                         known_hashes: Collection[str] = frozenset()) -> bool:
    """Test-ReviewRejectionsOnlyFrom: every local rejection of the text and the body comes from one of the rules."""
    for scanned in (text, body):
        if not scanned:
            continue
        for hit in scan.local_scan_hits_units(scanned, known_paths, known_hashes=known_hashes):
            found = _re("^rule (\\S+) ", ignore_case=True).search(hit)
            if not found or found.group(1) not in rules:
                return False
    return True


@functools.lru_cache(maxsize=4096)
def _crossing(pattern: str, remaining: int) -> re.Pattern[str]:
    # PowerShell asks '\A[^\n]*?(?:P)(?<=\n[\s\S]*)': the match ends past the first line break. Python's lookbehind
    # needs a fixed width, so the same end is asked for as fewer than `remaining` characters left after it.
    return re.compile(f"\\A[^\\n]*?(?:{_dotnet.translate(pattern)})(?![\\s\\S]{{{remaining}}})")


def rule_matches_stay_on_lines(text: str) -> bool:
    """Test-ReviewRuleMatchesStayOnLines: every form keeps the raw lines and no rule match crosses a line break."""
    patterns = [scan.ABSOLUTE_ROOT, scan.PROFILE_SEGMENT] + [rule.publish_pattern for rule in scan.RULES]
    line_count = len(text.split("\n"))
    for _name, form in scan.named_scan_forms(text):
        if len(form.split("\n")) != line_count:
            return False
        start = 0
        while (line_break := _dotnet.culture_index_of(form, "\n", start)) >= 0:
            rest = form[start:]
            first_break = line_break - start
            for pattern in patterns:
                # A crossing match starts on the first line, so the leftmost match must start there too.
                plain = _re(pattern).search(rest)
                if plain and plain.start() <= first_break and _crossing(pattern, len(rest) - first_break).search(rest):
                    return False
            start = line_break + 1
    return True


def escape_hit_lines(text: str, lines: Sequence[int], known_paths: Sequence[str] = ()) -> set[int] | None:
    """Get-ReviewEscapeHitLines."""
    hit_lines = rule_hit_lines(text, known_paths)
    if hit_lines is None:
        return None
    text_lines = text.split("\n")
    for number in lines:
        if scan.rule_hits(text_lines[number - 1], known_paths):
            hit_lines.add(number - 1)
    return hit_lines


@dataclass
class Escaped:
    """Get-ReviewEscapedEntityOutput's answer."""

    text: str
    count: int
    lines: list[int] = field(default_factory=list)


def escaped_entity_output(text: str, known_paths: Sequence[str] = ()) -> Escaped | None:
    """Get-ReviewEscapedEntityOutput: each unknown named reference rewritten as (entity: name), or None."""
    decoded = scan.entity_decoded_map(text)
    if decoded is None:
        return None
    found = scan.unknown_entity_matches(text, decoded)
    if not found:
        return Escaped(text, 0, [])
    entities = scan.html5_entity_table()
    if entities is None:
        return None
    escaped: list[str] = []
    rendered: list[str] = []
    removed: list[str] = []
    line_numbers: set[int] = set()
    position = 0
    for reference in found:
        first, last = reference.start(), reference.end() - 1
        start, end = decoded.starts[first], decoded.ends[last]
        if (start < position or (first > 0 and decoded.ends[first - 1] > start)
                or (last + 1 < len(decoded.text) and decoded.starts[last + 1] < end)):
            return None
        if "\n" in text[start:end]:
            return None
        name = reference.group(0)[1:-1]
        meaning = scan.rendered_entity_text(name, entities)
        before = text[position:start]
        escaped.append(before + scan.ESCAPED_ENTITY_FORMAT.format(name))
        rendered.append(before + meaning)
        removed.append(before)
        line_numbers.add(text[:start].count("\n") + 1)
        position = end
    rest = text[position:]
    escaped_text = "".join(escaped) + rest
    numbers = sorted(line_numbers)
    escaped_hits = escape_hit_lines(escaped_text, numbers, known_paths)
    if escaped_hits is None:
        return None
    for reading in ("".join(rendered) + rest, "".join(removed) + rest):
        if not rule_matches_stay_on_lines(reading):
            return None
        reading_hits = escape_hit_lines(reading, numbers, known_paths)
        if reading_hits is None or not reading_hits <= escaped_hits:
            return None
    escaped_map = scan.entity_decoded_map(escaped_text)
    if escaped_map is None or scan.unknown_entity_matches(escaped_text, escaped_map):
        return None
    return Escaped(escaped_text, len(found), numbers)


def lines_can_be_withheld(text: str, known_paths: Sequence[str] = (), body: str = "", *,
                          known_hashes: Collection[str] = frozenset()) -> bool:
    """Test-ReviewLinesCanBeWithheld."""
    if not rejections_only_from(text, body, known_paths, content_rule_names(), known_hashes=known_hashes):
        return False
    return rule_matches_stay_on_lines(text)


# --------------------------------------------------------------------------------------------- Write-ReviewResult

BODY_FORMAT = "{0}\r\n\r\n{1}\r\n\r\n---\r\nAutomated review backend: **{2}**."


@dataclass
class Publication:
    """What Write-ReviewResult decides for a review: the body it writes (marker included), the counts it records on
    the result, and its log lines in order, each as (stream, text) with stream 'host' or 'warning'."""

    body: str
    withheld_lines: int = 0
    escaped_entities: int = 0
    log: list[tuple[str, str]] = field(default_factory=list)


class PublicationRefused(scan.PublicationFailure):
    """The review cannot be published; `log` holds what Write-ReviewResult wrote before it threw."""

    def __init__(self, log: list[tuple[str, str]]) -> None:
        super().__init__()
        self.log = log


def publish_review(output: str, coverage_line: str, label: str, marker: str, known_paths: Sequence[str] = (),
                   renderer: scan.Renderer | None = None, withhold_unsafe_lines: bool = False, *,
                   powershell_parity: bool = False, known_hashes: Collection[str] = frozenset()) -> Publication:
    """The publication decision of Write-ReviewResult: remove supplied markers, scan the body, and on a failure escape
    unknown entity references or withhold whole lines (with withhold_unsafe_lines), scanning again each time.

    `marker` is the marker text Write-ReviewResult appends (from \\r\\n\\r\\n<!-- agent-review: ...), and
    `known_paths` what Get-ReviewRepositoryPaths returns for the workspace and diff paths (empty when there are
    none). Raises PublicationRefused with the log when nothing can be published. A review withheld down to no
    visible content (`substantive_lines`) is refused; powershell_parity=True counts content as PowerShell does.
    `known_hashes` (`scan.known_hashes`: the diff's and the PR's commit SHAs' hashes) may be quoted in literal code
    (#986); without them the decision is PowerShell's.
    """
    units = _dotnet.to_units
    publication = _publish_units(units(output), units(coverage_line), units(label), units(marker),
                                 [units(path) for path in known_paths],
                                 None if renderer is None else (lambda text: units(renderer(_dotnet.from_units(text)))),
                                 withhold_unsafe_lines, powershell_parity, frozenset(known_hashes))
    publication.body = _dotnet.from_units(publication.body)
    return publication


def _publish_units(output: str, coverage_line: str, label: str, marker: str, known_paths: Sequence[str],
                   renderer: scan.Renderer | None, withhold: bool, powershell_parity: bool,
                   known_hashes: Collection[str]) -> Publication:
    log: list[tuple[str, str]] = []
    result = Publication("", log=log)

    def safe(body: str) -> None:
        try:
            scan.assert_output_safe_units(body, known_paths, renderer, known_hashes=known_hashes)
        except scan.ScanRejected as error:
            log.extend(("warning", warning) for warning in error.warnings)
            raise

    try:
        supplied = remove_supplied_markers(output)
    except MarkerCommentError:
        log.append(("warning", MarkerCommentError.warning))
        raise PublicationRefused(log) from None
    if supplied != output:
        log.append(("host", "Removed review markers from the review text; only the job writes them."))
    output = _dotnet.trim(supplied)
    coverage = _dotnet.trim(coverage_line)
    body = BODY_FORMAT.format(coverage, output, label)
    try:
        safe(body)
    except scan.ScanRejected:
        if not withhold:
            raise PublicationRefused(log) from None
        escaped_note = ""
        escape = None
        if rejections_only_from(output, body, known_paths, ["unknown-entity"] + content_rule_names(),
                                known_hashes=known_hashes):
            escape = escaped_entity_output(output, known_paths)
        if escape is not None and escape.count > 0:
            references = "1 entity reference" if escape.count == 1 else f"{escape.count} entity references"
            where = (f"line {escape.lines[0]}" if len(escape.lines) == 1
                     else "lines " + ", ".join(str(line) for line in escape.lines))
            log.append(("host", f"Publication safety scan: escaped {references} ({where}) as plain text; "
                                "scanning the review again."))
            output = escape.text
            escaped_note = (f"\n\n_The publication safety scan escaped {references} in this review as plain text, "
                            "shown as (entity: name), because GitHub could render them as characters the scan "
                            "cannot check._")
            result.escaped_entities = escape.count
            body = BODY_FORMAT.format(coverage, output + escaped_note, label)
            try:
                safe(body)
                log.append(("host", f"Publication safety scan: the review passed with {references} escaped and is "
                                    "posted with its marker."))
                result.body = body + marker
                return result
            except scan.ScanRejected:
                pass
        if not lines_can_be_withheld(output, known_paths, body, known_hashes=known_hashes):
            log.append(("warning", "Publication safety scan: a rejection is not a path, credential or token on one "
                                   "line, so no line can be withheld."))
            raise PublicationRefused(log) from None
        withheld = withheld_output(output, known_paths, powershell_parity=powershell_parity, known_hashes=known_hashes)
        if withheld is None:
            log.append(("warning", "Publication safety scan: a scan form moves text between lines, so no line can "
                                   "be withheld."))
            raise PublicationRefused(log) from None
        count = len(withheld.lines)
        if count == 0:
            log.append(("warning", "Publication safety scan: no single line of the review fails on its own, so none "
                                   "could be withheld."))
            raise PublicationRefused(log) from None
        numbers = ", ".join(str(line) for line in withheld.lines)
        described = (f"1 line of the review (line {numbers})" if count == 1
                     else f"{count} lines of the review (lines {numbers})")
        if withheld.kept_lines == 0:
            log.append(("warning", f"Publication safety scan: withholding {described} would leave no review content, "
                                   "so it is not published."))
            raise PublicationRefused(log) from None
        log.append(("host", f"Publication safety scan: withheld {described}; scanning the rest again."))
        note = "1 line" if count == 1 else f"{count} lines"
        output = (f"{withheld.text}{escaped_note}\n\n_The publication safety scan withheld {note} of this review that "
                  "held text it never posts, such as an absolute path, a credential or a long token. The workflow run "
                  "log gives the line numbers. With lines withheld this review is incomplete, so it carries no review "
                  "marker and readiness tools do not count it._")
        body = BODY_FORMAT.format(coverage, output, label)
        try:
            safe(body)
        except scan.ScanRejected:
            raise PublicationRefused(log) from None
        log.append(("host", f"Publication safety scan: the rest of the review passed and is posted with {note} "
                            "withheld, as incomplete and without its marker."))
        result.withheld_lines = count
        result.body = body
        return result
    result.body = body + marker
    return result
