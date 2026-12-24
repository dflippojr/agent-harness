"""Issue #1238: where a parallel run's time goes. After an xdist run the summary lists the slowest tests, the slowest files
(setup, call and teardown apart) and how long each worker was busy, so a CI log shows which tests to make cheaper and
whether a worker sat idle. Imported by conftest.py so its hooks apply to the suite. It changes no test's outcome."""

from __future__ import annotations

from collections import defaultdict

SLOWEST_TESTS = 30
SLOWEST_FILES = 40
PHASES = ("setup", "call", "teardown")


class Timings:
    """Durations of every finished phase, by test, file and worker."""

    def __init__(self):
        self.tests: dict[str, float] = defaultdict(float)
        self.files: dict[str, dict[str, float]] = defaultdict(lambda: dict.fromkeys(PHASES, 0.0))
        self.counts: dict[str, int] = defaultdict(int)
        self.workers: dict[str, dict[str, float]] = {}

    def add(self, report) -> None:
        if report.when not in PHASES:  # xdist's report of a crashed worker: phase "???", no times
            return
        file = report.nodeid.split("::", 1)[0]
        self.tests[report.nodeid] += report.duration
        self.files[file][report.when] += report.duration
        self.counts[file] += report.when == "setup"  # every test has one setup report, a skipped one too
        worker = self.workers.setdefault(getattr(report, "worker_id", "main"),
                                         {"tests": 0, "busy": 0.0, "first": report.start, "last": report.stop})
        worker["tests"] += report.when == "setup"
        worker["busy"] += report.duration
        worker["first"] = min(worker["first"], report.start)
        worker["last"] = max(worker["last"], report.stop)

    def lines(self) -> list[str]:
        out = [f"slowest {SLOWEST_TESTS} tests (seconds, setup and teardown included)"]
        out += [f"{seconds:8.1f}  {nodeid}" for nodeid, seconds in _largest(self.tests, SLOWEST_TESTS)]
        totals = {file: sum(phases.values()) for file, phases in self.files.items()}
        out.append(f"slowest {SLOWEST_FILES} of {len(totals)} files (seconds: total = setup + call + teardown)")
        for file, total in _largest(totals, SLOWEST_FILES):
            phases = " + ".join(f"{self.files[file][phase]:.1f}" for phase in PHASES)
            out.append(f"{total:8.1f}  {file} = {phases}, {self.counts[file]} tests")
        start = min(worker["first"] for worker in self.workers.values())
        out.append("workers (seconds: busy in tests, and when the last test ended after the run's first began)")
        for name, worker in sorted(self.workers.items()):
            out.append(f"{worker['busy']:8.1f}  {name}: {worker['tests']} tests, last ended at "
                       f"{worker['last'] - start:.1f}")
        return out


def _largest(seconds: dict[str, float], count: int) -> list[tuple[str, float]]:
    return sorted(seconds.items(), key=lambda item: (-item[1], item[0]))[:count]


timings = Timings()


def pytest_runtest_logreport(report):
    timings.add(report)


def pytest_terminal_summary(terminalreporter):
    if "main" in timings.workers or not timings.workers:  # a serial run has --durations; this is for the xdist one
        return
    terminalreporter.section("where the time went")
    for line in timings.lines():
        terminalreporter.write_line(line)
