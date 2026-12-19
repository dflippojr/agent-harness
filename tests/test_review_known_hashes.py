"""Known hashes in literal code (#986, Decisions: "Fenced hashes"; #993 stage 2).

The publication scan's long-token rule rejects any 40-character token, so a review that quotes a commit SHA or a
digest in a code block was withheld or refused. The port lets one through only when all of these hold:

- it is inside literal code, as `scan.literal_code_ranges` defines it;
- it is exactly 40 or 64 lowercase hex characters, optionally prefixed `sha1:`, `sha256:` or `sha256-`;
- that exact string (prefix included) is a whole token of the reviewed diff, or one of the PR's own commit SHAs
  (head, base, merge base, incremental range).

Prose, any other digest, uppercase, the wrong length and a right-shaped hash the job does not already have keep
today's answer. The credential, bearer and token-prefix rules do not change, so a known hash in a credential
assignment is still refused. run-review.ps1 has no such exemption: here, and only with `known_hashes` given, the port
publishes reviews PowerShell refuses (tests/test_review_runner.py checks that against pwsh).
"""

from __future__ import annotations

import html
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ops" / "review"))
from review_runner import scan, withhold

H40 = "3f9a0c2e7b14d85a6c0e9f3b2d71a4c8e5f60b19"
H64 = H40 + "7c2d4e6f8a0b1c3d5e7f9a1b"
HEAD = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
BASE = "0f1e2d3c4b5a69788796a5b4c3d2e1f0aa55bb66"
MERGE_BASE = "9e8d7c6b5a4f30211203f4a5b6c7d8e9f0a1b2c3"
RANGE_START = "5c4b3a29180f7e6d5c4b3a29180f7e6d5c4b3a20"
SHAS = (HEAD, BASE, MERGE_BASE, RANGE_START)
COVERAGE = "Reviewed the full diff"
LABEL = "codex"
MARKER = f"\r\n\r\n<!-- agent-review: sha={HEAD} mode=full -->"


def fence(value: str) -> str:
    return f"The lock file now pins this build.\n\n```text\n{value}\n```\n\nNo other change."


def inline(value: str) -> str:
    return f"The lock file now pins `{value}`, which matches the release."


def diff(*added: str) -> str:
    lines = ["diff --git a/deps.lock b/deps.lock", "--- a/deps.lock", "+++ b/deps.lock", "@@ -1,1 +1,2 @@"]
    return "\n".join(lines + [f"+{line}" for line in added]) + "\n"


def render(text: str) -> str:
    """A stand-in for GitHub's renderer: the text itself, encoded, as tests/test_review_runner.py's stub does."""
    return "<p>" + html.escape(text) + "</p>"


def publish(text: str, known: frozenset[str] = frozenset(), withhold_lines: bool = False) -> withhold.Publication:
    return withhold.publish_review(text, COVERAGE, LABEL, MARKER, renderer=render,
                                   withhold_unsafe_lines=withhold_lines, known_hashes=known)


def refused(text: str, known: frozenset[str] = frozenset()) -> bool:
    try:
        publish(text, known)
    except withhold.PublicationRefused:
        return True
    return False


# (id, review text, diff, commit SHAs): each is refused today and published with the known hashes.
ACCEPTED = [
    ("fence-40-in-diff", fence(H40), diff(H40), ()),
    ("fence-64-in-diff", fence(H64), diff(H64), ()),
    ("fence-sha1-colon-in-diff", fence(f"sha1:{H40}"), diff(f"sha1:{H40}"), ()),
    ("fence-sha256-colon-in-diff", fence(f"sha256:{H64}"), diff(f"sha256:{H64}"), ()),
    ("fence-sha256-dash-in-diff", fence(f"sha256-{H64}"), diff(f"sha256-{H64}"), ()),
    ("fence-with-text-around", fence(f"version = 2  # {H40} pinned"), diff(f"rev {H40}"), ()),
    ("inline-40-in-diff", inline(H40), diff(H40), ()),
    ("inline-64-in-diff", inline(H64), diff(f"digest: {H64}"), ()),
    ("inline-sha256-dash-in-diff", inline(f"sha256-{H64}"), diff(f"sha256-{H64}"), ()),
    ("fence-removed-line-of-diff", fence(H40), diff().replace("@@ -1,1 +1,2 @@", f"@@ -1,1 +1,2 @@\n-{H40}"), ()),
    ("fence-context-line-of-diff", fence(H40), diff().replace("@@ -1,1 +1,2 @@", f"@@ -1,1 +1,2 @@\n {H40}"), ()),
    ("fence-head-sha", fence(HEAD), "", SHAS),
    ("inline-base-sha", inline(BASE), "", SHAS),
    ("fence-merge-base-sha", fence(MERGE_BASE), "", SHAS),
    ("inline-incremental-range-sha", inline(RANGE_START), "", (HEAD, RANGE_START)),
    ("two-fences-same-hash", fence(H40) + "\n\n" + fence(H40), diff(H40), ()),
    ("fence-and-inline-two-hashes", fence(H40) + "\n\n" + inline(HEAD), diff(H40), SHAS),
]


