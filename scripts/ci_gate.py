"""Decisions behind the always-on `gate` check (issue #726), run by the CI and deploy workflows.

    python3 scripts/ci_gate.py changes        # ci.yml `changes`: does any changed file need the tests?
    python3 scripts/ci_gate.py gate           # ci.yml `gate`: did every needed job pass or skip on purpose?
    python3 scripts/ci_gate.py deploy --repository dflippojr/agent-harness --run-id <id> --head-sha <sha>
                                              # ci-cd.yml `guard`: may this CI run publish and deploy?
    python3 scripts/ci_gate.py still-newest --checkout <dir> --commit <sha> --tip <sha>
                                              # deploy-ci.ps1, after the queue wait: `guard`'s rule again

`changes` and `deploy` write their outputs (`tests`, `deploy`) to $GITHUB_OUTPUT when that variable is set;
`still-newest` answers with its exit code (0, or 3 when the commit is superseded). Each subcommand prints why. When git
or the API fails, or an id is not a full commit id, `deploy` and `still-newest` give no answer and exit with another
code.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Callable, Iterable, Mapping

ZERO_SHA = "0" * 40

# Jobs whose `if:` reads the `changes` output. They may be skipped only when no changed file needs the tests.
TEST_JOBS = ("test", "test-linux", "test-py313", "review-linux", "openapi", "ui-tests", "hub-contract", "deploy-linux",
             "server-image")
# Jobs that run on every change (#729); skipped is never expected of them.
ALWAYS_JOBS = ("lint",)

# The files docs-regen.yml writes, and the generated regions in each: TARGETS in scripts/docs/build.py and CODE_REGIONS
# in code_tables.py (tests/test_ci_gate.py compares them). Repeated here because `guard` checks out only this file.
GENERATED_REGIONS = {
    "README.md": ("readme-docs-index", "readme-components"),
    "docs/admin-api.md": ("admin-api-endpoints",),
    "docs/app-api.md": ("app-api-endpoints",),
    "docs/config-registry.md": ("config-registry-keys",),
    "docs/modules.md": ("modules-list",),
}
# A tested commit with more docs regeneration commits than this after it counts as superseded.
MAX_DOCS_COMMITS = 20
SUPERSEDED_EXIT = 3
SHA = re.compile(r"[0-9a-f]{40}")

Runner = Callable[[list[str]], str]


def _run(command: list[str]) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")
    print(f"{name}={value}")


def skip_paths(text: str) -> set[str]:
    """Exact repository paths, one per line. Blank lines are ignored; there are no globs."""
    return {line.strip() for line in text.splitlines() if line.strip()}


def files_needing_tests(changed: Iterable[str], skipped: set[str]) -> list[str]:
    return [path for path in changed if path not in skipped]


def changed_files(event_name: str, push_before: str, run: Runner | None = None) -> list[str] | None:
    """Files this run changes, or None when they cannot be listed (then the tests run).

    A pull_request run checks out the PR's merge commit, whose first parent is the base tip, so HEAD^1..HEAD is what
    merging the PR changes. A push compares against the event's `before` commit. Rename detection is off: with it on,
    a rename lists only the new path and would hide the old one.
    """
    run = run or _run
    if event_name == "pull_request":
        base = "HEAD^1"
    elif push_before and push_before != ZERO_SHA:
        base = push_before
        try:
            run(["git", "fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", base])
        except subprocess.CalledProcessError:
            return None
    else:
        return None
    try:
        output = run(["git", "diff", "--name-only", "--no-renames", base, "HEAD"])
    except subprocess.CalledProcessError:
        return None
    return [line for line in output.splitlines() if line]


def decide_tests(changed: list[str] | None, skipped: set[str]) -> tuple[bool, str]:
    if changed is None:
        return True, "could not list the changed files; running every test job"
    if not changed:
        return True, "no changed files listed; running every test job"
    needing = files_needing_tests(changed, skipped)
    if needing:
        shown = ", ".join(needing[:10]) + (f" and {len(needing) - 10} more" if len(needing) > 10 else "")
        return True, f"tests read changed files: {shown}"
    return False, f"all {len(changed)} changed files are on the skip list; test jobs skip and gate still reports"


def gate_failures(needs: Mapping[str, Mapping[str, object]]) -> list[str]:
    """Reasons the gate fails; empty when every needed job passed or was skipped on purpose."""
    failures = []
    changes = needs.get("changes", {})
    if changes.get("result") != "success":
        failures.append(f"changes: {changes.get('result', 'missing')}")
    outputs = changes.get("outputs")
    tests_wanted = not (isinstance(outputs, Mapping) and outputs.get("tests") == "false")
    for job, details in needs.items():
        if job == "changes":
            continue
        result = details.get("result")
        if result in ("failure", "cancelled"):
            failures.append(f"{job}: {result}")
        elif result == "skipped" and job in TEST_JOBS and tests_wanted:
            failures.append(f"{job}: skipped although changed files need the tests")
        elif result == "skipped" and job in ALWAYS_JOBS:
            failures.append(f"{job}: skipped although it runs on every change")
        elif result not in ("success", "skipped"):
            failures.append(f"{job}: {result}")
    for job in TEST_JOBS + ALWAYS_JOBS:
        if job not in needs:
            failures.append(f"{job}: not in gate's needs")
    return failures


class NotCommitId(ValueError):
    """A value that should be a full commit id is something else."""


def _require_commit_id(name: str, value: str) -> None:
    """Before git sees the value: it would read one that begins with "-" as an option."""
    if not SHA.fullmatch(value):
        raise NotCommitId(f"{name} is not a commit id: {value!r}")


class NotDocsRegeneration(Exception):
    """Why a commit does not count as a docs regeneration."""


def _git_bytes(checkout: str, *arguments: str) -> bytes:
    # Bytes, not text: text mode would hide a changed line end and can fail to decode a doc.
    # `cwd`, not `git -C`: the folder comes from the command line, and this way it is no argument of git.
    try:
        return subprocess.run(["git", *arguments], cwd=checkout, check=True, capture_output=True).stdout
    except OSError as error:
        # The error names what failed, the folder or git. On Windows it has no name, but only a bad folder is this type.
        bad_folder = error.filename == checkout if error.filename is not None else isinstance(error, NotADirectoryError)
        what = f"cannot work in the folder {checkout!r}" if bad_folder else "git could not be started"
        raise OSError(f"{what}: {error.strerror}") from error


def _outside_regions(path: str, content: bytes) -> bytes:
    """The file without the text of its generated regions."""
    for name in GENERATED_REGIONS[path]:
        begin, end = (f"<!-- generated:{edge} {name} -->".encode() for edge in ("begin", "end"))
        if content.count(begin) != 1 or content.count(end) != 1 or content.index(begin) > content.index(end):
            raise NotDocsRegeneration(f"{path} does not have exactly one region {name}")
        content = content[:content.index(begin) + len(begin)] + content[content.index(end):]
    return content


def _docs_regeneration_parent(checkout: str, commit: str) -> str:
    """The parent of a docs regeneration commit without a CI run. Raises NotDocsRegeneration for any other commit."""
    head, _, message = _git_bytes(checkout, "cat-file", "commit", commit).partition(b"\n\n")
    parents = [line[len(b"parent "):].decode() for line in head.splitlines() if line.startswith(b"parent ")]
    if len(parents) != 1:
        raise NotDocsRegeneration(f"it has {len(parents)} parents")
    if b"[skip ci]" not in message.partition(b"\n")[0]:
        raise NotDocsRegeneration("its subject has no [skip ci], so it can have a CI run of its own")
    fields = _git_bytes(checkout, "diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames",
                        "--ignore-submodules=none", parents[0], commit).decode("utf-8", "replace").split("\0")[:-1]
    if not fields:
        raise NotDocsRegeneration("it changes nothing")
    for entry, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, old, new, status = entry.split()
        if path not in GENERATED_REGIONS:
            raise NotDocsRegeneration(f"it changes {path}")
        if (old_mode, new_mode, status) != (":100644", "100644", "M"):
            raise NotDocsRegeneration(f"it does more to {path} than change its text")
        before, after = (_outside_regions(path, _git_bytes(checkout, "cat-file", "blob", blob)) for blob in (old, new))
        if before != after:
            raise NotDocsRegeneration(f"it changes {path} outside its generated regions")
    return parents[0]


def still_newest(commit: str, tip: str, checkout: str = ".") -> tuple[bool, str]:
    """Whether `commit` is main's newest commit apart from docs regeneration commits, which have no CI run (#1345).

    The one rule for `guard`, `publish-images` and deploy-ci.ps1. It walks back from the tip over docs regeneration
    commits and stops at the first other commit, so for any tip at most one commit with a CI run passes. As main grows,
    that commit only moves forward: an older one never deploys after a newer one, in whatever order their runs end.
    `[skip ci]` is required for that reason. A region edit without it has a CI run, and then two commits could deploy.

    The caller deploys `commit` itself, not the tip. Its CI run on main passed and the images carry its id; the docs
    commits have no such run. They go live with the next commit that deploys, which fast-forwards over them.

    Each commit is judged by itself, so a code commit and its later revert do not cancel out. What stands inside a
    region is not compared with what the generator writes. Text put there by hand under a `[skip ci]` subject passes,
    but all it does is let the tested commit deploy; the text itself is not deployed with it. A merge or a
    rewritten history counts as superseded. When git fails, there is no answer: CalledProcessError or OSError fails the
    job, so that somebody sees it and can rerun it. NotCommitId does the same for an id that is not a full one. This
    reads git objects in `checkout` and never fetches a commit itself (a checkout without file contents gets the few it
    needs from its origin).
    """
    _require_commit_id("the tested commit", commit)
    _require_commit_id("main's tip", tip)
    at, walked = tip, 0
    while at != commit:
        # Before reading: the fetch in deploy_decision ends here, and its last commit can lack its parent.
        if walked == MAX_DOCS_COMMITS:
            return False, (f"main has moved to {tip}; {commit} counts as superseded: "
                           f"{MAX_DOCS_COMMITS} docs regeneration commits back from the tip, it is not reached")
        try:
            at = _docs_regeneration_parent(checkout, at)
        except NotDocsRegeneration as why:
            return False, f"main has moved to {tip}; {commit} is superseded: {at} is not a docs regeneration ({why})"
        walked += 1
    return True, (f"{commit} is main's tip" if not walked else
                  f"after {commit}, main has only docs regeneration commits, which have no CI run (tip {tip})")


def deploy_decision(repository: str, run_id: str, head_sha: str, run: Runner | None = None) -> tuple[bool, str]:
    """Publish and deploy only a CI run whose `test` job ran and passed, for the commit that is still main's newest.

    Main runs no longer cancel each other, so two can finish out of order. An older commit finishing after a newer one
    never publishes or deploys; the newer commit's own run does. A docs regeneration commit has no CI run, so it does
    not count as newer (`still_newest`). deploy-ci.ps1 applies the same rule again on the tower, after the queue wait.
    A failed API call, fetch or read raises instead of refusing, so the job fails and nothing is deployed.
    """
    run = run or _run
    jobs = json.loads(run(["gh", "api", f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100"]))
    conclusions = [job.get("conclusion") for job in jobs.get("jobs", []) if job.get("name") == "test"]
    if conclusions != ["success"]:
        return False, f"CI run {run_id} did not run and pass `test` (conclusions: {conclusions}); docs-only pushes do not deploy"
    tip = run(["gh", "api", f"repos/{repository}/git/ref/heads/main", "--jq", ".object.sha"]).strip()
    if tip != head_sha:
        # The job's checkout holds only the tested commit: fetch the commits the rule may walk over, and where it ends.
        _require_commit_id("main's tip", tip)
        run(["git", "fetch", "--no-tags", f"--depth={MAX_DOCS_COMMITS + 1}", "origin", tip])
    newest, reason = still_newest(head_sha, tip)
    return newest, f"`test` passed; {reason}" if newest else f"{reason}; its run does not publish or deploy"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("changes", help="reads EVENT_NAME, PUSH_BEFORE and CI_SKIP_UNREAD_PATHS")
    commands.add_parser("gate", help="reads NEEDS (toJSON(needs))")
    deploy = commands.add_parser("deploy")
    deploy.add_argument("--repository", required=True)
    deploy.add_argument("--run-id", required=True)
    deploy.add_argument("--head-sha", required=True)
    newest = commands.add_parser("still-newest", help=f"exits {SUPERSEDED_EXIT} when --commit is superseded")
    for option in ("--checkout", "--commit", "--tip"):
        newest.add_argument(option, required=True)
    args = parser.parse_args(argv)

    if args.command == "changes":
        changed = changed_files(os.environ.get("EVENT_NAME", ""), os.environ.get("PUSH_BEFORE", ""))
        tests, reason = decide_tests(changed, skip_paths(os.environ.get("CI_SKIP_UNREAD_PATHS", "")))
        print(reason)
        _write_output("tests", "true" if tests else "false")
        return 0
    if args.command == "gate":
        needs = json.loads(os.environ.get("NEEDS") or "{}")
        for job, details in needs.items():
            print(f"{job}: {details.get('result')}")
        failures = gate_failures(needs)
        for failure in failures:
            print(f"::error::gate: {failure}")
        return 1 if failures else 0
    try:
        if args.command == "still-newest":
            allowed, reason = still_newest(args.commit, args.tip, args.checkout)
            print(reason)
            return 0 if allowed else SUPERSEDED_EXIT
        allowed, reason = deploy_decision(args.repository, args.run_id, args.head_sha)
    except subprocess.CalledProcessError as error:
        # No answer is written, so nothing publishes or deploys. The error itself does not carry what git or gh said.
        said = error.stderr.decode("utf-8", "replace") if isinstance(error.stderr, bytes) else error.stderr or ""
        print(f"::error::no deploy decision: {error} {' '.join(said.split())}")
        return 1
    except (NotCommitId, OSError) as error:  # OSError: git or gh could not be started
        print(f"::error::no deploy decision: {error}")
        return 1
    print(reason)
    _write_output("deploy", "true" if allowed else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
