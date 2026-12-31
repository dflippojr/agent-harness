"""What can follow a tested commit on main, and whether that commit still deploys (#1345).

One history for both places that decide: `guard` (`ci_gate.deploy_decision`, tests/test_ci_gate.py) and
ops/harness/deploy-ci.ps1 after the queue wait (tests/test_deploy_ci_linux.py). Standard library only, because CI's
deploy-linux job installs nothing but pytest. `git fast-import` writes every commit at once, with fixed dates and no
working tree, so the commit ids are the same on every system and no test waits for a clock.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Mapping, Union

# The most docs regeneration commits that may follow the tested one (ci_gate.MAX_DOCS_COMMITS).
LIMIT = 20
DOCS_SUBJECT = "Docs: regenerate fragment regions [skip ci] (#2)"
MISSING = "f" * 40  # a commit that no repository has

Change = Union[bytes, None, tuple[str, bytes]]  # new content, a deletion, or (mode, content)


def region(name: str, body: str) -> str:
    return f"<!-- generated:begin {name} -->\n{body}<!-- generated:end {name} -->\n"


def readme(index: str = "old index\n", components: str = "old components\n") -> bytes:
    return ("# Harness\nIntro.\n" + region("readme-components", components) + "Between.\n"
            + region("readme-docs-index", index) + "End.\n").encode()


def admin(rows: str = "| old |\n", *, before: str = "Before \u2192\n", after: str = "After.\n") -> bytes:
    return (f"# Admin API\n{before}" + region("admin-api-endpoints", rows) + after).encode()


@dataclass(frozen=True)
class Case:
    name: str
    deploys: bool
    tip: int  # the fast-import mark of main's tip


class History:
    """A `git fast-import` stream; each commit is known by its mark."""

    def __init__(self) -> None:
        self.stream = bytearray()
        self.marks = 0

    def _data(self, content: bytes) -> None:
        self.stream += b"data %d\n" % len(content) + content + b"\n"

    def commit(self, message: str, changes: Mapping[str, Change], *parents: int) -> int:
        self.marks += 1
        self.stream += b"commit refs/heads/c%d\nmark :%d\n" % (self.marks, self.marks)
        self.stream += b"committer ci <ci@example.invalid> %d +0000\n" % (1_700_000_000 + self.marks)
        self._data(message.encode())
        for word, parent in zip(("from", "merge"), parents, strict=False):
            self.stream += f"{word} :{parent}\n".encode()
        for path, change in changes.items():
            if change is None:
                self.stream += f"D {path}\n".encode()
                continue
            mode, content = change if isinstance(change, tuple) else ("100644", change)
            self.stream += f"M {mode} inline {path}\n".encode()
            self._data(content)
        return self.marks

    def docs(self, changes: Mapping[str, Change], *parents: int) -> int:
        return self.commit(DOCS_SUBJECT, changes, *parents)


HISTORY = History()
# What is live, the tested commit after it, that commit's docs regeneration, and a code commit after both.
LIVE = HISTORY.commit("Base", {
    "README.md": readme(), "docs/admin-api.md": admin(), "docs/notes.md": b"notes\n",
    "docs/other.md": region("admin-api-endpoints", "x\n").encode(), "harness/app.py": b"x = 1\n"})
TESTED = HISTORY.commit("Code (#1)", {"harness/app.py": b"x = 2\n"}, LIVE)
DOCS = HISTORY.docs({"docs/admin-api.md": admin("| new |\n")}, TESTED)
NEXT = HISTORY.commit("More code (#3)", {"harness/app.py": b"x = 3\n"}, DOCS)


def _cases() -> list[Case]:
    h = HISTORY
    new = admin("| new |\n")
    code = {"harness/app.py": b"x = 9\n"}
    cases = [
        Case("nothing-after-it", True, TESTED),
        Case("one-docs-commit", True, DOCS),
        Case("two-docs-commits", True, h.docs({"README.md": readme("new\n", "new\n")}, DOCS)),
        Case("code", False, h.commit("Code", code, TESTED)),
        Case("code-under-the-docs-subject", False, h.docs(code, TESTED)),
        Case("docs-then-code", False, NEXT),
        Case("code-then-docs", False, h.docs({"docs/admin-api.md": new}, h.commit("Code", code, TESTED))),
        Case("code-and-docs-in-one-commit", False, h.docs({"docs/admin-api.md": new, **code}, TESTED)),
        Case("code-then-its-revert", False, h.docs({"harness/app.py": b"x = 2\n"}, h.docs(code, TESTED))),
        # Its own CI run can pass, so two commits would deploy and the older one could finish last.
        Case("region-without-skip-ci", False, h.commit("Edit a table", {"docs/admin-api.md": new}, TESTED)),
        Case("skip-ci-below-the-subject", False,
             h.commit("Edit a table\n\n[skip ci]", {"docs/admin-api.md": new}, TESTED)),
        Case("text-before-the-region", False, h.docs({"docs/admin-api.md": admin(before="Changed\n")}, TESTED)),
        Case("text-after-the-region", False, h.docs({"docs/admin-api.md": admin(after="Changed\n")}, TESTED)),
        Case("text-between-two-regions", False,
             h.docs({"README.md": readme().replace(b"Between.", b"Changed.")}, TESTED)),
        Case("line-ends-outside-the-region", False,
             h.docs({"docs/admin-api.md": admin(after="After.\r\n")}, TESTED)),
        Case("marker-removed", False, h.docs(
            {"docs/admin-api.md": admin().replace(b"<!-- generated:end admin-api-endpoints -->\n", b"")}, TESTED)),
        Case("marker-twice", False, h.docs(
            {"docs/admin-api.md": admin(region("admin-api-endpoints", "| new |\n"))}, TESTED)),
        Case("region-swallows-the-next-one", False, h.docs(
            {"README.md": readme(components="new\n" + region("readme-docs-index", "new\n"))}, TESTED)),
        Case("another-docs-file", False, h.docs({"docs/notes.md": b"changed\n"}, TESTED)),
        Case("markers-in-another-file", False,
             h.docs({"docs/other.md": region("admin-api-endpoints", "new\n").encode()}, TESTED)),
        Case("generated-file-deleted", False, h.docs({"docs/admin-api.md": None}, TESTED)),
        Case("generated-file-renamed", False,
             h.docs({"docs/admin-api.md": None, "docs/admin.md": admin()}, TESTED)),
        Case("generated-file-added", False,
             h.docs({"docs/app-api.md": region("app-api-endpoints", "new\n").encode()}, TESTED)),
        Case("generated-file-made-executable", False, h.docs({"docs/admin-api.md": ("100755", new)}, TESTED)),
        Case("generated-file-made-a-link", False, h.docs({"docs/admin-api.md": ("120000", b"notes.md")}, TESTED)),
        Case("empty-commit", False, h.docs({}, TESTED)),
        Case("merge-of-docs-commits", False, h.docs({}, DOCS, h.docs({"README.md": readme("new\n")}, TESTED))),
        Case("merge-with-the-tested-commit-second", False, h.docs({"docs/admin-api.md": new}, LIVE, TESTED)),
        # Force pushes: main went back, or to a history without the tested commit.
        Case("main-went-back", False, LIVE),
        Case("main-went-elsewhere", False, h.docs({"docs/admin-api.md": new}, LIVE)),
        Case("history-without-a-common-commit", False, h.docs({"docs/admin-api.md": new})),
    ]
    # The fetch of `guard` ends at the first of these, without its parent: the limit comes before reading that one.
    tip = LIVE
    for number in range(LIMIT + 1):
        tip = h.docs({"docs/admin-api.md": admin(f"| {number} |\n")}, tip)
    cases.append(Case("main-went-elsewhere-over-the-limit", False, tip))
    tip = TESTED
    for number in range(LIMIT + 1):
        tip = h.docs({"docs/admin-api.md": admin(f"| {number} |\n")}, tip)
        if number == LIMIT - 1:
            cases.append(Case("docs-commits-up-to-the-limit", True, tip))
    return [*cases, Case("one-docs-commit-over-the-limit", False, tip)]


CASES = _cases()


def git(repository: Path, *arguments: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(["git", "-C", str(repository), *arguments], input=stdin, capture_output=True, check=False)
    assert done.returncode == 0, (arguments, done.stderr.decode("utf-8", "replace"))
    return done.stdout.decode("utf-8", "replace").strip()


@dataclass(frozen=True)
class Origin:
    """A bare repository with every commit of the history."""

    path: Path
    ids: Mapping[int, str]

    def id(self, mark: int) -> str:
        return self.ids[mark]


def write_origin(folder: Path) -> Origin:
    path, marks = folder / "origin.git", folder / "marks"
    git(folder, "init", "-q", "--bare", "-b", "main", str(path))
    # As on GitHub: a commit can be fetched by its id, and a checkout can leave file contents out.
    git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(path, "config", "uploadpack.allowFilter", "true")
    git(path, "fast-import", "--quiet", f"--export-marks={marks}", stdin=bytes(HISTORY.stream))
    pairs = (line.split() for line in marks.read_text(encoding="utf-8").splitlines())
    return Origin(path, {int(mark[1:]): commit for mark, commit in pairs})