@pytest.mark.parametrize(("text", "diff_text", "shas"), [row[1:] for row in ACCEPTED], ids=[row[0] for row in ACCEPTED])
def test_a_known_hash_in_literal_code_is_published(text, diff_text, shas):
    known = scan.known_hashes(diff_text, shas)
    assert refused(text), "the row must be refused without the known hashes, or it tests nothing"
    published = publish(text, known)
    assert published.withheld_lines == 0
    assert published.body.startswith(f"{COVERAGE}\r\n\r\n{text.strip()}\r\n")
    assert published.body.endswith(MARKER)


# (id, review text, diff, commit SHAs, refused today): each keeps today's answer with the known hashes.
NEAR_MISSES = [
    ("uppercase-hex", fence(H40.upper()), diff(H40.upper()), (), True),
    ("mixed-case-hex", fence(H40[:20] + H40[20:].upper()), diff(H40[:20] + H40[20:].upper()), (), True),
    ("39-characters-is-no-long-token", fence(H40[:39]), diff(H40[:39]), (), False),
    ("41-characters", fence(H40 + "a"), diff(H40 + "a"), (), True),
    ("63-characters", fence(H64[:63]), diff(H64[:63]), (), True),
    ("65-characters", fence(H64 + "a"), diff(H64 + "a"), (), True),
    ("sha1-prefix-on-41", fence(f"sha1:{H40}a"), diff(f"sha1:{H40}a"), (), True),
    ("absent-from-diff-and-shas", fence(H40), diff(H64), SHAS, True),
    ("absent-with-no-diff-or-shas", fence(H40), "", (), True),
    ("same-hash-in-prose", f"The lock file now pins {H40}.", diff(H40), (), True),
    ("same-hash-in-a-heading", f"# Pinned {H40}\n\nDone.", diff(H40), (), True),
    ("code-and-prose-copies", fence(H40) + f"\n\nIt pins {H40}.", diff(H40), (), True),
    ("prose-first-then-code", f"It pins {H40}.\n\n" + fence(H40), diff(H40), (), True),
    ("in-diff-only-inside-a-longer-token", fence(H40), diff(f"x{H40}", f"{H40}_v2", f"v1-{H40}"), (), True),
    ("in-diff-only-after-a-token-character", fence(H40), diff(f"={H40}", f"/{H40}"), (), True),
    ("diff-line-prefix-of-a-longer-hash", fence(H64[:40]), diff(H64), (), True),
    ("diff-has-bare-review-has-sha256-colon", fence(f"sha256:{H64}"), diff(H64), (), True),
    ("diff-has-sha256-dash-review-has-bare", fence(H64), diff(f"sha256-{H64}"), (), True),
    ("review-hash-inside-a-longer-token", fence(f"x{H40}"), diff(f"x{H40}", H40), (), True),
    ("review-hash-joined-by-underscore", fence(f"{H40}_v2"), diff(H40), (), True),
    ("uppercase-commit-sha-in-set", fence(HEAD), "", (HEAD.upper(),), True),
    ("commit-sha-with-a-prefix", fence(f"sha1:{HEAD}"), "", SHAS, True),
    ("short-commit-sha-in-set", fence(HEAD), "", (HEAD[:12],), True),
    ("link-target-is-not-literal-code", f"See [the build](https://example.invalid/{H40}).", diff(H40), (), True),
    ("prose-copy-joined-by-a-comment", f"Pins.\n\n```text\n<!-- {H40}\n```\n\n-->\n\nIt pins {H40[:20]}<!-- -->{H40[20:]}.",
     diff(H40), (), True),
]


@pytest.mark.parametrize(("text", "diff_text", "shas", "refused_today"), [row[1:] for row in NEAR_MISSES],
                         ids=[row[0] for row in NEAR_MISSES])
def test_a_near_miss_keeps_todays_answer(text, diff_text, shas, refused_today):
    known = scan.known_hashes(diff_text, shas)
    assert refused(text) is refused_today
    assert refused(text, known) is refused_today


