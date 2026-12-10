"""The review marker in a posted comment, and the full-or-incremental decision built on it (#993 stage 1)."""

from __future__ import annotations

from typing import NamedTuple

from ._dotnet import compile_dotnet, equals_ignore_case, is_blank, loosely_equals_ignore_case, lower_invariant, trim
from .config import KNOWN_MODES
from .errors import ReviewConfigError

# Test-GitObjectId and Test-ReviewBaseRef match with -match: case-insensitive, and $ also matches before a final
# newline. The Kelvin sign is the one non-ASCII letter .NET's invariant culture matches for [A-Za-z].
_OBJECT_ID = compile_dotnet("^[0-9a-fA-F]{40}$")
_BASE_REF = compile_dotnet("^[A-Za-z0-9\u212a._/\\-]+$")
# $script:ReviewMarkerPattern, (?i) included.
_MARKER = compile_dotnet(
    "<!-- agent-review: sha=([0-9a-fA-F]{40}) mode=(full|incremental)(?: base=([A-Za-z0-9\u212a._/\\-]+))? -->",
    ignore_case_letters=True,
)


class ReviewModeDecision(NamedTuple):
    """Resolve-ReviewMode's answer: 'full' or 'incremental', and why."""

    mode: str
    reason: str


def is_git_object_id(sha: str | None) -> bool:
    """Test-GitObjectId: 40 hex digits."""
    return not is_blank(sha) and _OBJECT_ID.search(sha or "") is not None


def is_review_base_ref(base_ref: str | None) -> bool:
    """Test-ReviewBaseRef: a branch name the marker can record."""
    return not is_blank(base_ref) and _BASE_REF.search(base_ref or "") is not None


def marker_sha_from_body(body: str | None) -> str:
    """Get-ReviewMarkerShaFromBody: the head SHA of the body's last review marker, lower-cased, or ''."""
    if body is None or is_blank(body):
        return ""
    found = list(_MARKER.finditer(body))
    if not found:
        return ""
    # The pattern takes exactly 40 hex digits, so the Test-GitObjectId check PowerShell repeats here always passes.
    return lower_invariant(found[-1].group(1))


def marker_base_ref_from_body(body: str | None) -> str:
    """Get-ReviewMarkerBaseRefFromBody: the target branch of the body's last review marker, or ''."""
    if body is None or is_blank(body):
        return ""
    found = list(_MARKER.finditer(body))
    if not found:
        return ""
    base_ref = found[-1].group(3) or ""
    if not is_review_base_ref(base_ref):
        return ""
    return base_ref


def resolve_mode(
    requested_mode: str | None,
    last_sha: str | None,
    compare_succeeded: bool,
    merge_base_sha: str | None,
    head_sha: str | None,
    has_merge_commit: bool,
    compare_status: str | None,
    last_base_ref: str | None,
    current_base_ref: str | None,
) -> ReviewModeDecision:
    """Resolve-ReviewMode: an incremental review only when every fact says the range since the last one is safe.

    PowerShell's -eq and -ne ignore case, so the SHA, status and branch comparisons do too. They also compare with
    the culture's collation, which ignores control, format and other characters; Python leans to a full review
    instead: "different" (full) is decided by code point, and "the same" (also full) by ASCII letters and digits.
    """
    requested_mode = requested_mode or ""
    last_sha = last_sha or ""
    requested = lower_invariant(trim(requested_mode))
    if is_blank(requested):
        requested = "auto"
    if requested not in KNOWN_MODES:
        raise ReviewConfigError(f"unsupported review mode '{requested_mode}'")

    if requested == "full":
        return ReviewModeDecision("full", "requested mode is full")
    if not is_git_object_id(last_sha):
        return ReviewModeDecision("full", "no prior review marker")
    if not compare_succeeded:
        return ReviewModeDecision("full", "compare api failed")
    if not equals_ignore_case(merge_base_sha or "", last_sha):
        return ReviewModeDecision("full", "last sha is not an ancestor of head")
    if has_merge_commit:
        return ReviewModeDecision("full", "merge commit in range")
    if loosely_equals_ignore_case(compare_status or "", "identical") or loosely_equals_ignore_case(
        last_sha, head_sha or ""
    ):
        return ReviewModeDecision("full", "empty compare range")
    if not is_review_base_ref(last_base_ref) or not is_review_base_ref(current_base_ref):
        return ReviewModeDecision("full", "target branch not recorded")
    if not equals_ignore_case(last_base_ref or "", current_base_ref or ""):
        return ReviewModeDecision("full", "pull request target changed")
    return ReviewModeDecision("incremental", "safe incremental range")
