"""The tests' pinned gitleaks survives a release-asset outage (#1116): CI restores the tools folder from a cache keyed on
harness/gitleaks/pin.json, a restored cache makes no request at all, and a cold fetch retries a bounded number of
times before the fixture fails with the scanner's own clear error (never a skip, never an unpinned build)."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

import pytest
import yaml

import conftest
from harness import secret_scan

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PIN_HASH = "hashFiles('harness/gitleaks/pin.json')"
ASSET = secret_scan.PIN["assets"][secret_scan.asset_key()]
URL = secret_scan.PIN["url"].format(name=ASSET["name"])


def real_archive(tools: Path) -> bytes:
    """The verified release archive the shared fixture keeps beside the binary (fetched once into a tools folder from
    before #1116)."""
    return conftest.archive_fetch(tools, conftest.scanner_fetch(os.environ))(URL)


class Flaky:
    """A fetch that fails `failures` times, then returns `data`."""

    def __init__(self, failures: int, data: bytes = b""):
        self.failures, self.data, self.urls = failures, data, []

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        if len(self.urls) <= self.failures:
            raise OSError("618 jwt:expired")
        return self.data


# ---------------------------------------------------------------- where the tools live
def test_tools_dir_defaults_to_the_shared_temp_folder():
    assert conftest.scanner_tools_dir({}) == Path(tempfile.gettempdir()) / "agent-harness-test-tools"
    assert conftest.scanner_tools_dir({conftest.TOOLS_DIR_ENV: ""}) == conftest.scanner_tools_dir({})


def test_tools_dir_follows_the_environment(tmp_path):
    assert conftest.scanner_tools_dir({conftest.TOOLS_DIR_ENV: str(tmp_path)}) == tmp_path


def test_a_fresh_install_keeps_the_verified_archive_beside_the_binary(tmp_path, gitleaks_tools, monkeypatch):
    """Every job's cache then holds both, so the daemon-start tests never fetch the archive on a warm run."""
    download = Flaky(0, real_archive(gitleaks_tools))
    monkeypatch.setattr(conftest, "SCANNER_TOOLS", tmp_path / "tools")
    monkeypatch.setattr(conftest, "_real_download", download)
    monkeypatch.delenv(conftest.TOOLS_CACHED_ENV, raising=False)
    assert conftest.pinned_scanner_problem() == ""
    assert download.urls == [URL]
    assert hashlib.sha256((tmp_path / "tools" / ASSET["name"]).read_bytes()).hexdigest() == ASSET["sha256"]
    assert secret_scan.Scanner(tmp_path / "tools").problem() == ""
    assert conftest.pinned_scanner_problem() == "" and download.urls == [URL]  # installed: no second request


def test_the_fixture_uses_the_tools_folder(gitleaks_tools):
    assert gitleaks_tools == conftest.SCANNER_TOOLS
    assert secret_scan.Scanner(gitleaks_tools).problem() == ""


# ---------------------------------------------------------------- bounded retry
def test_two_failures_then_a_success_installs_the_verified_binary(tmp_path, gitleaks_tools):
    fetch, sleeps = Flaky(2, real_archive(gitleaks_tools)), []
    scanner = secret_scan.Scanner(tmp_path / "tools")
    assert scanner.ensure(fetch=conftest.retrying(fetch, sleep=sleeps.append)) == ""
    assert fetch.urls == [URL] * 3
    assert sleeps == [2, 4]
    assert scanner.binary.exists() and scanner.problem() == ""


def test_three_failures_give_the_scanners_clear_error(tmp_path):
    fetch, sleeps = Flaky(3), []
    scanner = secret_scan.Scanner(tmp_path / "tools")
    problem = scanner.ensure(fetch=conftest.retrying(fetch, sleep=sleeps.append))
    assert problem == f"could not download {ASSET['name']}: OSError: 618 jwt:expired"
    assert fetch.urls == [URL] * 3 and sleeps == [2, 4]
    assert not scanner.binary.exists()


def test_a_bad_archive_is_not_kept(tmp_path):
    """A download that fails the pin is reported and never cached, so the next run fetches again."""
    tools = tmp_path / "tools"
    problem = secret_scan.Scanner(tools).ensure(fetch=conftest.archive_fetch(tools, lambda url: b"not the release"))
    assert problem.startswith(f"checksum mismatch for {ASSET['name']}")
    assert not (tools / ASSET["name"]).exists()


def test_a_kept_archive_installs_without_a_request(tmp_path, gitleaks_tools):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / ASSET["name"]).write_bytes(real_archive(gitleaks_tools))
    fetch = Flaky(99)
    assert secret_scan.Scanner(tools).ensure(fetch=conftest.archive_fetch(tools, fetch)) == ""
    assert fetch.urls == []


