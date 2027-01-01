"""What the agent is told about the end of a command (#1374): the last lines of a long output on the Mac, why a command
in the sandbox ended, and each failed test of a check. No Docker and no Mac: a stand-in engine, and the Mac runner's own
code without its sandbox profile."""

from __future__ import annotations

import asyncio
import io
import itertools
import threading
import time
import tracemalloc
from types import SimpleNamespace

import pytest

from harness import sandbox
from harness.config import VerifyCheck
from harness.fileops import CAPTURE_CAPPED_NOTE, OUTPUT_CAP
from harness.verify import parse_pytest, run_verify

from sandbox_engine import install, make
from test_mac_runner_isolation import SID, harness_runner
from test_phase4 import executor, needs_bash

MB = 10**6


# the Mac runner
@needs_bash
def test_the_mac_runner_keeps_the_end_of_a_long_output(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    out = ex.handle("r1", "shell", {"session": SID, "timeout": 60, "command":
                                    "echo FIRST; head -c 6000000 /dev/zero | tr '\\0' x; echo; echo 'error: the last line'; exit 3"})
    assert out["code"] == 3
    assert out["output"].startswith("FIRST\nxxx")
    assert out["output"].endswith(f"xxx\nerror: the last line\n\n{CAPTURE_CAPPED_NOTE}")
    assert "\n... [output cut] ...\n" in out["output"]
    assert len(out["output"]) < OUTPUT_CAP + 200


class LongOutput(io.RawIOBase):
    """`size` bytes of output that are made as they are read, then the last line."""

    def __init__(self, size: int):
        self.left, self.last = size, b"\nlast line\n"

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self.left:
            n = min(len(buffer), self.left)
            self.left -= n
            buffer[:n] = b"x" * n
            return n
        n = min(len(buffer), len(self.last))
        buffer[:n], self.last = self.last[:n], self.last[n:]
        return n


def mac_shell(tmp_path, monkeypatch, stdout) -> dict:
    """The Mac runner's answer for a command whose output is the stream `stdout`."""
    class Proc:
        pid, returncode = 4242, 0

        def __init__(self, *_args, **_kw):
            self.stdout = stdout

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0
    monkeypatch.setattr(harness_runner.subprocess, "Popen", Proc)
    monkeypatch.setattr(harness_runner, "signal_group", lambda *_: None)
    monkeypatch.setattr(harness_runner.Executor, "tmpdir", lambda self, sid: tmp_path)
    return executor(tmp_path, [tmp_path]).handle("r", "shell", {"session": SID, "command": "make"})


def test_the_mac_runners_memory_stays_limited(tmp_path, monkeypatch):
    """100 MB of output: what is held is a small multiple of what is kept."""
    tracemalloc.start()
    try:
        out = mac_shell(tmp_path, monkeypatch, io.BufferedReader(LongOutput(100 * MB)))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert "last line" in out["output"][-100:] and CAPTURE_CAPPED_NOTE in out["output"][-100:]
    assert peak < 12 * MB, peak


def test_the_mac_runner_joins_a_character_that_two_reads_share(tmp_path, monkeypatch):
    class Halves(io.BytesIO):
        def read1(self, _size=-1):
            return super().read1(3)

        def read(self, _size=-1):
            return super().read(3)
    text = "grün … 😀 fertig"
    assert mac_shell(tmp_path, monkeypatch, Halves(text.encode()))["output"] == text


def test_a_short_output_on_the_mac_has_no_note(tmp_path, monkeypatch):
    assert mac_shell(tmp_path, monkeypatch, io.BytesIO(b"fine\n"))["output"] == "fine\n"


def test_the_mac_runner_has_what_came_before_a_child_that_keeps_the_pipe(tmp_path, monkeypatch):
    """A child in a session of its own outlives the command's group and holds its output open: what the command wrote
    has come, and the end of the output never does."""
    stop = threading.Event()

    class HeldOpen:
        left = [b"the last line\n"]

        def read1(self, _size=-1):
            return self.left.pop() if self.left else self.read()

        def read(self, _size=-1):       # as a pipe's: it returns when it has all that was asked for, or at the end
            stop.wait(30)
            return b""

    class Impatient(threading.Thread):
        def join(self, timeout=None):
            super().join(0.5)
    monkeypatch.setattr(harness_runner, "threading", SimpleNamespace(**{**vars(threading), "Thread": Impatient}))
    try:
        assert mac_shell(tmp_path, monkeypatch, HeldOpen())["output"] == "the last line\n"
    finally:
        stop.set()


# the sandbox on the Server's own computer
def sandboxed(monkeypatch, seconds: float, code: int, out: str = "out", limit: int = 120) -> tuple[int, str]:
    """`Sandbox.exec` of a command that ends after `seconds` with what `timeout -k 5 <limit>` makes of it."""
    clock = [1000.0]
    monkeypatch.setattr(sandbox, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock[0]}))
    engine = install(monkeypatch)

    def ends(_args):
        clock[0] += seconds
        return code, out, ""
    engine.exec_result = ends
    return asyncio.run(make().exec("make", timeout=limit))


