"""Tells whether a piece of work held an asyncio event loop, on any host: `watching()` and `assert_loop_free`.

A late heartbeat alone does not say why it was late. The host may have run something else, or the interpreter lock may
have gone to the waiting threads slowly. So the watch counts only what shows a hold:

- a hold of the interpreter lock: no Python thread of the process ticked (neither the loop's heartbeat nor a second
  thread, the witness), and the process used CPU time meanwhile. A stalled process uses none, so a gap counts as the
  CPU time in it, at most its length, and a hold in the middle of a host's stall still counts in full.
- a loop blocked by its own code, a sleep or a computation that lets other threads run: the witness ticks, the loop is
  in a callback (not waiting for events), and its heartbeat does not tick. The time between the witness's ticks counts,
  each at most 10 ms, so a stall of the host adds nothing to speak of.

A loop's thread also stands still in a callback when a disk write waits, or when the host runs every thread but that
one. A test whose subject is a computation (does matching a pattern run on the loop?) can tell those apart with
`assert_loop_not_computing`, which counts a block only as far as the process used CPU time in it.

While it watches, the interpreter lock changes hands fast (`_quick_handover`), so a busy Python thread that gives the
lock up when asked does not look like one that holds it. A thread that the system does not run cannot ask, though: on
Windows a thread that wakes waits until one of the same priority has used up its time slice, so with every processor
busy both of the watch's threads can come late while a worker computes, which reads as a hold. So they run ahead of
threads of normal priority there (`_run_ahead`). That gives them no lock a step holds: a real hold still counts in
full. Linux has no such step for a process without privileges, and nothing changes there.

Not covered: a step that holds the lock without using CPU, such as a C call that sleeps with it, and how late the loop
runs beside a busy Python thread at the interpreter's own switch interval. Where the watch's threads come late all the
same (Linux, a refused priority, a virtual machine that is not run), a worker's CPU time still reads as a hold; the
failure message shows where each thread was before and after the longest gap. That is a hint, not proof: the
thread may have left the step that held the lock by then, and a function that only computed for long shows there too.
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any, NamedTuple

HEARTBEAT_SECONDS = 0.005  # the witness's tick, and the loop's unless its clock is coarser (tick_seconds)
MAX_HOLD_SECONDS = 0.1  # the longest a step may hold the interpreter lock, or a callback the loop
HANDOVER_SECONDS = 0.001  # the shortest wait Windows still sleeps through: below 1 ms its waiting threads spin
CONTROL_SECONDS = 30  # how long the control process may take to start, and to stop


def tick_seconds() -> float:
    """The heartbeat's tick in seconds: HEARTBEAT_SECONDS, or the loop's clock resolution where that is coarser (about
    15.6 ms on Windows). A loop runs a timer due within its clock's resolution as due now, so a shorter sleep is not a
    tick the loop keeps."""
    return max(HEARTBEAT_SECONDS, time.get_clock_info("monotonic").resolution)


class Beat(NamedTuple):
    """One tick: when, the process's CPU time then, whether the loop ticked (else the witness), and whether the loop
    was in a callback rather than waiting for events."""

    at: float
    cpu: float
    loop: bool
    busy: bool


class Watch:
    """The ticks of one watched piece of work, and what they show."""

    def __init__(self) -> None:
        self.beats: list[Beat] = []
        self.control: list[float] = []  # the control process's ticks: evidence for the message, not in the verdict
        self.places: list[tuple[float, dict[str, str]]] = []  # each witness tick: when, and where every other thread was
        self.late_error = ""  # why the watch's threads do not run ahead of the others, where they should
        self.control_error = ""  # why there are none, if the control process did not start or could not be read

    def _sorted(self) -> list[Beat]:
        return sorted(self.beats)

    def longest_hold(self) -> float:
        """The longest hold of the interpreter lock, in seconds: the most CPU time used while no thread ticked."""
        return max((min(b.at - a.at, b.cpu - a.cpu) for a, b in pairwise(self._sorted())), default=0.0)

    def longest_block(self, computing: bool = False) -> float:
        """The longest time the loop's own code kept it from ticking while the witness ticked, in seconds. With
        `computing`, a block counts as the CPU time the process used in it, at most its length: summed over the whole
        block, since the CPU clock moves in steps longer than a tick on Windows (15.6 ms)."""
        longest = blocked = used = 0.0
        last: Beat | None = None  # the witness's last tick since the loop's
        for beat in self._sorted():
            if beat.loop:
                last, blocked, used = None, 0.0, 0.0
                continue
            if last is not None and last.busy and beat.busy:
                blocked += min(beat.at - last.at, 2 * HEARTBEAT_SECONDS)
                used += beat.cpu - last.cpu
                longest = max(longest, min(blocked, used) if computing else blocked)
            last = beat
        return longest

    def report(self) -> str:
        """The longest gaps of any thread's ticks and of the loop's, with what is needed to judge them."""
        beats = self._sorted()
        lines = [f"longest hold {self.longest_hold():.3f}s, longest block {self.longest_block():.3f}s "
                 f"({self.longest_block(computing=True):.3f}s computing), tick {tick_seconds():.4f}s, "
                 f"{threading.active_count()} threads"]
        for name, ticks in (("all threads", beats), ("the loop", [b for b in beats if b.loop])):
            for a, b in sorted(pairwise(ticks), key=lambda gap: gap[0].at - gap[1].at)[:3]:
                overlaps = [min(b.at, d) - max(a.at, c) for c, d in pairwise(self.control)]
                control = f"{max([0.0, *overlaps]):.3f}s" if self.control else "unknown"
                lines.append(f"{name}: a gap of {b.at - a.at:.3f}s at {a.at - beats[0].at:.3f}s, "
                             f"{b.cpu - a.cpu:.3f}s of CPU, longest control gap in it {control}")
        lines += self._around_the_longest_gap(beats)
        if self.late_error:
            lines.append(f"the watch's threads do not run ahead of the others: {self.late_error}")
        if self.control_error:
            lines.append(f"no control process to compare with: {self.control_error}")
        return "\n".join(lines)

    def _around_the_longest_gap(self, beats: list[Beat]) -> list[str]:
        """Where each thread was at the witness's ticks before and after the longest gap, as a hint at the
        step that held the lock. Functions, files' names and lines only."""
        if not self.places or len(beats) < 2:
            return []
        start, end = max(pairwise(beats), key=lambda gap: gap[1].at - gap[0].at)
        before = next((where for at, where in reversed(self.places) if at <= start.at), {})
        after = next((where for at, where in self.places if at >= end.at), {})
        return [f"around the longest gap, thread {name}: {before.get(name, 'none')} -> {after.get(name, 'none')}"
                for name in sorted({*before, *after})]

    async def run(self, work: Callable[[], Awaitable[Any]]) -> Any:
        """The work's result or exception, with the loop's heartbeat and the witness ticking from before its start to
        its end. A step that holds the loop before the work's first await shows too."""
        tick, stop, waiting = tick_seconds(), threading.Event(), False
        selector = vars(asyncio.get_running_loop())["_selector"]  # what an asyncio loop waits for events in
        select = selector.select

        def noted_select(timeout=None):
            nonlocal waiting
            waiting = True
            try:
                return select(timeout)
            finally:
                waiting = False

        def beat(loop: bool) -> float:
            at = time.perf_counter()
            self.beats.append(Beat(at, time.process_time(), loop, not waiting))
            return at

        def witness() -> None:
            self.late_error = _run_ahead(True) or self.late_error
            while not stop.is_set():
                self.places.append((beat(loop=False), _places()))
                time.sleep(HEARTBEAT_SECONDS)  # finer than the loop's clock on Windows too, from Python 3.11

        async def heartbeat() -> None:
            while not stop.is_set():
                beat(loop=True)
                await asyncio.sleep(tick)

        self.late_error = _run_ahead(True)
        beat(loop=True)
        selector.select = noted_select
        other = threading.Thread(target=witness)
        other.start()
        beating = asyncio.create_task(heartbeat())
        try:
            return await work()
        except Exception as e:  # noqa: BLE001 - the test inspects what came back
            return e
        finally:
            beat(loop=True)
            stop.set()
            await beating
            other.join()
            del selector.select
            _run_ahead(False)


