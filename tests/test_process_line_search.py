"""ProcessLineSearch, file search's matcher where the time-limited regex engine is not installed (the Mac runner):
re in a child process that is stopped at the time limit. tests/test_mac_runner_search.py drives it from the bundle
the Mac gets; these tests drive it here."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import fileops
from harness.fileops import FileOps, ProcessLineSearch, SearchTimeLimit, ToolError

LINES = ["def alpha(x):", "    return x  ", "", "beta = alpha(2)", "  # alpha beta", "ALPHA", "tail"]


@pytest.fixture
def started(monkeypatch):
    """Every ProcessLineSearch a test makes, to check that each child process was stopped."""
    made: list[ProcessLineSearch] = []
    real_init = ProcessLineSearch.__init__

    def record(self, pattern):
        made.append(self)
        real_init(self, pattern)

    monkeypatch.setattr(ProcessLineSearch, "__init__", record)
    return made


def _files(tmp_path, text):
    (tmp_path / "notes.txt").write_text(text, encoding="utf-8")
    return FileOps(tmp_path, context_tokens=32000, line_search=ProcessLineSearch)


@pytest.mark.parametrize("pattern", ["alpha", r"^\s*#", r"(?i)alpha", r"x\s*$", "", r"\balpha\b", "nothing here"])
def test_it_lists_the_lines_re_search_matches(pattern):
    search = ProcessLineSearch(pattern)
    try:
        assert list(search.lines(LINES)) == [i for i, line in enumerate(LINES) if re.search(pattern, line)]
        assert list(search.lines([])) == []
    finally:
        search.close()
    assert search.proc.poll() is not None


def test_file_search_with_it_answers_as_it_does_on_the_server(tmp_path, started):
    files = _files(tmp_path, "\n".join(LINES) + "\n")
    assert files.search("alpha") == "notes.txt:1: def alpha(x):\nnotes.txt:4: beta = alpha(2)\nnotes.txt:5:   # alpha beta"
    assert files.search("alpha(") == "notes.txt:1: def alpha(x):\nnotes.txt:4: beta = alpha(2)"  # re refuses: text
    assert files.search("alpha", max_matches=1).startswith("notes.txt:1: def alpha(x):\n... (showing matches 1-1")
    assert [s.proc.poll() is not None for s in started] == [True, True, True]


def test_a_long_pattern_is_refused_before_a_child_starts(tmp_path, started):
    with pytest.raises(ToolError, match="bad search pattern: the pattern is longer than 8192 characters"):
        _files(tmp_path, "x\n").search("x" * 8193)
    assert all(not hasattr(s, "proc") for s in started)


def test_a_slow_pattern_ends_in_the_time_limit_error_and_its_child_is_stopped(tmp_path, monkeypatch, started):
    monkeypatch.setattr(fileops, "FILE_SEARCH_SECONDS", 0.3)
    begun = time.perf_counter()
    with pytest.raises(SearchTimeLimit, match=r"time limit \(0.3 seconds of matching\)"):
        _files(tmp_path, "a" * 40 + "b\n").search(r"(a|aa)+$")
    assert time.perf_counter() - begun < 5
    assert [s.proc.poll() is not None for s in started] == [True]


def test_the_time_limit_covers_the_whole_search_not_each_file(tmp_path, monkeypatch, started):
    """Each request gets only what is left of the limit; once none is left, no more requests are sent."""
    monkeypatch.setattr(fileops, "FILE_SEARCH_SECONDS", 0.3)
    search = ProcessLineSearch("x")
    try:
        search.left = 0
        with pytest.raises(SearchTimeLimit):
            list(search.lines(["x"]))
    finally:
        search.close()


def test_a_pattern_the_child_cannot_compile_is_a_bad_pattern(tmp_path, started):
    """re.escape makes any text compile, but a pattern can still fail in other ways (nesting too deep for re)."""
    with pytest.raises(ToolError, match="bad search pattern"):
        _files(tmp_path, "x\n").search("(" * 4000 + ")" * 4000)
    assert [s.proc.poll() is not None for s in started] == [True]


def test_a_child_that_stops_by_itself_is_an_error_not_an_empty_answer(started):
    search = ProcessLineSearch("x")
    try:
        search.proc.kill()
        search.proc.wait()
        with pytest.raises(ToolError, match="stopped before it finished"):
            list(search.lines(["x"]))
    finally:
        search.close()


def _gone(pid: int) -> bool:
    """Whether a process has ended: no such process, or one that has exited and waits to be reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return not state or state.startswith("Z")


def test_the_child_ends_at_its_own_time_limit_when_the_process_that_started_it_is_stopped():
    """The child bounds its own time: stopped mid-search, the parent's watcher goes with it, and the child still ends
    by the time limit instead of running the match on. Windows has neither the timer nor the CPU limit, and the Mac
    runner never runs there; the parent's watcher is the bound on that platform, so this checks POSIX only."""
    if not hasattr(signal, "setitimer"):
        return
    seconds = 1.0
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from harness import fileops
fileops.FILE_SEARCH_SECONDS = float(sys.argv[2])
search = fileops.ProcessLineSearch(r"(a+)+$")
print(search.proc.pid, flush=True)
list(search.lines(["a" * 60 + "b"]))
"""
    root = str(Path(__file__).resolve().parents[1])
    parent = subprocess.Popen([sys.executable, "-c", script, root, str(seconds)], stdout=subprocess.PIPE, text=True)
    child = None
    try:
        assert parent.stdout is not None
        child = int(parent.stdout.readline())
        time.sleep(0.2)  # the request is out and the child is matching
        assert not _gone(child)
        parent.send_signal(signal.SIGTERM)
        parent.wait(timeout=10)
        stopped = time.monotonic()
        while not _gone(child) and time.monotonic() - stopped < seconds + 3:
            time.sleep(0.05)
        assert _gone(child), f"the child was still running {time.monotonic() - stopped:.1f}s after its parent stopped"
        assert time.monotonic() - stopped < seconds + 1
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait()
        if child is not None and not _gone(child):
            os.kill(child, signal.SIGKILL)


def test_a_child_its_own_time_limit_stopped_gives_the_time_limit_error(monkeypatch, started):
    """When the child's own bound ends it a moment before the parent's watcher would, the search still ends in the
    time limit error, not in an error that says the search stopped by itself."""
    search = ProcessLineSearch("x")
    try:
        search.proc.kill()
        search.proc.wait()
        monkeypatch.setattr(fileops, "_CHILD_TIME_LIMIT_CODES", {search.proc.returncode})
        with pytest.raises(SearchTimeLimit):
            list(search.lines(["x"]))
    finally:
        search.close()
