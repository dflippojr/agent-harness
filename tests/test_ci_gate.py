"""Issue #726: the always-on `gate` check, untested-main fix and deploy order.

scripts/ci_gate.py makes the decisions; ci.yml and ci-cd.yml only wire them. These tests cover both halves.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))
from scripts import ci_gate  # noqa: E402
from tests import main_tip_cases as tips  # noqa: E402

ROOT = Path(__file__).parents[1]
CI = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
CI_TEXT = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
CI_CD = yaml.safe_load((ROOT / ".github" / "workflows" / "ci-cd.yml").read_text(encoding="utf-8"))
SKIPPED = {"LICENSE", "docs/phase0-results.md"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "ci@example.invalid")
    _git(tmp_path, "config", "user.name", "ci")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "harness.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "LICENSE").write_text("license\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _runner_in(repo: Path):
    def run(command: list[str]) -> str:
        if command[:2] == ["git", "fetch"]:
            return ""  # the commit is already local; CI fetches it from origin
        return subprocess.run(["git", "-C", str(repo), *command[1:]], check=True, capture_output=True,
                              text=True).stdout
    return run


# --- changes ---------------------------------------------------------------------------------------------------

def test_docs_only_change_skips_tests_and_code_change_runs_them():
    assert ci_gate.decide_tests(["LICENSE", "docs/phase0-results.md"], SKIPPED)[0] is False
    tests, reason = ci_gate.decide_tests(["LICENSE", "harness/app.py"], SKIPPED)
    assert tests is True and "harness/app.py" in reason


@pytest.mark.parametrize("changed", [None, []])
def test_unknown_or_empty_change_list_runs_the_tests(changed):
    assert ci_gate.decide_tests(changed, SKIPPED)[0] is True


def test_skip_list_is_exact_paths():
    skipped = ci_gate.skip_paths("LICENSE\n\n  docs/phase0-results.md  \n")
    assert skipped == SKIPPED
    # No glob or prefix matching: a sibling or nested path still runs the tests.
    assert ci_gate.files_needing_tests(["docs/phase0-results.md.bak", "x/LICENSE"], skipped) == [
        "docs/phase0-results.md.bak", "x/LICENSE"]


def test_pull_request_diffs_the_merge_commit_against_its_base_parent(repo):
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "LICENSE").write_text("changed\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "docs only")
    _git(repo, "checkout", "-q", "main")
    (repo / "harness.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "main moved on with code")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    assert base != _git(repo, "rev-parse", "HEAD^1")
    # Only what merging the PR changes, not what main did meanwhile.
    assert ci_gate.changed_files("pull_request", "", _runner_in(repo)) == ["LICENSE"]


def test_push_diffs_against_the_event_before_commit_without_rename_detection(repo):
    before = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "harness.py", "LICENSE2")
    _git(repo, "commit", "-q", "-m", "rename")
    changed = ci_gate.changed_files("push", before, _runner_in(repo))
    assert changed is not None
    # With rename detection on, git would list only the new path and hide harness.py.
    assert sorted(changed) == ["LICENSE2", "harness.py"]


def test_push_without_a_usable_before_commit_lists_nothing(repo):
    assert ci_gate.changed_files("push", ci_gate.ZERO_SHA, _runner_in(repo)) is None
    assert ci_gate.changed_files("push", "", _runner_in(repo)) is None

    def failing_fetch(command):
        raise subprocess.CalledProcessError(128, command)
    assert ci_gate.changed_files("push", "a" * 40, failing_fetch) is None
    assert ci_gate.changed_files("push", "b" * 40, _runner_in(repo)) is None  # unknown commit: diff fails


def test_changes_command_writes_the_output(repo, monkeypatch, tmp_path_factory):
    output = tmp_path_factory.mktemp("out") / "github_output"
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "LICENSE").write_text("docs\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "docs")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(ci_gate, "_run", _runner_in(repo))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("EVENT_NAME", "push")
    monkeypatch.setenv("PUSH_BEFORE", before)
    monkeypatch.setenv("CI_SKIP_UNREAD_PATHS", "LICENSE\n")
    assert ci_gate.main(["changes"]) == 0
    assert output.read_text(encoding="utf-8") == "tests=false\n"


# --- gate ------------------------------------------------------------------------------------------------------

def _needs(tests: str = "true", changes: str = "success", **results: str) -> dict:
    needs = {"changes": {"result": changes, "outputs": {"tests": tests}}}
    for job in ("lint", "test", "test-linux", "coverage", "test-py313", "review-linux", "sonar", "openapi", "ui-tests",
                "hub-contract", "deploy-linux", "server-image"):
        needs[job] = {"result": results.get(job.replace("-", "_"), "success"), "outputs": {}}
    return needs


def test_gate_passes_when_every_job_passed():
    assert ci_gate.gate_failures(_needs()) == []


def test_gate_passes_a_docs_only_change_with_tests_skipped():
    needs = _needs("false", test="skipped", test_linux="skipped", coverage="skipped", test_py313="skipped",
                   review_linux="skipped", sonar="skipped", openapi="skipped", ui_tests="skipped", hub_contract="skipped")
    assert ci_gate.gate_failures(needs) == []


@pytest.mark.parametrize(
    "job", ["lint", "test", "test_linux", "coverage", "test_py313", "review_linux", "openapi", "ui_tests", "hub_contract",
            "sonar"])
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_gate_fails_when_a_pull_request_job_failed_or_was_cancelled(job, result):
    failures = ci_gate.gate_failures(_needs(**{job: result}))
    assert failures == [f"{job.replace('_', '-')}: {result}"]


def test_gate_fails_when_tests_were_wanted_but_skipped():
    assert ci_gate.gate_failures(_needs(test="skipped")) == [
        "test: skipped although changed files need the tests"]


def test_gate_fails_when_lint_was_skipped_even_on_a_docs_only_change():
    needs = _needs("false", lint="skipped", test="skipped", test_linux="skipped", coverage="skipped",
                   review_linux="skipped", sonar="skipped", openapi="skipped", ui_tests="skipped", hub_contract="skipped")
    assert ci_gate.gate_failures(needs) == ["lint: skipped although it runs on every change"]


def test_gate_fails_when_changes_failed():
    needs = _needs("", changes="failure", test="skipped", test_linux="skipped", coverage="skipped",
                   test_py313="skipped", review_linux="skipped", sonar="skipped", openapi="skipped", ui_tests="skipped",
                   hub_contract="skipped")
    failures = ci_gate.gate_failures(needs)
    assert failures[0] == "changes: failure"
    assert len(failures) == 8  # and each test job skipped without a decision


def test_gate_fails_on_a_failed_sonar():
    # A failing quality gate blocks main pushes as it does pull requests (#728); the gate no longer reads the event.
    assert ci_gate.gate_failures(_needs(sonar="failure")) == ["sonar: failure"]
    assert ci_gate.gate_failures(_needs(sonar="skipped")) == []  # forks have no token


@pytest.mark.parametrize("job", ["ui-tests", "hub-contract", "lint", "test-py313", "review-linux"])
def test_gate_fails_when_a_required_job_is_missing_from_needs(job):
    needs = _needs()
    del needs[job]
    assert ci_gate.gate_failures(needs) == [f"{job}: not in gate's needs"]


def test_gate_command_exit_code(monkeypatch, capsys):
    monkeypatch.setenv("NEEDS", json.dumps(_needs()))
    assert ci_gate.main(["gate"]) == 0
    monkeypatch.setenv("NEEDS", json.dumps(_needs(test="failure")))
    assert ci_gate.main(["gate"]) == 1
    assert "::error::gate: test: failure" in capsys.readouterr().out


# --- deploy guard ----------------------------------------------------------------------------------------------

def _gh(test_conclusion: str | None, tip: str):
    def run(command):
        assert command[:2] == ["gh", "api"]
        if command[2].endswith("/jobs?per_page=100"):
            jobs = [{"name": "changes", "conclusion": "success"}, {"name": "gate", "conclusion": "success"}]
            if test_conclusion is not None:
                jobs.append({"name": "test", "conclusion": test_conclusion})
            return json.dumps({"jobs": jobs})
        assert command[2] == "repos/o/r/git/ref/heads/main"
        return tip + "\n"
    return run


def test_deploy_allows_a_tested_tip():
    assert ci_gate.deploy_decision("o/r", "1", "a" * 40, _gh("success", "a" * 40))[0] is True


@pytest.mark.parametrize("conclusion", ["skipped", "failure", None])
def test_deploy_refuses_a_run_whose_test_job_did_not_pass(conclusion):
    allowed, reason = ci_gate.deploy_decision("o/r", "1", "a" * 40, _gh(conclusion, "a" * 40))
    assert allowed is False and "docs-only" in reason


def test_deploy_refuses_an_older_commit_finishing_after_a_newer_one(tip_origin, tmp_path, monkeypatch):
    older, newer = tip_origin.id(tips.TESTED), tip_origin.id(tips.NEXT)
    monkeypatch.chdir(_checkout(tip_origin, tmp_path, older, sparse=True))
    allowed, reason = ci_gate.deploy_decision("o/r", "1", older, _github("success", newer))
    assert allowed is False and "superseded" in reason


@pytest.fixture(scope="module")
def tip_origin(tmp_path_factory):
    return tips.write_origin(tmp_path_factory.mktemp("tips"))


def _checkout(origin: tips.Origin, folder: Path, commit: str, *, sparse: bool) -> Path:
    """What actions/checkout leaves for `ref: <commit>`: that one commit, for `guard` without file contents."""
    tips.git(folder, "init", "-q", "-b", "main")
    tips.git(folder, "remote", "add", "origin", origin.path.as_uri())
    tips.git(folder, "fetch", "-q", "--no-tags", "--depth=1", *(["--filter=blob:none"] if sparse else []),
             "origin", commit)
    tips.git(folder, "update-ref", "--no-deref", "HEAD", commit)
    return folder


def _github(test_conclusion: str, tip: str):
    """The answers of `_gh`; git runs for real, in the current directory."""
    answer = _gh(test_conclusion, tip)

    def run(command):
        if command[0] == "gh":
            return answer(command)
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return run


@pytest.mark.parametrize("sparse", [True, False], ids=["guard", "publish-images"])
@pytest.mark.parametrize("case", tips.CASES, ids=lambda case: case.name)
def test_deploy_judges_what_follows_the_tested_commit(case, sparse, tip_origin, tmp_path, monkeypatch):
    tested, tip = tip_origin.id(tips.TESTED), tip_origin.id(case.tip)
    monkeypatch.chdir(_checkout(tip_origin, tmp_path, tested, sparse=sparse))
    allowed, reason = ci_gate.deploy_decision("o/r", "1", tested, _github("success", tip))
    assert allowed is case.deploys, reason
    assert tested in reason and (case.deploys or "superseded" in reason)


@pytest.mark.parametrize("conclusion", ["skipped", "failure"])
def test_deploy_refuses_an_untested_commit_under_a_docs_commit(conclusion, tip_origin, tmp_path, monkeypatch):
    tested = tip_origin.id(tips.TESTED)
    monkeypatch.chdir(_checkout(tip_origin, tmp_path, tested, sparse=True))
    assert ci_gate.deploy_decision("o/r", "1", tested, _github(conclusion, tip_origin.id(tips.DOCS)))[0] is False


@pytest.mark.parametrize("sparse", [True, False], ids=["guard", "publish-images"])
@pytest.mark.parametrize("broken", ["origin", "tip", "read"])
def test_deploy_job_fails_when_git_fails(broken, sparse, tip_origin, tmp_path, monkeypatch, capsys):
    """Red, not a quiet skip: nobody would see that a tested commit was left undeployed."""
    tested, tip = tip_origin.id(tips.TESTED), tips.MISSING if broken == "tip" else tip_origin.id(tips.DOCS)
    checkout, output = tmp_path / "checkout", tmp_path / "github_output"
    checkout.mkdir()
    monkeypatch.chdir(_checkout(tip_origin, checkout, tested, sparse=sparse))
    github = _github("success", tip)

    def lose_origin():
        tips.git(checkout, "remote", "set-url", "origin", (tmp_path / "gone").as_uri())

    def run(command):
        # A checkout without file contents fetches them when the rule reads them; the other one misses the commits.
        if broken == "read" and command[0] == "git":
            answer = github(command) if sparse else ""
            lose_origin()
            return answer
        return github(command)

    if broken == "origin":
        lose_origin()
    monkeypatch.setattr(ci_gate, "_run", run)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert ci_gate.main(["deploy", "--repository", "o/r", "--run-id", "1", "--head-sha", tested]) == 1
    assert not output.exists()  # no answer, so no job goes on
    printed = capsys.readouterr().out
    assert "::error::" in printed and "fatal: " in printed  # with what git said


@pytest.mark.parametrize("tip", ["", "main", "--upload-pack=x"])
def test_deploy_job_fails_when_the_tip_is_not_a_commit_id(tip):
    def no_fetch(command):
        assert command[0] == "gh"
        return _gh("success", tip)(command)
    with pytest.raises(ValueError, match="not a commit id"):
        ci_gate.deploy_decision("o/r", "1", "a" * 40, no_fetch)


def test_generated_regions_are_the_ones_docs_regen_writes():
    from scripts.docs import build
    written = {name: target.file for name, target in build.TARGETS.items()}
    written.update({name: target.file for name, target in build.code_tables.CODE_REGIONS.items()})
    assert {name: path for path, names in ci_gate.GENERATED_REGIONS.items() for name in names} == written
    assert ci_gate.MAX_DOCS_COMMITS == tips.LIMIT
    # The regions exist as the rule reads them; otherwise it would refuse every docs regeneration.
    for path in ci_gate.GENERATED_REGIONS:
        content = (ROOT / path).read_bytes()
        assert len(ci_gate._outside_regions(path, content)) < len(content)


@pytest.mark.parametrize(("tip", "code", "said"), [
    (tips.DOCS, 0, "only docs regeneration commits"), (tips.NEXT, 3, "its subject has no [skip ci]")])
def test_still_newest_command_answers_with_its_exit_code(tip, code, said, tip_origin, capsys):
    arguments = ["--checkout", str(tip_origin.path), "--commit", tip_origin.id(tips.TESTED), "--tip", tip_origin.id(tip)]
    assert ci_gate.main(["still-newest", *arguments]) == code
    assert said in capsys.readouterr().out


def test_still_newest_command_fails_when_git_fails(tip_origin, capsys):
    arguments = ["--checkout", str(tip_origin.path), "--commit", tip_origin.id(tips.TESTED), "--tip", tips.MISSING]
    assert ci_gate.main(["still-newest", *arguments]) == 1  # neither 0 nor 3, so deploy-ci.ps1 throws
    assert "::error::" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_still_newest_command_names_a_folder_it_cannot_work_in(kind, tip_origin, tmp_path, capsys):
    checkout = tmp_path / "checkout"
    if kind == "file":
        checkout.write_text("", encoding="utf-8")
    arguments = ["--checkout", str(checkout), "--commit", tip_origin.id(tips.TESTED), "--tip", tip_origin.id(tips.DOCS)]
    assert ci_gate.main(["still-newest", *arguments]) == 1  # neither 0 nor 3, so deploy-ci.ps1 throws
    printed = capsys.readouterr().out
    assert printed.startswith(f"::error::no deploy decision: cannot work in the folder {str(checkout)!r}: ")
    assert printed.count("\n") == 1


def test_still_newest_command_does_not_blame_the_folder_when_git_is_missing(tip_origin, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    tested, tip = tip_origin.id(tips.TESTED), tip_origin.id(tips.DOCS)
    arguments = ["--checkout", str(tip_origin.path), "--commit", tested, "--tip", tip]
    assert ci_gate.main(["still-newest", *arguments]) == 1
    printed = capsys.readouterr().out
    assert printed.startswith("::error::no deploy decision: git could not be started: ")
    assert "folder" not in printed and tip_origin.path.name not in printed


def test_deploy_job_fails_when_git_is_missing(tmp_path, monkeypatch, capsys):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(ci_gate, "_run", _github("success", "b" * 40))
    assert ci_gate.main(["deploy", "--repository", "o/r", "--run-id", "1", "--head-sha", "a" * 40]) == 1
    assert not output.exists()  # no answer, so no job goes on
    assert "::error::no deploy decision: " in capsys.readouterr().out


def test_still_newest_command_takes_a_folder_that_looks_like_an_option(tip_origin, tmp_path, monkeypatch, capsys):
    tips.git(tmp_path, "clone", "-q", "--bare", str(tip_origin.path), "./--version")
    monkeypatch.chdir(tmp_path)
    commands, run = [], subprocess.run

    def record(command, **options):
        commands.append(command)
        return run(command, **options)
    monkeypatch.setattr(subprocess, "run", record)
    arguments = ["--checkout=--version", "--commit", tip_origin.id(tips.TESTED), "--tip", tip_origin.id(tips.DOCS)]
    assert ci_gate.main(["still-newest", *arguments]) == 0
    assert "only docs regeneration commits" in capsys.readouterr().out
    assert commands and not any("--version" in command for command in commands)  # git never sees the folder's name


# An option for git, 39 characters, and an id with a newline after it.
NOT_COMMIT_IDS = pytest.mark.parametrize("value", ["-x", "a" * 39, "a" * 40 + "\n"], ids=["option", "short", "newline"])


def _no_git(*arguments, **_):
    raise AssertionError(f"git was called: {arguments}")


@NOT_COMMIT_IDS
@pytest.mark.parametrize(("option", "name"), [("--commit", "the tested commit"), ("--tip", "main's tip")],
                         ids=["commit", "tip"])
def test_still_newest_command_fails_when_an_id_is_not_a_commit_id(option, name, value, monkeypatch, capsys):
    monkeypatch.setattr(ci_gate, "_git_bytes", _no_git)
    ids = {"--commit": "b" * 40, "--tip": "c" * 40, option: value}
    # `--tip=-x`: argparse itself refuses `--tip -x`.
    arguments = ["--checkout", ".", *(f"{key}={commit}" for key, commit in ids.items())]
    assert ci_gate.main(["still-newest", *arguments]) == 1  # neither 0 nor 3, so deploy-ci.ps1 throws
    assert capsys.readouterr().out == f"::error::no deploy decision: {name} is not a commit id: {value!r}\n"


def test_still_newest_command_fails_when_both_ids_are_the_same_option(capsys):
    """Equal values mean that nothing follows the commit, so git would not even be asked."""
    assert ci_gate.main(["still-newest", "--checkout", ".", "--commit=-x", "--tip=-x"]) == 1
    assert "::error::" in capsys.readouterr().out


@pytest.mark.parametrize(("head_sha", "tip", "said"), [
    ("-x", "b" * 40, "the tested commit is not a commit id: '-x'"),
    ("a" * 39, "b" * 40, f"the tested commit is not a commit id: '{'a' * 39}'"),
    ("b" * 40, "-x", "main's tip is not a commit id: '-x'"),
    ("b" * 40, "a" * 39, f"main's tip is not a commit id: '{'a' * 39}'"),
], ids=["head-sha-option", "head-sha-short", "tip-option", "tip-short"])
def test_deploy_job_fails_when_an_id_is_not_a_commit_id(head_sha, tip, said, monkeypatch, tmp_path, capsys):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(ci_gate, "_git_bytes", _no_git)
    monkeypatch.setattr(ci_gate, "_run", lambda command: _gh("success", tip)(command) if command[0] == "gh" else "")
    assert ci_gate.main(["deploy", "--repository", "o/r", "--run-id", "1", f"--head-sha={head_sha}"]) == 1
    assert not output.exists()  # no answer, so no job goes on
    assert capsys.readouterr().out == f"::error::no deploy decision: {said}\n"


def test_deploy_command_writes_the_output(monkeypatch, tmp_path):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(ci_gate, "_run", _gh("success", "c" * 40))
    assert ci_gate.main(["deploy", "--repository", "o/r", "--run-id", "1", "--head-sha", "c" * 40]) == 0
    assert output.read_text(encoding="utf-8") == "deploy=true\n"


# --- workflow wiring -------------------------------------------------------------------------------------------

def test_gate_always_runs_and_needs_every_other_job():
    jobs = CI["jobs"]
    gate = jobs["gate"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == set(jobs) - {"gate"}
    assert "scripts/ci_gate.py gate" in gate["steps"][-1]["run"]
    assert gate["steps"][-1]["env"]["NEEDS"] == "${{ toJSON(needs) }}"


def test_test_jobs_skip_only_on_the_changes_decision():
    for job in ci_gate.TEST_JOBS:
        assert CI["jobs"][job]["needs"] == "changes", job
        assert CI["jobs"][job]["if"] == "needs.changes.outputs.tests == 'true'", job
    # Combined coverage (#973) runs after both coverage runs, and the analysis after it: both skip with the tests.
    assert CI["jobs"]["coverage"]["needs"] == ["test", "test-linux"]
    assert CI["jobs"]["sonar"]["needs"] == "coverage"


def test_main_pushes_never_cancel_or_replace_each_other():
    concurrency = CI["concurrency"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    # A shared group would drop a pending main run when a newer one queues, so each main push groups on its commit.
    assert concurrency["group"] == "ci-${{ github.event_name == 'pull_request' && github.ref || github.sha }}"


def test_coverage_has_a_floor():
    # The floor applies to the union of the Windows and Linux runs (#973), in the one place it is set.
    run = next(s for s in CI["jobs"]["coverage"]["steps"] if s.get("name") == "Combine coverage and apply the floor")["run"]
    assert "coverage report --fail-under=88" in run
    assert CI_TEXT.count("fail-under") == 1
    for job in ("test", "test-linux"):
        step = next(s for s in CI["jobs"][job]["steps"] if s.get("name") == "Run tests with coverage")
        assert all(f"--cov={pkg}" in step["run"] for pkg in ("harness", "harness_modules", "sdk", "scripts", "macrunner", "tools"))


def test_publish_and_deploy_wait_for_the_guard():
    jobs = CI_CD["jobs"]
    assert "scripts/ci_gate.py deploy" in jobs["guard"]["steps"][-1]["run"]
    assert jobs["guard"]["permissions"] == {"actions": "read", "contents": "read"}
    assert jobs["publish-images"]["needs"] == "guard"
    assert jobs["deploy-tower"]["needs"] == ["guard", "publish-images"]
    for name in ("publish-images", "deploy-tower"):
        assert "&& needs.guard.outputs.deploy == 'true'" in " ".join(jobs[name]["if"].split()), name


def test_guard_runs_outside_any_concurrency_group():
    # A workflow-level group would let an older CI completion replace the newest commit's pending run before its
    # guard ran (GitHub replaces a group's pending run when another queues). Only jobs after `guard` serialize.
    assert "concurrency" not in CI_CD
    jobs = CI_CD["jobs"]
    assert "concurrency" not in jobs["guard"]
    groups = {name: jobs[name]["concurrency"] for name in ("publish-images", "deploy-tower")}
    assert groups["publish-images"]["group"] != groups["deploy-tower"]["group"]
    assert all(group["cancel-in-progress"] is False for group in groups.values())


def test_publish_rechecks_the_tip_inside_its_group_before_any_image_step():
    publish = CI_CD["jobs"]["publish-images"]
    steps = publish["steps"]
    fresh_at = next(i for i, step in enumerate(steps) if step.get("id") == "fresh")
    assert "scripts/ci_gate.py deploy" in steps[fresh_at]["run"]
    assert all("docker/" not in step.get("uses", "") for step in steps[:fresh_at])
    for step in steps[fresh_at + 1:]:
        assert step["if"] == "steps.fresh.outputs.deploy == 'true'", step
    assert publish["outputs"]["published"] == "${{ steps.fresh.outputs.deploy }}"
    assert publish["permissions"]["actions"] == "read"
    deploy_if = " ".join(CI_CD["jobs"]["deploy-tower"]["if"].split())
    assert "&& needs.publish-images.outputs.published == 'true'" in deploy_if