def _places() -> dict[str, str]:
    """Where every thread but this one is: its name, and the function, file name and line it runs."""
    names = {t.ident: t.name for t in threading.enumerate()}
    return {names.get(ident, str(ident)): f"{f.f_code.co_name} ({Path(f.f_code.co_filename).name}:{f.f_lineno})"
            for ident, f in sys._current_frames().items() if ident != threading.get_ident()}


def _run_ahead(ahead: bool) -> str:
    """On Windows, has the calling thread run ahead of threads of normal priority, or puts it back to normal: a thread
    of higher priority that is ready takes the processor at once. Returns why it could not, or "". Elsewhere it does
    nothing: on Linux it would need a privilege."""
    if sys.platform != "win32":
        return ""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThread.restype = ctypes.c_void_p
    kernel32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
    priority = 2 if ahead else 0  # THREAD_PRIORITY_HIGHEST, THREAD_PRIORITY_NORMAL
    if kernel32.SetThreadPriority(kernel32.GetCurrentThread(), priority):
        return ""
    return f"Windows error {ctypes.get_last_error()}"


def assert_loop_free(watch: Watch) -> None:
    held = max(watch.longest_hold(), watch.longest_block())
    assert held < MAX_HOLD_SECONDS, f"the event loop was held for {held:.3f}s\n{watch.report()}"


