"""The diff and spec budgets: byte limits from the environment, file risk tiers and UTF-8 prefixes (#993 stage 1)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from ._dotnet import is_blank, lower_invariant, trim, utf8_byte_count
from .errors import ReviewConfigError, environment

DEFAULT_MAX_DIFF_BYTES = 204800
MIN_MAX_DIFF_BYTES = 20480
MAX_MAX_DIFF_BYTES = 2097152
DEFAULT_MAX_SPEC_BYTES = 16384
MIN_MAX_SPEC_BYTES = 4096
MAX_MAX_SPEC_BYTES = 262144

_BYTE_LIMIT = re.compile(r"^[0-9]{1,8}$")
# Get-ReviewFileRiskTier's patterns, matched against the lower-cased path: 3 generated, 2 docs, 1 tests, 0 source.
_GENERATED = (
    re.compile(
        r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|cargo\.lock|composer\.lock"
        r"|gemfile\.lock)$"
    ),
    re.compile(r"\.(lock|min\.js|min\.css|map|svg|snap)$"),
    re.compile(r"(^|/)(dist|build|vendor|node_modules|generated|__snapshots__)/"),
)
_DOCS = (re.compile(r"\.(md|rst|txt)$"), re.compile(r"^docs/"))
_TESTS = (
    re.compile(r"(^|/)(tests?|__tests__)/"),
    re.compile(r"(^|/)test_[^/]*$"),
    re.compile(r"[._]tests?\.[a-z]+$"),
)


def _byte_limit(variable: str, default: int, low: int, high: int, env: Mapping[str, str] | None) -> int:
    requested = environment(env).get(variable, "")
    if is_blank(requested):
        return default
    text = trim(requested)
    # The pattern caps the text at 8 ASCII digits, so int() cannot fail or overflow .NET's [int] here.
    if not _BYTE_LIMIT.search(text) or not low <= int(text) <= high:
        raise ReviewConfigError(f"invalid {variable} '{requested}' (expected an integer from {low} to {high})")
    return int(text)


def max_diff_bytes_from_environment(env: Mapping[str, str] | None = None) -> int:
    """Get-ReviewMaxDiffBytesFromEnvironment: REVIEW_MAX_DIFF_BYTES, checked, or the default."""
    return _byte_limit("REVIEW_MAX_DIFF_BYTES", DEFAULT_MAX_DIFF_BYTES, MIN_MAX_DIFF_BYTES, MAX_MAX_DIFF_BYTES, env)


def max_spec_bytes_from_environment(env: Mapping[str, str] | None = None) -> int:
    """Get-ReviewMaxSpecBytesFromEnvironment: REVIEW_MAX_SPEC_BYTES, checked, or the default."""
    return _byte_limit("REVIEW_MAX_SPEC_BYTES", DEFAULT_MAX_SPEC_BYTES, MIN_MAX_SPEC_BYTES, MAX_MAX_SPEC_BYTES, env)


def file_risk_tier(path: str) -> int:
    """Get-ReviewFileRiskTier: the order a diff budget fills in, 0 (source) first and 3 (generated) last."""
    lower = lower_invariant(path)
    if any(pattern.search(lower) for pattern in _GENERATED):
        return 3
    if any(pattern.search(lower) for pattern in _DOCS):
        return 2
    if any(pattern.search(lower) for pattern in _TESTS):
        return 1
    return 0


def quoted_byte_count(text: str) -> int:
    """Get-ReviewQuotedByteCount: an upper bound on the UTF-8 size of the text quoted with "| " on every line."""
    return utf8_byte_count(text) + 2 * (text.count("\n") + 1)


def utf8_prefix(text: str, max_bytes: int, *, quoted: bool = False) -> str:
    """Get-ReviewUtf8Prefix: the longest prefix within max_bytes of UTF-8 that does not split a character.

    With quoted, the size is measured as the quoted text, so many short lines cannot outgrow the budget. PowerShell
    searches UTF-16 code units and steps back off a high surrogate; a Python string holds whole characters, so the
    search over them finds the same prefix, and only a lone high surrogate at its end is dropped the same way.
    """
    size: Callable[[str], int] = quoted_byte_count if quoted else utf8_byte_count
    if size(text) <= max_bytes:
        return text
    if max_bytes <= 0:
        return ""
    low = 0
    high = min(len(text), max_bytes)
    while low < high:
        mid = (low + high + 1) // 2
        if size(text[:mid]) <= max_bytes:
            low = mid
        else:
            high = mid - 1
    if low > 0 and 0xD800 <= ord(text[low - 1]) <= 0xDBFF:
        low -= 1
    return text[:low]
