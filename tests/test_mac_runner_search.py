"""File search on the Mac runner, run from the bundle the Server ships it.

The runner runs on the Mac's own Python with only the standard library (macrunner/install.sh installs httpx alone, for
the client), so these tests extract the bundle and drive the runner in a fresh interpreter that sees no site-packages:
nothing from this checkout or its virtual environment.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile

import pytest

from harness_modules.runners import mac_client

SESSION = "0123456789"
PROBE = """
import json, sys, time
from pathlib import Path
app, home, request = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3])
sys.path.insert(0, str(app))
import harness_runner as runner
for name, value in request["set"].items():  # settings of the runner's file tools, for a test
    setattr(sys.modules["harness.fileops"], name, value)
executor = runner.Executor(home / "workspaces", [], None, home)
workspace = executor.workspace(request["session"], create=True)
for name, text in request["files"].items():
    (workspace / name).write_text(text, encoding="utf-8")
started = time.perf_counter()
try:
    outcome = {"result": executor.handle("r1", "file", {"name": "search", "session": request["session"],
                                                         "args": request["args"]})}
except runner.OpError as e:
    outcome = {"error": str(e), "kind": e.kind}
outcome["seconds"] = time.perf_counter() - started
print(json.dumps(outcome))
"""


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    """The runner app folder of the bundle the Server serves, extracted."""
    root = tmp_path_factory.mktemp("mac-bundle")
    with tarfile.open(fileobj=io.BytesIO(mac_client.package_bytes()), mode="r:gz") as archive:
        archive.extractall(root, filter="data")
    return root / "app"


def run_search(bundle, tmp_path, files: dict, args: dict, settings: dict | None = None) -> dict:
    request = {"session": SESSION, "files": files, "args": args, "set": settings or {}}
    done = subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, str(bundle), str(tmp_path), json.dumps(request)],
                          capture_output=True, text=True, encoding="utf-8", timeout=60, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_runner_bundle_searches_files_on_the_standard_library_alone(bundle, tmp_path):
    outcome = run_search(bundle, tmp_path, {"notes.txt": "a needle here\nnothing\nNeedle\n"}, {"pattern": "needle"})
    assert outcome.get("result") == "notes.txt:1: a needle here", outcome


SLOW_PATTERN, SLOW_TEXT = r"(a|aa)+$", "a" * 40 + "b"  # re would take minutes on this line


def test_a_slow_pattern_on_the_runner_ends_in_the_time_limit_error_and_its_threads_keep_running(bundle, tmp_path):
    """The match runs in a child process the runner stops at the time limit (set short here), so the search ends in
    the same plain error as on the Server."""
    outcome = run_search(bundle, tmp_path, {"slow.txt": SLOW_TEXT + "\n"}, {"pattern": SLOW_PATTERN},
                         {"FILE_SEARCH_SECONDS": 0.3})
    assert outcome.get("kind") == "tool" and "time limit (0.3 seconds of matching)" in outcome["error"], outcome
    assert outcome["seconds"] < 5, outcome


def test_the_runner_searches_a_pattern_re_refuses_as_its_text_and_refuses_a_long_one(bundle, tmp_path):
    files = {"notes.txt": "call(unclosed\nother\n"}
    assert run_search(bundle, tmp_path, files, {"pattern": "(unclosed"})["result"] == "notes.txt:1: call(unclosed"
    outcome = run_search(bundle, tmp_path, files, {"pattern": "x" * 8193})
    assert outcome.get("kind") == "tool" and outcome["error"].startswith("bad search pattern: the pattern is longer "
                                                                         "than 8192 characters"), outcome
