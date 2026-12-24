"""The timing summary an xdist run prints (tests/suite_timing.py, #1238)."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import suite_timing


def _report(nodeid, when, start, stop, worker="gw0"):
    return SimpleNamespace(nodeid=nodeid, when=when, start=start, stop=stop, duration=stop - start, worker_id=worker)


def _timings():
    timings = suite_timing.Timings()
    for report in (_report("tests/test_a.py::one", "setup", 100.0, 101.0), _report("tests/test_a.py::one", "call", 101.0, 104.0),
                   _report("tests/test_a.py::one", "teardown", 104.0, 104.5),
                   _report("tests/test_b.py::two[a::b]", "setup", 102.0, 102.0, "gw1"),
                   _report("tests/test_b.py::two[a::b]", "call", 110.0, 130.0, "gw1")):
        timings.add(report)
    return timings


def test_a_test_a_file_and_a_worker_add_up_their_phases():
    timings = _timings()
    assert timings.tests == {"tests/test_a.py::one": 4.5, "tests/test_b.py::two[a::b]": 20.0}
    assert timings.files["tests/test_a.py"] == {"setup": 1.0, "call": 3.0, "teardown": 0.5}
    assert timings.counts == {"tests/test_a.py": 1, "tests/test_b.py": 1}
    assert timings.workers["gw1"] == {"tests": 1, "busy": 20.0, "first": 102.0, "last": 130.0}


def test_the_summary_lists_the_slowest_first_and_each_worker():
    text = "\n".join(_timings().lines())
    assert text.index("20.0  tests/test_b.py::two[a::b]") < text.index("4.5  tests/test_a.py::one")
    assert "4.5  tests/test_a.py = 1.0 + 3.0 + 0.5, 1 tests" in text
    assert "20.0  gw1: 1 tests, last ended at 30.0" in text


def test_a_serial_run_prints_no_summary(monkeypatch):
    timings = suite_timing.Timings()
    timings.add(SimpleNamespace(nodeid="tests/test_a.py::one", when="call", start=0.0, stop=1.0, duration=1.0))
    monkeypatch.setattr(suite_timing, "timings", timings)
    suite_timing.pytest_terminal_summary(None)  # would fail on None if it wrote anything


def test_a_crashed_worker_fails_its_test_and_the_run_goes_on(tmp_path):
    """xdist reports the test a worker died in with the phase "???" and no times, then gives its file to a new worker. The
    run must still finish every test, as it does without the summary, and the summary must still come."""
    pytest.importorskip("xdist")
    (tmp_path / "conftest.py").write_text(
        "from suite_timing import pytest_runtest_logreport, pytest_terminal_summary\n", encoding="utf-8")
    (tmp_path / "test_a.py").write_text(
        "import os\nfrom pathlib import Path\n\n\ndef test_dies_once():\n    died = Path(__file__).with_name('died')\n"
        "    if not died.exists():\n        died.touch()\n        os._exit(3)\n", encoding="utf-8")
    (tmp_path / "test_b.py").write_text("def test_after():\n    pass\n", encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    env["PYTHONPATH"] = str(Path(suite_timing.__file__).parent)
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-n", "1", "--dist", "loadfile", "-p", "no:cacheprovider",
                          "--rootdir", str(tmp_path), str(tmp_path)],
                         cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 1 and "1 failed, 2 passed" in run.stdout, run.stdout + run.stderr
    assert "where the time went" in run.stdout and "test_b.py = " in run.stdout
