"""Preparing patterns one at a time, within each call's time limit, and the memory bound that gives.

A pattern near the unrolled-size limit takes a large share of the process's resident size while regex compiles it.
harness/pattern_search.py prepares one pattern at a time, whichever threads ask, and waiting for that turn counts
against the call's own preparation time limit, so every call still ends within it.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from harness import pattern_search
from harness.pattern_search import SearchTimeLimit

LIMIT_SECONDS = 0.3
MARGIN_SECONDS = 0.5  # past the time limit, for a loaded test run


def test_a_call_waiting_for_another_preparation_ends_by_its_own_time_limit(monkeypatch):
    """One preparation holds its turn well past the time limit; a second call, for another pattern, gives the time
    limit error by the end of its own limit instead of waiting for the first or preparing beside it."""
    pattern_search.clear_compiled()
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", LIMIT_SECONDS)
    held, release = threading.Event(), threading.Event()
    real_compile = pattern_search._compile_regex

    def compile_regex(text):
        if "held" in text:  # the first call's pattern: it keeps its turn until released
            held.set()
            release.wait(10)
        return real_compile(text)

    def prepare_held():
        try:
            pattern_search.compile_pattern("held")
        except SearchTimeLimit:  # it may end past its own limit once released; only its turn matters here
            pass

    monkeypatch.setattr(pattern_search, "_compile_regex", compile_regex)
    first = threading.Thread(target=prepare_held)
    first.start()
    try:
        assert held.wait(5), "the first preparation did not start"
        started = time.monotonic()
        with pytest.raises(SearchTimeLimit, match=r"time limit \(0.3 seconds"):
            pattern_search.compile_pattern("other")
        elapsed = time.monotonic() - started
        assert elapsed < LIMIT_SECONDS + MARGIN_SECONDS, f"the second call ended after {elapsed:.2f}s"
    finally:
        release.set()
        first.join(10)
        pattern_search.clear_compiled()


# Four different sets at the unrolled-size limit, matched case-insensitively: the heaviest sets measured to prepare
# (each one alone raises the resident size by about 120-140 MiB on the tower, Linux, regex 2026.12.10).
LARGE_SETS = ["[ά-ώ]{49997}", "[ί-ώ]{49997}", "[ΰ-ψ]{49997}", "[ά-ϋ]{49997}"]
# Measured with this test's script on the tower (Linux, Python 3.12.14, 2026-12-18, load average 2.3-2.4), peak above
# the base:
#   one preparation at a time, one limit's worth kept: 269.6-269.9 MiB in 5 runs; 257.2-269.5 MiB in 3 runs from a
#   parent holding 700 MiB
#   before (any number at once, up to four limits' worth kept): 387.2, 387.8, 387.9, 447.2, 447.6, 505.5 MiB
# The bound is the measured peak and about 30% more.
PEAK_BOUND_MIB = 350

_PEAK_SCRIPT = """
import sys, threading
sys.path.insert(0, sys.argv[1])
from harness import pattern_search

def resident():
    import psutil
    return psutil.Process().memory_info().rss

def status(field):
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith(field + ":"):
                return int(line.split()[1]) * 1024  # kB
    raise OSError(field)

# Start the peak from here. On Linux ru_maxrss carries the parent's peak across fork and exec (an xdist worker can be
# far larger than this child), so the peak there is /proc's VmHWM, reset to the current size.
def start_peak():
    if sys.platform.startswith("linux"):
        with open("/proc/self/clear_refs", "w") as refs:
            refs.write("5")

def peak():
    if sys.platform.startswith("linux"):
        return status("VmHWM")
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
                                                     "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                                                     "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                                                     "PagefileUsage", "PeakPagefileUsage")]

        current = ctypes.windll.kernel32.GetCurrentProcess
        current.restype, current.argtypes = wintypes.HANDLE, []
        info = ctypes.windll.psapi.GetProcessMemoryInfo
        info.restype, info.argtypes = wintypes.BOOL, [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if not info(current(), ctypes.byref(counters), counters.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return counters.PeakWorkingSetSize
    import resource
    most = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return most if sys.platform == "darwin" else most * 1024  # bytes on macOS, KiB on other Unix systems

pattern_search.find_passages("some text", r"\\w")  # warm up: imports, re's word set
start_peak()
base = resident()
errors = []

def find(pattern):
    try:
        pattern_search.find_passages("some text", pattern)
    except BaseException as e:
        errors.append(repr(e))

threads = [threading.Thread(target=find, args=(pattern,)) for pattern in sys.argv[2:]]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
print("errors", errors)
print("peak", (peak() - base) / 2**20)
"""


def test_four_large_case_insensitive_finds_at_once_stay_under_the_memory_bound():
    """The four sets go through the find tools' entry (find_passages) in four threads of a child process, so the test
    run's own memory does not count; the child reports its own peak resident size above its base after warm-up.
    Each find ends at once (the text is short), so this bounds the patterns prepared at once; finds still matching
    keep their patterns, which this does not bound."""
    root = str(Path(__file__).resolve().parents[1])
    try:
        done = subprocess.run([sys.executable, "-c", _PEAK_SCRIPT, root, *LARGE_SETS], capture_output=True,
                              text=True, encoding="utf-8", timeout=120)
    except subprocess.TimeoutExpired:
        pytest.fail("preparing the four patterns ran for more than 120 seconds")
    assert done.returncode == 0, done.stderr[-2000:]
    lines = dict(line.split(" ", 1) for line in done.stdout.strip().splitlines())
    assert lines["errors"] == "[]", lines["errors"]
    peak = float(lines["peak"])
    assert peak < PEAK_BOUND_MIB, f"preparing the four patterns at once raised the resident size by {peak:.0f} MiB"
