"""The Python review runner (ops/review/review_runner, #993) where it cannot or need not be checked against pwsh.

tests/test_review_runner.py runs each ported function against its PowerShell original. This file covers what that
cannot: inputs PowerShell answers through ICU collation, where Python gives the fail-closed answer instead, the .NET
string helpers themselves, and the defaults. It needs no pwsh, so the package keeps its coverage without one.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ops" / "review"))
from review_runner import _dotnet, budgets, config, markers, verdict
from review_runner.errors import ReviewConfigError

SHA_A = "0123456789abcdef0123456789abcdef01234567"
SHA_B = "89abcdef0123456789abcdef0123456789abcdef"
# Characters ICU collation ignores, so PowerShell's -eq and -contains call "co<c>dex" equal to "codex".
IGNORABLE = ("\x1c", "\x1f", "\u00ad", "\u200b", "\u200d", "\ufeff")
# More characters collation ignores, outside the control and format categories: a variation selector and the combining
# grapheme joiner (both Mn). PowerShell calls a head SHA with one of these appended equal to the last one.
IGNORABLE_MARKS = ("\ufe0f", "\u034f")


# ------------------------------------------------------------------- where PowerShell's collation answers

@pytest.mark.parametrize("char", IGNORABLE)
def test_a_backend_with_an_ignorable_character_is_refused(char):
    # PowerShell accepts each of these as the backend and returns it with the character still in it.
    with pytest.raises(ReviewConfigError, match="unsupported review backend"):
        config.resolve_backends(f"co{char}dex", "")
    with pytest.raises(ReviewConfigError, match="in REVIEW_BACKENDS"):
        config.resolve_backends("auto", f"codex,{char}claude")
    with pytest.raises(ReviewConfigError, match="unsupported review backend"):
        config.resolve_backends(f"au{char}to", "codex")


@pytest.mark.parametrize("char", IGNORABLE)
def test_an_effort_spec_or_mode_with_an_ignorable_character_is_refused(char):
    with pytest.raises(ReviewConfigError, match="invalid review effort"):
        config.effort_from_environment("codex", {"REVIEW_EFFORT_CODEX": f"hi{char}gh"})
    with pytest.raises(ReviewConfigError, match="unsupported review spec mode"):
        config.resolve_spec_mode(f"o{char}n")
    with pytest.raises(ReviewConfigError, match="unsupported review mode"):
        markers.resolve_mode(f"{char}auto", SHA_A, True, SHA_A, SHA_B, False, "ahead", "main", "main")
    # The model and environment lookups ignore an unknown backend, as PowerShell's switch does for one it misses.
    assert config.model_from_environment(f"co{char}dex", {"REVIEW_MODEL_CODEX": "bad model"}) is None
    assert config.effort_from_environment(f"co{char}dex", {"REVIEW_EFFORT_CODEX": "extreme"}) is None


@pytest.mark.parametrize("char", IGNORABLE)
def test_facts_that_differ_by_an_ignorable_character_force_a_full_review(char):
    # PowerShell's -ne calls these equal and goes on to an incremental review; Python reviews the full diff.
    base = dict(requested_mode="auto", last_sha=SHA_A, compare_succeeded=True, merge_base_sha=SHA_A, head_sha=SHA_B,
                has_merge_commit=False, compare_status="ahead", last_base_ref="main", current_base_ref="main")
    assert markers.resolve_mode(**base) == ("incremental", "safe incremental range")
    moved = markers.resolve_mode(**{**base, "merge_base_sha": SHA_A[:20] + char + SHA_A[20:]})
    assert moved == ("full", "last sha is not an ancestor of head")
    # PowerShell calls these equal too, and so does Python: both review the full diff.
    assert markers.resolve_mode(**{**base, "head_sha": SHA_A + char}) == ("full", "empty compare range")
    assert markers.resolve_mode(**{**base, "compare_status": f"identi{char}cal"}) == ("full", "empty compare range")


@pytest.mark.parametrize("char", IGNORABLE + IGNORABLE_MARKS + ("-", " ", "\u0300"))
def test_an_empty_range_check_calls_equal_whatever_differs_only_outside_ascii_letters_and_digits(char):
    # "Equal" forces a full review here, so Python calls equal at least what PowerShell's collation does.
    assert markers.resolve_mode("auto", SHA_A, True, SHA_A, SHA_A + char, False, "ahead", "main", "main") == (
        "full", "empty compare range"
    )
    assert markers.resolve_mode("auto", SHA_A, True, SHA_A, SHA_B, False, char + "Identical", "main", "main") == (
        "full", "empty compare range"
    )
    assert _dotnet.loosely_equals_ignore_case("\u0130DENT\u0131CAL", "identical")
    assert not _dotnet.loosely_equals_ignore_case(SHA_A, SHA_B)


def test_culture_dependent_letters_follow_the_invariant_culture():
    # In en-US, PowerShell's -match also takes U+0130 for i; review.yml's Linux runners use the invariant culture.
    assert not markers.is_review_base_ref("ma\u0130n")
    assert config.resolve_spec_mode("on") == "on"
    with pytest.raises(ReviewConfigError):
        config.resolve_model("codex", "\u0130x")
    assert not verdict.is_rate_limit("rate l\u0130mit")
    assert verdict.criteria_row_count("## Acceptance cr\u0130teria\n**Met** a") == (0, 0)
    # The Kelvin sign is a k in every culture, so it is one here too.
    assert markers.is_review_base_ref("ma\u212an")
    assert config.resolve_model("codex", "\u212aelvin") == "\u212aelvin"


# ------------------------------------------------------------------------------------- the .NET helpers

def test_whitespace_is_dotnets_not_pythons():
    assert _dotnet.trim("\u3000\xa0 a \x85\u2028") == "a"
    assert _dotnet.trim("\x1ca\x1f") == "\x1ca\x1f"
    assert "\x1ca\x1f".strip() == "a"
    assert _dotnet.is_blank(None) and _dotnet.is_blank("") and _dotnet.is_blank(" \t\u2029")
    assert not _dotnet.is_blank("\x1c") and not _dotnet.is_blank("\u200b")
    whitespace = _dotnet.compile_dotnet("^\\s+$")
    assert all(whitespace.search(char) for char in _dotnet.WHITESPACE)
    assert not whitespace.search("\x1c") and not whitespace.search("\u200b") and not whitespace.search("\u180e")


def test_lower_invariant_keeps_one_character_for_one():
    assert _dotnet.lower_invariant("CoDeX") == "codex"
    assert _dotnet.lower_invariant("\u0130") == "\u0130"
    assert "\u0130".lower() != "\u0130"
    assert _dotnet.lower_invariant("\u212a") == "k"
    assert _dotnet.equals_ignore_case("MAIN", "main")
    assert not _dotnet.equals_ignore_case("main", "ma\u00adin")


def test_lengths_count_utf16_units_and_utf8_bytes():
    assert _dotnet.utf16_length("a\U0001f600") == 3
    assert _dotnet.utf8_byte_count("a\U0001f600\xe9") == 7
    assert _dotnet.utf8_byte_count("\ud800") == 3


def test_ignore_case_spells_out_letters_outside_classes_only():
    assert _dotnet.ignore_case("ak") == "[aA][kK\u212a]"
    assert _dotnet.ignore_case("\\s[a-f]x") == "\\s[a-f][xX]"
    assert _dotnet.ignore_case("[\\]a]b") == "[\\]a][bB]"
    pattern = _dotnet.compile_dotnet("rate\\slimit", ignore_case_letters=True)
    assert pattern.search("RATE\u3000LIMIT") and not pattern.search("rate\x1climit")
    assert not pattern.search("rate l\u0131mit") and not pattern.search("rate l\u0130mit")


# --------------------------------------------------------------------------------- defaults and shapes

def test_environment_defaults_to_the_process(monkeypatch):
    monkeypatch.setenv("REVIEW_MODEL_CODEX", " gpt-5.5 ")
    monkeypatch.setenv("REVIEW_EFFORT_CLAUDE", "MAX")
    monkeypatch.setenv("REVIEW_MAX_DIFF_BYTES", "30000")
    monkeypatch.delenv("REVIEW_MAX_SPEC_BYTES", raising=False)
    assert config.model_from_environment("codex") == "gpt-5.5"
    assert config.effort_from_environment("claude") == "max"
    assert budgets.max_diff_bytes_from_environment() == 30000
    assert budgets.max_spec_bytes_from_environment() == budgets.DEFAULT_MAX_SPEC_BYTES
    config.assert_model_configuration()
    monkeypatch.setenv("REVIEW_MAX_SPEC_BYTES", "1")
    with pytest.raises(ReviewConfigError, match="invalid REVIEW_MAX_SPEC_BYTES '1' \\(expected an integer from 4096"):
        config.assert_model_configuration()


def test_a_refusal_is_a_value_error_with_the_powershell_message():
    with pytest.raises(ValueError) as caught:
        config.resolve_backends("Gemini ", "")
    assert str(caught.value) == "unsupported review backend 'Gemini '"
    with pytest.raises(ReviewConfigError, match="^REVIEW_BACKENDS does not contain a supported backend$"):
        config.resolve_backends("auto", " , ")


def test_utf8_prefix_drops_a_lone_high_surrogate_at_the_cut():
    assert budgets.utf8_prefix("ab\ud800cd", 5) == "ab"
    assert budgets.utf8_prefix("ab\ud800cd", 6) == "ab\ud800c"
    assert budgets.utf8_prefix("a\U0001f600", 4) == "a"
    assert budgets.utf8_prefix("a\U0001f600", 5) == "a\U0001f600"
    assert budgets.utf8_prefix("a\nb\nc", 5, quoted=True) == "a"


def test_the_verdict_shapes_name_their_fields():
    review = "## Acceptance criteria\n**Met** a\n**Not met** b\nREVIEW_CRITERIA: 1/2\nREVIEW_VERDICT: FINDINGS 1"
    result = verdict.review_verdict(review, require_criteria=True)
    assert result == verdict.ReviewVerdict("findings", 1, 1, 2, "## Acceptance criteria\n**Met** a\n**Not met** b")
    assert verdict.review_verdict("Fine.\nREVIEW_VERDICT: CLEAN") == ("clean", 0, None, None, "Fine.")
    assert verdict.split_last_line("a\nb") == verdict.LastLine(rest="a", last="b")
    assert verdict.review_verdict("REVIEW_VERDICT: CLEAN", require_criteria=True) is None
    assert verdict.completed_review_text("x\nREVIEW_STATUS: COMPLETE") == "x"
    assert markers.marker_sha_from_body(f"<!-- AGENT-REVIEW: SHA={SHA_A.upper()} MODE=FULL -->") == SHA_A
    assert verdict.is_attempt_rate_limit("x" * 700 + "rate limit", "") is False
    assert markers.resolve_mode("full", "", False, "", "", False, "", "", "") == markers.ReviewModeDecision(
        "full", "requested mode is full"
    )


# ------------------------------------------------------------------------------------- under the gates

def _sonar_glob(path: str, pattern: str) -> bool:
    """Sonar's wildcards: ** spans folders, * and ? stay within one."""
    regex = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(regex.replace(r"\?", "[^/]"), path) is not None


def test_the_package_is_measured_linted_and_not_excluded_from_coverage():
    import configparser
    import json

    root = Path(__file__).parents[1]
    coveragerc = configparser.ConfigParser()
    coveragerc.read(root / ".coveragerc", encoding="utf-8")
    assert "review_runner" in coveragerc["run"]["source_pkgs"].split()
    properties = dict(
        line.split("=", 1) for line in (root / "sonar-project.properties").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    exclusions = properties["sonar.coverage.exclusions"].split(",")
    package = sorted(path.relative_to(root).as_posix() for path in (root / "ops/review/review_runner").glob("*.py"))
    assert package and not [path for path in package if any(_sonar_glob(path, glob) for glob in exclusions)]
    assert _sonar_glob("ops/review/run-review.ps1", "**/*.ps1") and not _sonar_glob("ops/review/x/y.py", "ops/*")
    # The ops/ Python that has no tests yet stays excluded.
    for path in ("ops/mitsuba_study.py", "ops/app-api/harness_app_api_proxy.py", "ops/egress/probe_sandbox_egress.py"):
        assert any(_sonar_glob(path, glob) for glob in exclusions), path
    assert "ops/review" in json.loads((root / "pyrightconfig.json").read_text(encoding="utf-8"))["include"]
