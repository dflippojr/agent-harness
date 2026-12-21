"""The Python review runner (ops/review/review_runner, #993) where it cannot or need not be checked against pwsh.

tests/test_review_runner.py runs each ported function against its PowerShell original. This file covers what that
cannot: inputs PowerShell answers through ICU collation, where Python gives the fail-closed answer instead, the .NET
string helpers themselves, and the defaults. It needs no pwsh, so the package keeps its coverage without one.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ops" / "review"))
from review_runner import _dotnet, _dotnet_tables, budgets, config, markers, scan, verdict, withhold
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


# ------------------------------------------------------------------- stage 2: the publication scan (#993)
#
# tests/test_review_runner.py compares every layer of the scan and Write-ReviewResult's decision with PowerShell. These
# need no pwsh: the rendered fixtures' verdicts, the decision's paths, the .NET helpers, and the places where the port
# answers differently from PowerShell, always by rejecting more.


FIXTURES = Path(__file__).parent / "fixtures" / "review_markdown"
MARKER = f"\r\n\r\n<!-- agent-review: sha={SHA_A} mode=full -->"


def _echo_renderer(text: str) -> str:
    return "<p>" + text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</p>"


@pytest.mark.parametrize("row", json.loads((FIXTURES / "rendered.json").read_text(encoding="utf-8")),
                         ids=lambda row: row["set"])
def test_rendered_fixtures_pass_or_fail_the_scan_as_recorded(row):
    # Each fixture holds GitHub's real rendering of the text; the published set passes and the rejected set fails.
    if row["set"] == "published":
        scan.assert_output_safe(row["text"], renderer=lambda _text: row["html"])
    else:
        with pytest.raises(scan.PublicationFailure) as failure:
            scan.assert_output_safe(row["text"], renderer=lambda _text: row["html"])
        assert all(line.startswith("Publication safety scan: rule ") for line in failure.value.warnings)
        assert str(failure.value) == scan.PUBLICATION_FAILURE


def test_a_clean_review_is_published_with_its_marker():
    published = withhold.publish_review("Looks good.\n\nREVIEW_VERDICT: CLEAN", " Reviewed the full diff ", "codex",
                                        MARKER, renderer=_echo_renderer, withhold_unsafe_lines=True)
    assert published.body == (
        "Reviewed the full diff\r\n\r\nLooks good.\n\nREVIEW_VERDICT: CLEAN\r\n\r\n---\r\nAutomated review backend: "
        f"**codex**.{MARKER}"
    )
    assert (published.withheld_lines, published.escaped_entities, published.log) == (0, 0, [])


def test_a_line_with_a_token_is_withheld_and_the_marker_dropped():
    review = "- app.py:1: keep this finding\n- app.py:2: exposed sk-synthetic12345678\n\nREVIEW_VERDICT: FINDINGS 2"
    published = withhold.publish_review(review, "Reviewed the full diff", "codex", MARKER, renderer=_echo_renderer,
                                        withhold_unsafe_lines=True)
    assert "- (line withheld by the publication safety scan)" in published.body
    assert "sk-synthetic" not in published.body and "agent-review" not in published.body
    assert published.withheld_lines == 1
    assert ("host", "Publication safety scan: withheld 1 line of the review (line 2); scanning the rest again.") in (
        published.log
    )
    assert published.log[0][0] == "warning" and "known-token-prefix" in published.log[0][1]
    # Without withholding, the same review is refused and nothing is published.
    with pytest.raises(withhold.PublicationRefused) as refused:
        withhold.publish_review(review, "Reviewed the full diff", "codex", MARKER, renderer=_echo_renderer)
    assert all(stream == "warning" for stream, _line in refused.value.log)


def test_an_unknown_entity_reference_is_escaped_and_keeps_the_marker():
    published = withhold.publish_review("Quotes &NoBreak; here.", "Reviewed the full diff", "codex", MARKER,
                                        renderer=_echo_renderer, withhold_unsafe_lines=True)
    assert "Quotes (entity: NoBreak) here." in published.body and published.body.endswith(MARKER)
    assert published.escaped_entities == 1 and published.withheld_lines == 0
    assert published.log[-1] == ("host", "Publication safety scan: the review passed with 1 entity reference escaped "
                                         "and is posted with its marker.")


@pytest.mark.parametrize(("review", "warning"), [
    ("only sk-synthetic12345678", "would leave no review content"),
    ("a <b\nc=d> tag across lines", "a rejection is not a path, credential or token on one line"),
    ("password =\n'abc12345'\nmore text here", "a rejection is not a path, credential or token on one line"),
    ("x <!-- agent-review\nsha=1 -->", "crosses a line or never closes"),
])
def test_a_review_that_cannot_be_withheld_is_refused(review, warning):
    with pytest.raises(withhold.PublicationRefused) as refused:
        withhold.publish_review(review, "Reviewed the full diff", "codex", MARKER, renderer=_echo_renderer,
                                withhold_unsafe_lines=True)
    assert warning in refused.value.log[-1][1]
    assert str(refused.value) == scan.PUBLICATION_FAILURE


def test_supplied_markers_are_removed_and_logged():
    published = withhold.publish_review("Fine. <!-- AGENT review: sha=1 -->", "c", "codex", "",
                                        renderer=_echo_renderer)
    assert "agent" not in published.body.lower()
    assert published.log == [("host", "Removed review markers from the review text; only the job writes them.")]


def test_a_failing_or_missing_renderer_fails_closed_without_the_text():
    def timeout(_text):
        raise scan.RendererError("GitHub's renderer did not answer within 30 s")

    def broken(text):
        raise RuntimeError(f"failed on {text}")

    for renderer, reason in ((timeout, "did not answer within 30 s"), (broken, "GitHub's renderer failed"),
                             (None, "could not be started")):
        with pytest.raises(scan.ScanRejected) as failure:
            scan.assert_output_safe("secret text", renderer=renderer)
        assert len(failure.value.warnings) == 1 and reason in failure.value.warnings[0]
        assert "secret text" not in failure.value.warnings[0]
    # Validated metadata is never rendered.
    scan.assert_output_safe("main", credentials_only=True)


def test_the_github_form_is_scanned_after_the_local_forms_pass():
    with pytest.raises(scan.ScanRejected) as failure:
        scan.assert_output_safe("plain words", renderer=lambda _text: "<p>/home/someone \u202e</p>")
    assert [line.split(" form")[0] for line in failure.value.warnings] == [
        "Publication safety scan: rule bidi-control matched the github",
        "Publication safety scan: rule bidi-control matched the github-decoded",
        "Publication safety scan: rule profile-segment matched the github",
        "Publication safety scan: rule profile-segment matched the github-decoded",
    ]


def test_local_scan_hits_name_rule_form_and_offset_only():
    hits = scan.local_scan_hits("x " + "Ab1" * 20 + " C:\\x\n\u202e")
    assert "rule long-token matched the raw form at offset 2 (length 60, classes lowercase+uppercase+digit)" in hits
    assert "rule absolute-root matched the raw form at offset 63 (length 3)" in hits
    assert "rule bidi-control matched the raw form at offset 68 (length 1)" in hits
    assert scan.local_scan_hits("\U0001f600 /home/x") == [
        "rule profile-segment matched the raw form at offset 3 (length 5)",
    ]
    assert scan.local_scan_hits("token: abc12345", credentials_only=True) == [
        "rule credential-assignment matched the raw form at offset 0 (length 15)",
    ]


def test_known_paths_mask_citations(tmp_path):
    known = scan.repository_paths([], ["a/home/x.md"])
    assert scan.local_scan_hits("see a/home/x.md.", known_paths=known) == []
    assert scan.local_scan_hits("see a/home/x.md.") and scan.local_scan_hits("see a/home/x.mdx", known_paths=known)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "Users").mkdir()
    (tmp_path / "Users" / "caf\u00e9.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    index = scan.list_index_paths(str(tmp_path))
    assert index == ['"Users/caf\\303\\251.md"']
    assert "Users/caf\u00e9.md" in scan.repository_paths(index)
    assert scan.list_index_paths("") == [] and scan.list_index_paths(str(tmp_path / "missing")) == []


@pytest.mark.parametrize(("quoted", "decoded"), [
    ("plain/name.py", "plain/name.py"),
    ('"tab\\there"', "tab\there"),
    ('"caf\\303\\251"', "caf\u00e9"),
    ('"latin\\351"', "latin\ufffd"),
    ('"bad\\q"', '"bad\\q"'),
    ('"trailing\\"', '"trailing\\"'),
    ('"\\777"', '"\\777"'),
    ('"unclosed', '"unclosed'),
    ('"', '"'),
])
def test_git_quoted_paths_decode_or_stay_as_they_are(quoted, decoded):
    assert scan.git_quoted_path(quoted) == decoded


def test_repository_paths_skip_names_that_could_hide_an_absolute_path():
    assert scan.repository_paths([], ["/etc/x", "a:b", "../up", "", "ok/\u2215x"]) == ["ok/\u2215x"]
    assert scan.repository_paths([], ["notes/[x].md"]) == ["notes/[x].md", "notes/x.md"]


def test_diagnostic_tails_are_redacted():
    stderr = "\n".join(["line"] * 30 + ["error at C:\\Users\\me\\file", "token=abc12345 here", "see &#47;home&#47;me"])
    tail = scan.diagnostic_tail(stderr, max_lines=4, max_characters=200, newline="\n")
    assert scan.diagnostic_tail("a\nb") == f"a{os.linesep}b"
    assert tail.split("\n") == ["line", "error at [REDACTED PATH]", "token=[REDACTED] here", "[REDACTED LINE]"]
    assert scan.diagnostic_tail("  ") == "" and scan.diagnostic_tail(None) == ""
    assert len(scan.diagnostic_tail("x" * 50, max_characters=10)) == 10


def test_withheld_output_keeps_markers_and_counts_what_is_left():
    found = withhold.withheld_output("> - item sk-synthetic12345678\n\nReal text.")
    assert found is not None
    assert found.text == "> - (line withheld by the publication safety scan)\n\nReal text."
    assert (found.lines, found.kept_lines) == ([1], 1)
    # A form that moves text between lines makes the lines impossible to tell apart.
    assert withhold.withheld_output("[a](b\n'x') /home/y") is None
    assert withhold.escaped_entity_output("no references") == withhold.Escaped("no references", 0, [])


@pytest.mark.parametrize(("text", "count"), [
    ("", 0), ("---\n***\n| - |", 0), ("# Heading\n\nText", 1), ("Title\n===", 0), ("- [ ] \n> >", 0),
    ("[a]: /x 'title'\n[^1]: note\n    more\n\nreal", 1), ("[a]:\n/x\n'multi\nline'\ntext", 1),
    ("<script>\nx\n</SCRIPT>\ny", 1), ("&#x3164;\u115f &nbsp;", 0), ("```\n<b>code</b>\n```", 1), ("`<x>` y", 1),
    ("- a\n---", 1), ("[a]: <x>\n(title)", 0), ("[a]: x \"open\ncontinues\"\nafter", 1),
])
def test_substantive_lines_count_only_visible_text(text, count):
    assert withhold.substantive_lines(_dotnet.to_units(text)) == count


def test_rule_matches_that_cross_a_line_break_are_found():
    assert not withhold.rule_matches_stay_on_lines("password =\n'abc12345'")
    assert withhold.rule_matches_stay_on_lines("password = 'abc12345'\nnext")
    # An earlier match on the first line does not hide a later one that crosses the break.
    assert not withhold.rule_matches_stay_on_lines("token=abc12345 password =\n'abc12345'")
    assert not withhold.rule_matches_stay_on_lines("[a](b\n'x')")


def test_the_entity_table_fails_closed_when_it_cannot_be_read(tmp_path, monkeypatch):
    for content in (None, "", "bad line\n", "x;\tzz\n"):
        path = tmp_path / "entities.tsv"
        if content is not None:
            path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(scan, "HTML5_ENTITY_TABLE_PATH", path)
        scan.html5_entity_table.cache_clear()
        assert scan.html5_entity_table() is None
        assert withhold.escaped_entity_output("&NoBreak; x") is None
        path.unlink(missing_ok=True)
    monkeypatch.undo()
    scan.html5_entity_table.cache_clear()
    table = scan.html5_entity_table()
    assert table is not None
    assert scan.rendered_entity_text("nbspX", table) == "\xa0X;"
    assert scan.rendered_entity_text("NoBreak", table) == "\u2060"
    assert scan.rendered_entity_text("unknownname", table) == "&unknownname;"


# ---------------------------------------------------- stage 2: where the port rejects more than PowerShell

def test_link_destinations_nested_past_the_modelled_depth_fail_closed():
    # PowerShell's balancing group reads any depth; the port spells out DESTINATION_DEPTH levels and rejects deeper.
    depth = scan.DESTINATION_DEPTH
    # The link's own parenthesis counts as the first level.
    assert scan.find_unmodeled_markup("[a](" + "(" * (depth - 1) + "x" + ")" * (depth - 1) + ")") is None
    deeper = "[a](" + "(" * depth + "x" + ")" * depth + ")"
    assert scan.find_unmodeled_markup(deeper) == scan.Find("link-depth", 3 + depth, 1)


@pytest.mark.parametrize("name", ["rub\u00ady", "ru\u200bby", "d\u0131r"])
def test_hidden_elements_and_dir_compare_at_least_as_loosely_as_collation(name):
    # PowerShell's -contains ignores what ICU collation ignores; the port also reads a dotless i as i.
    text = f"<b {name}=rtl>x" if name.startswith("d") else f"<{name}>x"
    found = scan.find_unmodeled_markup(text)
    assert found is not None and found.rule == "raw-html"


# ---------------------------------------------------- stage 2: the .NET helpers

def test_translate_follows_dotnet_classes_and_case():
    assert _dotnet.regex("(?i)k").fullmatch("\u212a")
    assert _dotnet.regex("(?i)[a-z]").fullmatch("\u212a") and not _dotnet.regex("[a-z]").fullmatch("\u212a")
    assert _dotnet.regex("(?i:ab)c").fullmatch("ABc") and not _dotnet.regex("(?i:ab)c").fullmatch("ABC")
    assert _dotnet.regex("\\p{L}").fullmatch("\u00e9") and not _dotnet.regex("\\p{L}").search("\U0001d400")
    assert _dotnet.regex("\\bx\\b").search("a x b") and not _dotnet.regex("\\bx\\b").search("\u200dx")
    assert _dotnet.regex("(?<n>[\\s\\S])\\z").fullmatch("\n")
    assert _dotnet.regex("[^\\d\\x41-\\x42\\u0043\\t]").fullmatch("D")
    assert not _dotnet.regex("\\S").search("\u3000") and _dotnet.regex("\\W\\D").fullmatch("--")
    assert _dotnet.regex("[\\x00-\\x1f]").fullmatch("\x1c")
    assert _dotnet.regex("[\\n\\r-\\u000f]").fullmatch("\x0e")
    assert _dotnet.regex("[a\\-]").fullmatch("-") and _dotnet.regex("[\\]x]").fullmatch("]")
    assert _dotnet.regex("[+-\\x2f]").fullmatch(".")


def test_culture_comparisons_skip_ignorable_and_respect_combining_characters():
    assert _dotnet.culture_index_of("a\u00ad<b", "<") == 2
    assert _dotnet.culture_index_of("a<\u0338b<", "<") == 4
    assert _dotnet.culture_index_of("x\n\u0301", "\n") == 1
    assert _dotnet.culture_starts_with("\u00ad<div>", "<") and not _dotnet.culture_starts_with("<\u0301", "<")
    assert not _dotnet.culture_starts_with("x<", "<") and _dotnet.culture_starts_with("<", "<")
    assert _dotnet.culture_ends_with('x"\u00ad', '"') and not _dotnet.culture_ends_with('x"\u0301', '"')
    assert _dotnet._in_ranges(_dotnet_tables.EQUALS_IGNORED, "\u00ad")


@pytest.mark.parametrize(("escaped", "decoded"), [
    ("%41%c3%a9", "A\u00e9"), ("%E2%82%AC%F0%9F%98%80", "\u20ac\U0001f600"), ("%C3%28", "%C3("), ("%ED%A0%80", "%ED%A0%80"),
    ("%C0%AF", "%C0%AF"), ("%E0%80%AF", "%E0%80%AF"), ("%F4%90%80%80", "%F4%90%80%80"), ("%E2%82", "%E2%82"),
    ("%2", "%2"), ("%%41", "%A"), ("100%", "100%"), ("%FF", "%FF"),
])
def test_unescape_data_string_keeps_invalid_utf8_escaped(escaped, decoded):
    assert _dotnet.from_units(_dotnet.unescape_data_string(_dotnet.to_units(escaped))) == decoded


@pytest.mark.parametrize(("encoded", "decoded"), [
    ("&amp;&lt;&apos;&nbsp;", "&<'\xa0"), ("&#65;&#x42;&# 67;&#+68;&#-0;", "ABCD\x00"), ("&#xD800;&#1114112;", "&#xD800;&#1114112;"),
    ("&#128512;", "\U0001f600"), ("&amp", "&amp"), ("&a&amp;", "&a&"), ("&NoBreak;&#x;", "&NoBreak;&#x;"),
    ("&#99999999999;&#x1FFFFFFFF;", "&#99999999999;&#x1FFFFFFFF;"), ("&#-1;", "&#-1;"), ("&#xZ;", "&#xZ;"),
])
def test_html_decode_reads_only_terminated_html4_references(encoded, decoded):
    assert _dotnet.from_units(_dotnet.html_decode(_dotnet.to_units(encoded))) == decoded


def test_utf16_units_round_trip_and_normalize():
    units = _dotnet.to_units("a\U0001f600")
    assert units == "a\ud83d\ude00" and _dotnet.from_units(units) == "a\U0001f600"
    assert _dotnet.normalize_kc("\ufb01\uff0f") == "fi/"
    with pytest.raises(ValueError, match="Invalid Unicode"):
        _dotnet.normalize_kc("\ud83d")
    assert _dotnet.replace_ci("ABC", "b", "x") == "AxC" and _dotnet.loosely_in(["codex"], "CODEX")


# ------------------------------------------------- visible content: the allowlist (#986), no pwsh needed
#
# A kept line is content only when PowerShell's denylist reading counts it AND it holds a letter (Lu, Ll, Lt, Lm,
# Lo) or decimal digit (Nd) in text a reader sees. Each row: the line, whether the port counts it, and whether
# PowerShell's reading (powershell_parity=True) does. A row never has the port counting what PowerShell does not.

VISIBLE_CONTENT_TABLE = [
    # letters and digits in normal text
    ("Plain text.", True, True),
    ("42", True, True),
    ("caf\u00e9 \u0436 \u4e2d \u0663", True, True),
    ("\u02b0 modifier letter", True, True),
    ("- [x] done", True, True),
    ("[visible label](https://example.com/x)", True, True),
    ("`code`", True, True),
    ("| a | b |", True, True),
    # no letter or digit at all
    ("--- *** ___", False, False),
    ("| --- | :-: |", False, False),
    ("&nbsp; &#160;", False, False),
    # PowerShell counts these, but a reader sees no letter or digit
    ("[\u00a0](https://example.com/only-the-destination-has-letters)", False, True),
    ("![\u00a0](diagram.png \"a title\")", False, True),
    ("[\u00a0][reference]", False, True),
    ("&ZeroWidthSpace;", False, True),
    ("&NoBreak;&InvisibleTimes;", False, True),
    ("\u00b2 \u2460 \u2167", False, True),   # superscript two, circled one, Roman numeral eight: numbers, not digits
    ("\u00bd", False, True),                # vulgar fraction one half
]


@pytest.mark.parametrize(("line", "counts", "powershell_counts"), VISIBLE_CONTENT_TABLE)
def test_visible_content_is_an_allowlist_of_letters_and_digits(line, counts, powershell_counts):
    units = _dotnet.to_units(line)
    assert withhold.substantive_lines(units) == int(counts)
    assert withhold.substantive_lines(units, powershell_parity=True) == int(powershell_counts)
    assert counts <= powershell_counts


@pytest.mark.parametrize("char", ["\u0300", "\u20dd", "\u2800", "\ue000", "\U0001d400", "\U0001f600", "\u3000"])
def test_visible_content_ignores_marks_symbols_private_use_and_astral_letters(char):
    # A combining mark, an enclosing mark, a blank braille pattern, a private-use character, a mathematical bold A
    # and an emoji: none is a letter or digit as the scan reads UTF-16 code units, alone or around punctuation.
    assert not withhold.has_visible_content(_dotnet.to_units(f"* {char} *"))


def test_visible_content_counts_nothing_without_the_entity_table(monkeypatch):
    monkeypatch.setattr(withhold.scan, "html5_entity_table", lambda: None)
    assert withhold.substantive_lines(_dotnet.to_units("Plain text.")) == 0
    assert withhold.substantive_lines(_dotnet.to_units("Plain text."), powershell_parity=True) == 1


def test_a_review_withheld_down_to_invisible_text_is_refused():
    # PowerShell would publish the second line as the review's content; it shows no letter or digit.
    review = "- app.py:1: exposed sk-synthetic12345678\n[\u00a0](https://example.com/hidden-words)"
    with pytest.raises(withhold.PublicationRefused) as refused:
        withhold.publish_review(review, "Reviewed the full diff", "codex", MARKER, renderer=_echo_renderer,
                                withhold_unsafe_lines=True)
    assert any("would leave no review content" in line for _, line in refused.value.log)
    published = withhold.publish_review(review, "Reviewed the full diff", "codex", MARKER, renderer=_echo_renderer,
                                        withhold_unsafe_lines=True, powershell_parity=True)
    assert published.withheld_lines == 1


def test_code_span_markup_blanking_matches_the_powershell_regex_without_backtracking():
    # Measure-ReviewSubstantiveLines' -replace, which backtracks quadratically on a long line of backticks; the port
    # scans the runs instead and must give the same answer.
    import random

    spans = re.compile("(?<![\\\\`])(`+)(?!`)(.+?)(?<!`)\\1(?!`)")

    def powershell(line: str) -> str:
        return spans.sub(lambda m: m.group(1) + re.sub("[<>&]", " ", m.group(2)) + m.group(1), line)

    rng = random.Random(993)
    lines = ["".join(rng.choice("``\\<a&> ") for _ in range(rng.randint(0, 24))) for _ in range(5000)]
    lines += ["`<a>` and ``<b>`` \\`<c>` ```<d>```", "``x`` `y` ``z", "\\``<e>``"]
    assert [withhold._blank_code_span_markup(line) for line in lines] == [powershell(line) for line in lines]
    assert withhold._blank_code_span_markup("`x" * 50000 + "``").count("`") == 50002
