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
xdg_root: Path | None = None  # this run's XDG_DATA_HOME, set on the controller by pytest_configure


def pytest_configure(config):
    global xdg_root
    if hasattr(config, "workerinput"):  # xdist workers inherit the controller's XDG_DATA_HOME; they must not replace it
        return
    xdg_root = Path(tempfile.mkdtemp(prefix="harness-tests-xdg-"))
    os.environ[XDG_ENV] = str(xdg_root)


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