@pytest.mark.parametrize("seconds,code", [
    (1.0, 124),         # timeout 1 sleep 5
    (119.2, 124),       # timeout 119 ...: it was the command's own limit, just before the harness's
    (1.0, 137),         # killed by something else, the out-of-memory killer say
    (1.0, 1), (120.4, 1), (1.0, 0)])
def test_a_command_that_ended_by_itself_gets_no_time_out_note(monkeypatch, seconds, code):
    assert sandboxed(monkeypatch, seconds, code) == (code, "out")


@pytest.mark.parametrize("seconds,code", [
    (120.3, 124), (125.3, 137),     # stopped by the first signal, or only by the second
    (150.0, 124)])                  # the docker client was ended, as nothing came back
def test_a_command_over_the_harness_limit_gets_the_note_and_the_same_exit_code(monkeypatch, seconds, code):
    assert sandboxed(monkeypatch, seconds, code) == (124, "out\n[command timed out after 120s]")


def test_the_time_before_the_command_starts_does_not_count(monkeypatch):
    """Waiting for the engine isn't the command's time: one with a limit of its own gets no note for it."""
    clock = [1000.0]
    monkeypatch.setattr(sandbox, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock[0]}))
    engine = install(monkeypatch)

    def slow_engine(args):
        if args[1] != "exec":
            clock[0] += 100
    engine.hook = slow_engine
    engine.exec_result = lambda _args: (124, "out", "")
    assert asyncio.run(make(setup="true").exec("timeout 1 sleep 5", timeout=120))[0] == 124
    assert "timed out" not in asyncio.run(make("s2").exec("timeout 1 sleep 5", timeout=120))[1]


def test_a_check_with_a_limit_of_its_own_is_not_reported_as_over_the_harness_limit(monkeypatch, tmp_path):
    from harness.tools import Workspace
    clock = [1000.0]
    monkeypatch.setattr(sandbox, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock[0]}))
    engine = install(monkeypatch)
    took = itertools.cycle([1, 125])

    def ends(_args):
        seconds = next(took)
        clock[0] += seconds
        return (124 if seconds == 1 else 137), "error: no answer", ""
    engine.exec_result = ends
    checks = [VerifyCheck("own", "timeout 1 ./wait", timeout=120), VerifyCheck("slow", "./wait", timeout=120)]
    result = asyncio.run(Workspace(tmp_path, make(), tmp_path, 65536, verify_checks=checks).verify())
    assert [(c["code"], c["timed_out"]) for c in result.extra["verify"]["checks"]] == [(124, False), (124, True)]
    assert result.text.splitlines() == [
        "verify: 2 errors, 1 timed out (2 checks)", "[slow] TIMED OUT after 120s (exit 124)",
        "[own] ERROR error: no answer", "[slow] ERROR error: no answer"]