def assert_loop_not_computing(watch: Watch) -> None:
    """`assert_loop_free` for a test that asks only whether a computation ran on the loop: a callback that waits without
    CPU, such as one behind a slow disk write, passes. The CPU time is the whole process's, so one that waits for a
    computation in another thread is counted."""
    held = max(watch.longest_hold(), watch.longest_block(computing=True))
    assert held < MAX_HOLD_SECONDS, f"the event loop was held for {held:.3f}s\n{watch.report()}"


@contextlib.contextmanager
def _quick_handover() -> Iterator[None]:
    """Threads waiting for the interpreter lock ask for it after 1 ms, not 5. On Windows that wait ends only at the
    system timer, 15.6 ms apart unless the process asks for 1 ms: with a few threads waiting, the loop's turn beside a
    busy Python thread can come more than 0.1 s late although no step holds the lock."""
    switch = sys.getswitchinterval()
    sys.setswitchinterval(HANDOVER_SECONDS)
    try:
        if sys.platform == "win32":
            winmm = ctypes.WinDLL("winmm")
            winmm.timeBeginPeriod(1)
            try:
                yield
            finally:
                winmm.timeEndPeriod(1)
        else:
            yield
    finally:
        sys.setswitchinterval(switch)


CONTROL_CODE = """
import asyncio, json, sys, threading, time
tick = float(sys.argv[1])
stop = threading.Event()
threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()
ticks = [time.perf_counter()]
async def beat():
    for _ in range(5):
        await asyncio.sleep(tick)
        ticks.append(time.perf_counter())
    print('READY', flush=True)
    while not stop.is_set():
        await asyncio.sleep(tick)
        ticks.append(time.perf_counter())
asyncio.run(beat())
print(json.dumps(ticks), flush=True)
"""


@contextlib.contextmanager
def _control_beside(watch: Watch) -> Iterator[None]:
    """A second process running a heartbeat over the block, whose tick times go to `watch.control`. Both processes read
    time.perf_counter, which is one clock for the whole system, so their times line up. It is evidence for the failure
    message only: if it does not start in time or its output cannot be read, `watch.control_error` says so and the
    block runs all the same."""
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, "-I", "-c", CONTROL_CODE, repr(tick_seconds())],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        _wait_until_ready(proc)
    except Exception as e:  # noqa: BLE001 - whatever stops the control, the work is still judged
        watch.control_error = f"it did not start: {e!r}"
    try:
        yield
    finally:
        if proc is not None:
            try:
                out = _stop_control(proc)
                if not watch.control_error:
                    watch.control = [float(at) for at in json.loads(out)]
            except Exception as e:  # noqa: BLE001 - as above
                watch.control_error = watch.control_error or f"its output could not be read: {e!r}"


def _wait_until_ready(proc: subprocess.Popen) -> None:
    ready: queue.Queue[str] = queue.Queue()
    stdout = proc.stdout
    assert stdout is not None
    threading.Thread(target=lambda: ready.put(stdout.readline()), daemon=True).start()
    try:
        line = ready.get(timeout=CONTROL_SECONDS)
    except queue.Empty:
        proc.kill()  # which also ends the thread's read, so nothing else reads the output when it is stopped
        raise TimeoutError(f"not ready after {CONTROL_SECONDS} s") from None
    if line.strip() != "READY":
        raise RuntimeError(f"it said {line!r}, not READY")


def _stop_control(proc: subprocess.Popen) -> str:
    """Stops the control by closing its stdin, returns what it printed, and kills it if it has not exited."""
    try:
        out, _ = proc.communicate("", timeout=CONTROL_SECONDS)
        return out
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@contextlib.contextmanager
def watching() -> Iterator[Watch]:
    """A Watch for one piece of work: pass it to `watch.run` in a loop started inside the block, and judge it after the
    block with `assert_loop_free`."""
    watch = Watch()
    with _control_beside(watch), _quick_handover():
        yield watch
