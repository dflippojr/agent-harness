"""Reading a backend's answer: completion, verdict, acceptance-criteria counts and rate limits (#993 stage 1)."""

from __future__ import annotations

import re
from typing import NamedTuple

from ._dotnet import compile_dotnet, is_blank, trim, utf16_length

COMPLETION_MARKER = "REVIEW_STATUS: COMPLETE"
# The [regex]::Match patterns are case-sensitive; the -match ones (heading, fence, rate limit) are not.
_COMPLETION = compile_dotnet("(?:^|\\r?\\n)" + re.escape(COMPLETION_MARKER) + "\\s*\\Z")
_VERDICT = compile_dotnet("^`?REVIEW_VERDICT:\\s*(?:(CLEAN)|FINDINGS\\s+([1-9][0-9]{0,3}))\\s*`?$")
_CRITERIA = compile_dotnet("^`?REVIEW_CRITERIA:\\s*([0-9]{1,3})\\s*/\\s*([0-9]{1,3})\\s*`?$")
_LINE_BREAK = re.compile("\r?\n")
_FENCE = compile_dotnet("^\\s*(```+|~~~+)")
_HEADING = compile_dotnet("^\\s*##\\s")
_CRITERIA_HEADING = compile_dotnet("^\\s*##\\s+Acceptance criteria\\s*$", ignore_case_letters=True)
_CRITERIA_ROW = compile_dotnet("^\\s*(?:[-*+]\\s+|[0-9]{1,3}[.)]\\s+)?\\*\\*(Met|Not met):?\\*\\*")
_RATE_LIMIT = compile_dotnet(
    "(resource[_ -]?exhausted|rate[_ -]?limit(?:ed)?|quota(?:\\s+(?:has\\s+been\\s+)?exceeded)?"
    "|too\\s+many\\s+requests|usage\\s+limit|credit\\s+balance)",
    ignore_case_letters=True,
)
SHORT_STDOUT_THRESHOLD = 600


class LastLine(NamedTuple):
    """Split-ReviewLastLine: the trimmed text before the last line, and the trimmed last line."""

    rest: str
    last: str


class CriteriaRows(NamedTuple):
    """Get-ReviewCriteriaRowCount: the Met and Not met rows the review lists."""

    met: int
    not_met: int


class ReviewVerdict(NamedTuple):
    """Get-ReviewVerdict's answer. criteria_met and criteria_total are None unless criteria were required."""

    verdict: str
    finding_count: int
    criteria_met: int | None
    criteria_total: int | None
    review: str


def completed_review_text(text: str | None) -> str | None:
    """Get-CompletedReviewText: the review before a final REVIEW_STATUS: COMPLETE line, or None."""
    if text is None or is_blank(text):
        return None
    match = _COMPLETION.search(text)
    if match is None:
        return None
    review = trim(text[:match.start()])
    if is_blank(review):
        return None
    return review


def split_last_line(text: str) -> LastLine:
    """Split-ReviewLastLine."""
    trimmed = trim(text)
    split = trimmed.rfind("\n")
    if split < 0:
        return LastLine("", trimmed)
    return LastLine(trim(trimmed[:split]), trim(trimmed[split + 1:]))


def criteria_row_count(text: str) -> CriteriaRows:
    """Get-ReviewCriteriaRowCount: the Met and Not met rows under the first "## Acceptance criteria".

    The rows run to the next "##" heading. Each starts with its status in bold, optionally as a list item; Not
    applicable rows count toward neither. Fenced code is skipped and later sections are not read, so a quoted fixture
    or heading cannot add rows.
    """
    met = 0
    not_met = 0
    in_criteria = False
    fence: str | None = None
    for line in _LINE_BREAK.split(text):
        fence_match = _FENCE.search(line)
        if fence_match:
            marker = fence_match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        if _HEADING.search(line):
            if in_criteria:
                break
            in_criteria = _CRITERIA_HEADING.search(line) is not None
            continue
        row = _CRITERIA_ROW.search(line) if in_criteria else None
        if row:
            if row.group(1) == "Met":
                met += 1
            else:
                not_met += 1
    return CriteriaRows(met, not_met)


def review_verdict(text: str | None, *, require_criteria: bool = False) -> ReviewVerdict | None:
    """Get-ReviewVerdict: the verdict on the review's last line, or None when the review does not end with one.

    The verdict must be the last line (the line just above REVIEW_STATUS: COMPLETE), so verdict-like text quoted from
    the diff cannot count. A spec review (require_criteria) also ends with REVIEW_CRITERIA: <met>/<total> just above
    it, and both counts must agree with the findings and with the rows listed under "## Acceptance criteria".
    """
    if text is None or is_blank(text):
        return None
    parts = split_last_line(text)
    match = _VERDICT.search(parts.last)
    if match is None:
        return None
    review = parts.rest
    count = 0 if match.group(1) is not None else int(match.group(2))
    met: int | None = None
    total: int | None = None
    if require_criteria:
        if is_blank(review):
            return None
        parts = split_last_line(review)
        criteria = _CRITERIA.search(parts.last)
        if criteria is None:
            return None
        met = int(criteria.group(1))
        total = int(criteria.group(2))
        # Every unmet criterion must also be a finding, so a review cannot report a miss and stay clean.
        if met > total or count < total - met:
            return None
        review = parts.rest
        # The counts must match the rows the review lists, so it cannot mark a criterion Not met and count it as Met.
        listed = criteria_row_count(review)
        if listed.met != met or listed.met + listed.not_met != total:
            return None
    if is_blank(review):
        return None
    return ReviewVerdict("clean" if count == 0 else "findings", count, met, total, review)


def is_rate_limit(text: str | None) -> bool:
    """Test-ReviewRateLimit: whether the text reads as a rate, quota or usage limit."""
    if text is None or is_blank(text):
        return False
    return _RATE_LIMIT.search(text) is not None


def is_attempt_rate_limit(stdout: str, stderr: str, short_stdout_threshold: int = SHORT_STDOUT_THRESHOLD) -> bool:
    """Test-ReviewAttemptRateLimit: a limit in stderr, or in stdout when stdout is too short to be a review."""
    if is_rate_limit(stderr):
        return True
    if utf16_length(stdout) < short_stdout_threshold:
        return is_rate_limit(stdout)
    return False