# (id, review text): a known hash in literal code beside a credential, bearer or token-prefix match is still refused.
CREDENTIAL_ROWS = [
    ("credential-assignment-quoted", fence(f'token = "{H40}"')),
    ("credential-assignment-bare", fence(f"password: {H40}")),
    ("api-key-assignment-inline", inline(f"api_key={H64}")),
    ("bearer", fence(f"Authorization: Bearer {H40}")),
    ("known-token-prefix", fence(f"sk-{H40}")),
    ("github-token-prefix", inline(f"ghp_{H40}")),
]


@pytest.mark.parametrize("text", [row[1] for row in CREDENTIAL_ROWS], ids=[row[0] for row in CREDENTIAL_ROWS])
def test_a_known_hash_never_excuses_a_credential_bearer_or_token_prefix(text):
    known = scan.known_hashes(diff(H40, H64, f"sk-{H40}", f"ghp_{H40}"), SHAS)
    assert refused(text)
    assert refused(text, known)


def test_only_the_unknown_hash_line_is_withheld():
    text = f"Two pins changed.\n\n```text\n{H40}\n{H64}\n```\n\nThe first is in the diff."
    known = scan.known_hashes(diff(H40), ())
    published = publish(text, known, withhold_lines=True)
    assert published.withheld_lines == 1
    assert H40 in published.body
    assert H64 not in published.body
    assert scan.WITHHELD_LINE in published.body
    today = publish(text, withhold_lines=True)
    assert today.withheld_lines == 2
    assert H40 not in today.body


def test_a_prose_copy_is_withheld_while_the_code_copy_stays():
    text = f"It pins {H40}.\n\n```text\n{H40}\n```\n\nThe pin is in the diff."
    published = publish(text, scan.known_hashes(diff(H40), ()), withhold_lines=True)
    assert published.withheld_lines == 1
    assert published.body.count(H40) == 1
    assert f"```text\n{H40}\n```" in published.body


def test_the_github_form_does_not_excuse_more_copies_than_the_raw_code_holds():
    # A renderer that shows the hash twice where the review has one code copy: the second copy is checked.
    text = fence(H40)
    known = scan.known_hashes(diff(H40), ())
    assert publish(text, known).body
    with pytest.raises(withhold.PublicationRefused):
        withhold.publish_review(text, COVERAGE, LABEL, MARKER, renderer=lambda body: render(body) + f"<p>{H40}</p>",
                                known_hashes=known)


def test_known_hashes_come_from_whole_diff_tokens_and_valid_shas_only():
    diff_text = diff(
        H40,
        f"sha256-{H64}",
        f"digest sha256:{H64}",
        f"x{HEAD}",
        f"{BASE}_v2",
        H40.upper(),
        H40[:39],
    ) + f"-{MERGE_BASE}\n {RANGE_START}\n"
    shas = (HEAD, BASE.upper(), "not-a-sha", H64[:40] + "z", RANGE_START[:7])
    assert scan.known_hashes(diff_text, shas) == frozenset({
        H40, f"sha256-{H64}", f"sha256:{H64}", HEAD, MERGE_BASE, RANGE_START,
    })


def test_without_known_hashes_the_scan_answers_as_today():
    text = fence(H40)
    assert scan.known_hashes("", ()) == frozenset()
    assert refused(text, frozenset())
    with pytest.raises(scan.ScanRejected):
        scan.assert_output_safe(text, renderer=render)
    scan.assert_output_safe(text, renderer=render, known_hashes=scan.known_hashes(diff(H40), ()))


def test_a_form_that_moves_text_cannot_carry_the_excuse_to_a_prose_copy():
    # The html form removes a comment from the fence to the --> after it, which drops the code copy, and joins the
    # two halves of the prose copy. The excuse is positional, so the joined copy is a hit in every such form.
    text = f"Pins.\n\n```text\n<!-- {H40}\n```\n\n-->\n\nIt pins {H40[:20]}<!-- -->{H40[20:]}.\n"
    known = scan.known_hashes(diff(H40), ())
    hits = scan.local_scan_hits(text, known_hashes=known)
    assert any(hit.startswith("rule long-token matched the html form") for hit in hits)
    blanked = scan.exempt_hashes(text, known)
    assert blanked is not None and blanked.counts == {H40: 1}
    assert len(blanked.token_text) == len(text) and blanked.token_text.count(H40) == 0
    assert blanked.token_text.replace("." * 40, H40, 1) == text