# verify: the summary of pytest 8 and 9 with --tb=short -ra, as it was printed
REAL = [
    ("FAILED test_x.py::test_x[one two] - AssertionError: assert 'one two' == 'no - way [x]'",
     "test_x.py::test_x[one two]", "AssertionError: assert 'one two' == 'no - way [x]'"),
    ("FAILED test_x.py::test_x[a - b] - AssertionError: assert 'a - b' == 'no - way [x]'",
     "test_x.py::test_x[a - b]", "AssertionError: assert 'a - b' == 'no - way [x]'"),
    ("FAILED test_x.py::test_x[p::q r] - AssertionError: assert 'p::q r' == 'no - way [x]'",
     "test_x.py::test_x[p::q r]", "AssertionError: assert 'p::q r' == 'no - way [x]'"),
    ("FAILED test_x.py::test_x[[a - b] - AssertionError: assert '[a - b' == 'no - way [x]'",
     "test_x.py::test_x[[a - b]", "AssertionError: assert '[a - b' == 'no - way [x]'"),
    ("FAILED test_x.py::test_x[tail - ] - AssertionError: assert 'tail - ' == 'no - way [x]'",
     "test_x.py::test_x[tail - ]", "AssertionError: assert 'tail - ' == 'no - way [x]'"),
    ("FAILED test_x.py::test_x[plain] - AssertionError: assert 'plain' == 'no - way [x]'",
     "test_x.py::test_x[plain]", "AssertionError: assert 'plain' == 'no - way [x]'"),
    ("FAILED test_x.py::TestC::test_m[one two] - assert 0", "test_x.py::TestC::test_m[one two]", "assert 0"),
    ("FAILED test_x.py::test_nomsg - AssertionError", "test_x.py::test_nomsg", "AssertionError"),
    ("FAILED test_x.py::test_s - assert [1] - 2 == 3", "test_x.py::test_s", "assert [1] - 2 == 3"),
    # pytest gives no message where the name fills the line
    ("FAILED test_x.py::test_long[kkkk - m n]", "test_x.py::test_long[kkkk - m n]", "failed"),
    ("FAILED dir with space/test_sp.py::test_s - assert 1 == 2", "dir with space/test_sp.py::test_s", "assert 1 == 2"),
    ("ERROR test_x.py::test_err[one two] - RuntimeError: set up - broke", "test_x.py::test_err[one two]",
     "RuntimeError: set up - broke"),
    ("ERROR test_y.py - ImportError: no - module", "test_y.py", "ImportError: no - module"),
    ("ERROR test_y.py", "test_y.py", "error"),
    # the message of a file that could not be read can name a test
    ("ERROR test_y.py - Failed: test_y.py::test_b: in \"parametrize\" the number of names (2):", "test_y.py",
     "Failed: test_y.py::test_b: in \"parametrize\" the number of names (2):"),
    ("ERROR pkg - ImportError: no b.py::c[x] - y", "pkg", "ImportError: no b.py::c[x] - y"),
    ("ERROR test_y.py - ImportError: no b.py::c[x] - y", "test_y.py", "ImportError: no b.py::c[x] - y"),
]


@pytest.mark.parametrize("line,nodeid,message", REAL, ids=[f"{n}-{line[1]}" for n, line in enumerate(REAL)])
def test_a_failed_test_is_read_with_any_name(line, nodeid, message):
    (found,) = parse_pytest(f"=== short test summary info ===\n{line}\n=== 1 failed in 0.12s ===\n")
    assert (found["nodeid"], found["message"]) == (nodeid, message)
    assert found["file"] == nodeid.split("::")[0]
    assert found["kind"] == line.split()[0].lower()


def test_each_failed_test_is_in_the_list_with_its_line():
    log = ("___ test_x[one two] ___\ntest_x.py:4: in test_x\n    assert v\nE   assert 'one two'\n"
           "___ test_other ___\ntest_x.py:9: in test_other\n    assert 0\nE   assert 0\n"
           "=== short test summary info ===\n"
           "FAILED test_x.py::test_x[one two] - assert 'one two'\nFAILED test_x.py::test_x[p::q r] - assert 'p::q r'\n"
           "FAILED test_x.py::test_other - assert 0\n=== 3 failed in 0.1s ===\n")

    async def exec_cmd(_command, _timeout):
        return 1, log
    text = asyncio.run(run_verify([VerifyCheck("tests", "pytest --tb=short -ra")], exec_cmd, 4000)).text
    assert text.splitlines() == [
        "verify: 3 failed (1 checks)", "[tests] FAILED test_x.py:4 assert 'one two'",
        "[tests] FAILED test_x.py:4 assert 'p::q r'", "[tests] FAILED test_x.py:9 assert 0"]


@pytest.mark.parametrize("line", [
    "ERROR    root:test_x.py:7 lost - connection",      # a captured log record
    "ERROR    root:app.py:12 test_x.py::test_x[a b] is slow",
    "ERROR    app:app.py:12 could not run Foo::bar - gone",
    "ERROR root:app.py:12 could not run Foo::bar",      # with another log format
    "FAILED to connect", "FAILED to connect - retrying", "FAILED", "ERROR ", "FAILEDtest_x.py::test_x[a b] - no"])
def test_a_line_that_names_no_test_is_no_failure(line):
    assert parse_pytest(line) == []


def test_reading_a_long_line_takes_time_in_proportion_to_its_length():
    def seconds(line: str) -> float:
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            parse_pytest(line)
            best = min(best, time.perf_counter() - start)
        return max(best, 1e-4)
    for piece in (" - ", "[", "] ", "] -", "::", "x.py::", " ", ".a", "a", "[ - "):
        for head in ("FAILED test_x.py::test_x[", "FAILED test_x.py::", "FAILED ", "ERROR    "):
            short, long = (seconds(head + piece * (n // len(piece))) for n in (20_000, 400_000))
            assert long < short * 20 * 8, (head, piece, short, long)