# ---------------------------------------------------------------- a restored cache makes no request
def test_a_restored_cache_refuses_every_download(tmp_path):
    spy = Flaky(0, b"would have downloaded")
    fetch = conftest.scanner_fetch({conftest.TOOLS_CACHED_ENV: "true"}, download=spy)
    with pytest.raises(RuntimeError, match="restored"):
        fetch(URL)
    problem = secret_scan.Scanner(tmp_path / "tools").ensure(fetch=conftest.archive_fetch(tmp_path / "tools", fetch))
    assert problem.startswith(f"could not download {ASSET['name']}: RuntimeError:")
    assert spy.urls == []


@pytest.mark.parametrize("marker", [None, "", "false"])
def test_without_a_cache_hit_the_download_retries(marker):
    environ = {} if marker is None else {conftest.TOOLS_CACHED_ENV: marker}
    spy = Flaky(2, b"archive")
    assert conftest.scanner_fetch(environ, download=spy, sleep=lambda s: None)(URL) == b"archive"
    assert spy.urls == [URL] * 3


# ---------------------------------------------------------------- the CI cache
def conftest_pytest_steps():
    """(job id, steps, index) of every CI step that runs pytest with tests/conftest.py, which pins the scanner."""
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    for job_id, job in jobs.items():
        for index, step in enumerate(job.get("steps", [])):
            run = step.get("run", "")
            if re.search(r"\bpython -m pytest\b", run) and "--noconftest" not in run:
                yield job_id, job["steps"], index


def test_every_job_running_the_conftest_restores_the_scanner_cache():
    seen = set()
    for job_id, steps, index in conftest_pytest_steps():
        seen.add(job_id)
        caches = [s for s in steps[:index] if s.get("uses", "").startswith("actions/cache@")]
        assert len(caches) == 1, f"{job_id}: no gitleaks cache step before pytest"
        cache, env = caches[0], steps[index].get("env", {})
        assert not cache["with"].get("restore-keys"), f"{job_id}: only an exact key may count as a hit"
        assert PIN_HASH in cache["with"]["key"], f"{job_id}: a new pin must miss the cache"
        assert "runner.os" in cache["with"]["key"] and "runner.arch" in cache["with"]["key"], job_id
        assert env.get(conftest.TOOLS_DIR_ENV) == cache["with"]["path"], f"{job_id}: tests must use the cached folder"
        assert env.get(conftest.TOOLS_CACHED_ENV) == f"${{{{ steps.{cache['id']}.outputs.cache-hit }}}}", job_id
    assert seen == {"test", "test-linux", "test-py313", "review-linux", "unix-installers"}


def test_the_cache_key_changes_with_the_pin():
    keys = {s["with"]["key"] for _, steps, _ in conftest_pytest_steps()
            for s in steps if s.get("uses", "").startswith("actions/cache@")}
    assert len(keys) == 1
    (key,) = keys
    assert key == "agent-harness-test-tools-${{ runner.os }}-${{ runner.arch }}-" + "${{ " + PIN_HASH + " }}"
