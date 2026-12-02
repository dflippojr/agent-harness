"""Issue #1057: a test run never writes a backup into the developer's real data dir. `_owner_app` gives its daemon a
backup.dir under the test's tmp_path, the run points XDG_DATA_HOME at a temp dir, and the end-of-run guard fails a run
that leaves a backups folder in that temp dir. Every child run here gets its own XDG_DATA_HOME and basetemp under
tmp_path, so no test in this file touches the real home or the real backup dir."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_management_parity import _owner_app

GUARD_DIR = Path(__file__).resolve().parent

WRITES_UNDER_THE_DEFAULT_BACKUP_DIR = (
    "import os\n"
    "from pathlib import Path\n"
    "def test_writes_a_backup():\n"
    "    Path(os.environ['XDG_DATA_HOME'], 'agent-harness', 'backups', '2026-11-28').mkdir(parents=True)\n"
)
CLEAN = "def test_clean():\n    pass\n"


def test_owner_app_keeps_its_backups_under_the_test_tmp_path(tmp_path):
    _, cfg = _owner_app(tmp_path)
    assert Path(cfg.backup.dir).is_relative_to(tmp_path)


@pytest.mark.parametrize(("body", "workers", "code", "blamed"), [
    (WRITES_UNDER_THE_DEFAULT_BACKUP_DIR, None, 1, True),
    (WRITES_UNDER_THE_DEFAULT_BACKUP_DIR, "2", 1, True),
    (CLEAN, None, 0, False),
    (CLEAN, "2", 0, False),
], ids=["writes-plain", "writes-n2", "clean-plain", "clean-n2"])
def test_the_backup_guard_fails_a_run_that_writes_the_default_backup_dir(tmp_path, body, workers, code, blamed):
    sample = tmp_path / "sample"
    sample.mkdir()
    (sample / "test_sample.py").write_text(body, encoding="utf-8")
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "stray_drive_guard", "-p", "no:cacheprovider",
            f"--basetemp={tmp_path / 'basetemp'}"]
    if workers:
        argv += ["-n", workers]
    env = {**os.environ, "PYTHONPATH": str(GUARD_DIR), "XDG_DATA_HOME": str(tmp_path / "xdg"),
           "TMPDIR": str(tmp_path)}
    env.pop("PYTEST_ADDOPTS", None)  # the host's basetemp is the parent of this child's cwd; it would be refused
    env.pop("PYTEST_XDIST_WORKER", None)  # set when this test runs in an xdist worker; the child must take its own temp dir
    run = subprocess.run([*argv, "test_sample.py"], cwd=sample, capture_output=True, text=True, timeout=120, env=env)
    output = run.stdout + run.stderr
    assert run.returncode == code, output
    assert ("the default backup dir" in output) is blamed, output
