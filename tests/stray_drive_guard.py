"""Issue #854: fail the run when a literal `D:` folder is in the working directory at its end. Off Windows a `D:/...` path
is relative, so anything writing to one lands in the checkout. Imported by conftest.py so its hook applies to the suite.
A folder left by an earlier run fails too: this run could have written into it.

Issue #1057: the run points XDG_DATA_HOME at a temp dir of its own, so a test that writes a backup into the default
backup dir writes into that temp dir, and the run fails at its end when `<temp>/agent-harness/backups` exists. The temp
dir is removed on a clean run; a failing run keeps it, and its message names the folder."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

FOLDER = "D:"
XDG_ENV = "XDG_DATA_HOME"
# The XDG_DATA_HOME the user's session had before this run ("" when unset). pwsh on Linux builds its user module path
# from it, so a PowerShell child that needs user-scope modules (Pester) gets this value back (test_review_runner).
HOST_XDG_ENV = "HARNESS_TEST_HOST_XDG_DATA_HOME"
xdg_root: Path | None = None  # this run's XDG_DATA_HOME, set on the controller at import


def _point_xdg_at_a_temp_dir() -> None:
    """Runs at import, before any harness module is imported: a module-level default such as
    harness.config.DEFAULT_IMAGES_MODELS_DIR is fixed when its module loads, so setting the variable later leaves it
    disagreeing with the call-time default (test_unix_installers). An xdist worker sets PYTEST_XDIST_WORKER and keeps the
    controller's XDG_DATA_HOME instead of minting its own. The host value is recorded before the change; setdefault keeps
    the outermost run's value when a run is nested in another (test_backup_dir_guard)."""
    global xdg_root
    if "PYTEST_XDIST_WORKER" in os.environ:
        return
    os.environ.setdefault(HOST_XDG_ENV, os.environ.get(XDG_ENV, ""))
    xdg_root = Path(tempfile.mkdtemp(prefix="harness-tests-xdg-"))
    os.environ[XDG_ENV] = str(xdg_root)


_point_xdg_at_a_temp_dir()


def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):  # xdist workers share the controller's working directory
        return
    if xdg_root is not None:
        backups = xdg_root / "agent-harness" / "backups"
        if backups.exists():
            pytest.exit(f"a backup was written to the default backup dir {backups}; the test that wrote it needs its own "
                        "backup.dir", returncode=1)
        shutil.rmtree(xdg_root, ignore_errors=True)
    if FOLDER in os.listdir(os.curdir):
        pytest.exit(f"a literal {FOLDER} folder is in {os.getcwd()}; a Windows path was used off Windows", returncode=1)
