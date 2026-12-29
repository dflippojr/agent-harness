"""Issue #525: the disk watchdog stops a sandbox command while it runs once it writes past the workspace quota or eats
into the data drive's free-space floor, and leaves commands under the quota alone."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from sandbox_engine import FakeEngine, install

from harness import disk_watch, sandbox
from harness.config import SandboxConfig
from harness.fileops import SizeUnknown, ToolError

MB = 2**20
TOTAL = 1000 * MB   # the simulated data drive


class FakeDocker(FakeEngine):
    """A fake engine with a running session container whose exec writes `chunks` 1 MB files into the workspace, one
    every `pace` seconds, until it finishes or the container is removed or killed. Once `paced`
    (`_pace_by_the_watch`), it holds each next chunk until a watchdog check has seen the last one under its limits
    (`clear`), so what it writes depends on the watchdog's checks, not on the clock (#906)."""

    def __init__(self, workspace: Path, chunks: int = 0, pace: float = 0.01, fail: tuple = (), stuck: bool = False):
        super().__init__()
        self.workspace = workspace
        self.chunks = chunks
        self.pace = pace
        self.fail = fail        # docker verbs that fail without stopping anything
        self.stuck = stuck      # a cancelled exec client that is never gone (still being spawned past the drain)
        self.restarted = asyncio.Event()
        self.written = 0
        self.other = 0          # bytes something else used on the drive
        self.drain = 0
        self.paced = False
        self.cleared = 0        # chunks a watchdog check has seen and found under the limits
        self._checked = asyncio.Event()
        self.unchecked = False  # a paced chunk went unchecked: no watchdog check cleared it or stopped the command

    def clear(self, seen: int) -> None:
        """A watchdog check saw `seen` chunks and found the workspace under its limits."""
        self.cleared = max(self.cleared, seen)
        self._checked.set()

    async def _wait_cleared(self) -> None:
        """Until a check has cleared every chunk written so far. A watchdog that neither clears the last chunk nor stops
        the command within 10 s fails the command rather than hanging the test, and marks `unchecked`: the end-of-run
        scan would still report the quota then, so the test must look at this too."""
        deadline = time.monotonic() + 10
        try:
            while self.cleared < self.written:
                self._checked.clear()
                await asyncio.wait_for(self._checked.wait(), max(0, deadline - time.monotonic()))
        except TimeoutError:
            self.unchecked = True
            raise

    async def __call__(self, args, timeout=60, input_=None, env=None, drain=0, finished=None, **kw):
        if args[1] == "exec":
            self.drain = drain
        return await super().__call__(args, timeout, input_, env, drain=drain, finished=finished)

    def outlives(self, args: list[str]) -> bool:
        return self.stuck and args[1] == "exec"

    async def answer(self, args):
        verb = args[1]
        if verb in self.fail:
            return 1, "", f"{verb} failed"
        if verb in ("rm", "kill"):
            self.restarted.set()
        if verb != "exec":
            return await super().answer(args)
        result = await super().answer(args)    # the container must exist and run
        return result if result[0] != 0 else await self.write(args)

    async def write(self, args):
        """What the exec does in the workspace."""
        for name in args[-1].split()[2:] if args[-1].startswith("rm -f ") else ():
            (self.workspace / name).unlink()
        for _ in range(self.chunks):
            if self.restarted.is_set():
                return 137, "", ""
            (self.workspace / f"blob{self.written}").write_bytes(b"\0" * MB)
            self.written += 1
            await asyncio.sleep(self.pace)
            if self.paced:
                await self._wait_cleared()
        return 0, "built", ""

    def free(self) -> int:
        used = sum(p.stat().st_size for p in self.workspace.iterdir())
        return TOTAL - used - self.other


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(disk_watch, "FREE_POLL_SECONDS", 0.005)
    monkeypatch.setattr(disk_watch, "MIN_SCAN_SECONDS", 0.5)   # long enough that the free-space bound has to trigger scans


def make(monkeypatch, tmp_path, limits, **kw):
    fake = install(monkeypatch, FakeDocker(tmp_path, **kw))
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: fake.free())
    events = []

    async def disk_limits():
        return limits
    box = sandbox.Sandbox("s1", tmp_path, SandboxConfig(), disk_limits=disk_limits,
                          on_event=lambda t, d: events.append((t, d)))
    fail, fake.fail = fake.fail, ()
    asyncio.run(box.ensure_running())   # the session's container, made by this daemon
    fake.fail = fail
    fake.calls.clear()
    return box, fake, events


def restarted_daemon(box: sandbox.Sandbox, **kw) -> sandbox.Sandbox:
    """The same session's Sandbox in a new daemon process: it knows nothing the old one knew."""
    return sandbox.Sandbox(box.session_id, box.workspace, box.cfg, setup=box.setup, known=True,
                           disk_limits=box.disk_limits, **kw)


def test_command_writing_past_quota_is_stopped_during_the_run(monkeypatch, tmp_path):
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200)
    with pytest.raises(disk_watch.DiskLimitExceeded) as err:
        asyncio.run(box.exec("make huge"))
    assert isinstance(err.value, ToolError)    # reaches the model as a tool error
    assert "past its 10 MB quota" in str(err.value) and "background processes are gone" in str(err.value)
    assert "rm" in fake.verbs() and "restart" not in fake.verbs()
    assert fake.written < 20                   # stopped while it ran, not after all 200 MB
    assert events and events[0][0] == "sandbox_disk_limit" and events[0][1]["stopped"]


def test_free_space_floor_is_kept(monkeypatch, tmp_path):
    # The quota alone would allow 900 MB, but the drive must keep 950 MB free.
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(900 * MB, 950 * MB), chunks=200)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="data drive"):
        asyncio.run(box.exec("make huge"))
    assert fake.written < 60
    assert fake.free() > 930 * MB              # stopped within a couple of polls of the floor


def test_command_under_quota_is_unaffected(monkeypatch, tmp_path):
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(50 * MB, 100 * MB), chunks=20)
    assert asyncio.run(box.exec("make")) == (0, "built")
    assert "rm" not in fake.verbs() and not events and fake.written == 20


def test_no_limits_runs_unwatched(monkeypatch, tmp_path):
    box, fake, _ = make(monkeypatch, tmp_path, None, chunks=5)
    assert asyncio.run(box.exec("make")) == (0, "built")


def test_workspace_already_over_quota_may_shrink_but_not_grow(monkeypatch, tmp_path):
    for i in range(30):
        (tmp_path / f"old{i}").write_bytes(b"\0" * MB)
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB))
    assert asyncio.run(box.exec("rm -f " + " ".join(f"old{i}" for i in range(10))))[0] == 0   # shrinking runs
    assert len(list(tmp_path.iterdir())) == 20
    fake.chunks = 200
    with pytest.raises(disk_watch.DiskLimitExceeded):
        asyncio.run(box.exec("make huge"))
    assert fake.written < 10                                  # still over quota at 20 MB: no growth


def _slow_watch(monkeypatch, fake: FakeDocker, slow: str, seconds: float = 0.2) -> None:
    """Make each free-space read ("poll") or each workspace walk ("scan") take `seconds`, as a loaded runner can
    (#906). Both run in threads, so the command keeps writing meanwhile."""
    if slow == "poll":
        monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: (time.sleep(seconds), fake.free())[1])
    elif slow == "scan":
        walk = disk_watch.dir_size
        monkeypatch.setattr(disk_watch, "dir_size", lambda root: (time.sleep(seconds), walk(root))[1])


def _pace_by_the_watch(monkeypatch, fake: FakeDocker) -> None:
    """Let `fake` write its next chunk only once one of the watchdog's free-space checks has seen the last one and
    found no limit possibly passed. The workspace holds nothing but its chunks, so the free space a check read says
    how many it saw."""
    fake.paced = True
    may_be_over = disk_watch.DiskWatch._may_be_over

    def checked(self, free: int):
        over = may_be_over(self, free)
        if not over:
            fake.clear((TOTAL - free) // MB)
        return over
    monkeypatch.setattr(disk_watch.DiskWatch, "_may_be_over", checked)


@pytest.mark.parametrize("slow", ["", "poll", "scan"])
def test_member_growth_is_capped_by_the_account_quota(monkeypatch, tmp_path, slow):
    """The account starts at 95 of its 100 MB, so the 6th 1 MB chunk passes the quota. The watchdog's guarantee: its
    first free-space check after that write bounds the account over the quota and scans, and the scan stops the
    command. Paced by those checks, the command writes exactly 6 chunks however slow the polls or scans are (#906)."""
    def usage() -> int:
        return 95 * MB + sum(p.stat().st_size for p in tmp_path.iterdir())
    limits = disk_watch.DiskLimits(500 * MB, 100 * MB, disk_watch.AccountLimit(100 * MB, usage))
    box, fake, _ = make(monkeypatch, tmp_path, limits, chunks=200)
    _slow_watch(monkeypatch, fake, slow)
    _pace_by_the_watch(monkeypatch, fake)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="past its 100 MB disk quota"):
        asyncio.run(box.exec("make huge"))
    assert fake.written == 6
    assert not fake.unchecked  # the watchdog stopped the command while it ran, not the end-of-run scan after it


def test_concurrent_member_commands_share_the_account_quota(monkeypatch, tmp_path):
    # Two sessions of one member start with 100 MB of account quota left and each writes 150 MB. A fixed budget per
    # command would let each write 100 MB; measuring the account while they run stops them near the quota.
    roots = [tmp_path / "a", tmp_path / "b"]
    engine = install(monkeypatch)
    writers = {}
    for name, root in zip("ab", roots, strict=True):
        root.mkdir()
        writers[name] = FakeDocker(root, chunks=150, pace=0.02)

    def hook(args):
        if args[1] in ("rm", "kill"):   # ends that session's writer
            cid = engine.ctr(args[-1])
            if cid is not None:
                writers[engine.containers[cid]["labels"][sandbox.SANDBOX_LABEL]].restarted.set()
        if args[1] == "exec":
            cid = engine.ctr(args[args.index("-w") + 2])
            return writers[engine.containers[cid]["labels"][sandbox.SANDBOX_LABEL]].write(args)
        return None
    engine.hook = hook

    def used() -> int:
        return sum(p.stat().st_size for r in roots for p in r.iterdir())
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: TOTAL - used())
    limits = disk_watch.DiskLimits(500 * MB, 100 * MB, disk_watch.AccountLimit(100 * MB, used))

    async def disk_limits():
        return limits

    async def both():
        boxes = [sandbox.Sandbox(n, r, SandboxConfig(), disk_limits=disk_limits) for n, r in zip("ab", roots, strict=True)]
        return await asyncio.gather(*(b.exec("make") for b in boxes), return_exceptions=True)
    results = asyncio.run(both())
    assert any(isinstance(r, disk_watch.DiskLimitExceeded) for r in results)
    assert used() < 140 * MB   # a fixed 100 MB budget per command would allow 200 MB


def test_floor_starts_below_free_space_when_the_drive_is_already_low(tmp_path, monkeypatch):
    # Already under the minimum: a cleanup command still runs, and the watchdog only allows a little more use.
    watch = disk_watch.DiskWatch(tmp_path, disk_watch.DiskLimits(10 * MB, 2000 * MB))
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: 1000 * MB)
    watch.start()
    assert watch.floor == 1000 * MB - disk_watch.FREE_SLACK_BYTES
    assert watch._floor_reason(1000 * MB) == ""


def test_floor_stays_above_zero_when_the_drive_is_nearly_full(tmp_path, monkeypatch):
    watch = disk_watch.DiskWatch(tmp_path, disk_watch.DiskLimits(10 * MB, 900 * MB))
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: 100 * MB)
    watch.start()
    assert watch.floor == 50 * MB                       # half of what is left, not all of it
    assert "data drive" in watch._floor_reason(40 * MB)


def test_growth_during_a_scan_counts_as_lost_space(tmp_path, monkeypatch):
    # The walk measures the workspace, then the command writes 20 MB before the scan ends. That growth must show up
    # as free space lost since the scan, or the next scan waits for the timer.
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: TOTAL - sum(p.stat().st_size
                                                                             for p in tmp_path.iterdir()))
    measure = disk_watch.dir_size

    def grows_after_measuring(root):
        size = measure(root)
        (tmp_path / "late").write_bytes(b"\0" * 20 * MB)
        return size
    monkeypatch.setattr(disk_watch, "dir_size", grows_after_measuring)
    watch = disk_watch.DiskWatch(tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB))
    watch.start()
    assert watch._may_be_over(watch._free())


def test_failed_setup_from_the_watchdog_is_reported_not_raised(monkeypatch, tmp_path):
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(5 * MB, 100 * MB), chunks=200)
    box.setup = "npm install"
    async def go():
        assert await box.ensure_running() == "running"
        return await box._run_setup()
    assert asyncio.run(go()).startswith("failed (the command was stopped")
    assert [t for t, _ in events].count("sandbox_setup") == 1


def test_disk_limit_event_unthrottles_the_quota_check():
    from types import SimpleNamespace

    from harness import runner
    emitted = []
    fake = SimpleNamespace(_quota_checked={"s1": 1.0}, bus=SimpleNamespace(emit=lambda *a: emitted.append(a)))
    runner.Runner._sandbox_event(fake, "s1", "sandbox_disk_limit", {"reason": "x"})
    assert "s1" not in fake._quota_checked and emitted == [("s1", "sandbox_disk_limit", {"reason": "x"})]


def test_runner_disk_limits(monkeypatch):
    from types import SimpleNamespace

    from harness import runner, storage
    monkeypatch.setattr(storage, "account_usage_bytes", lambda cfg, uid: 70 * MB if uid == "u1" else 0)
    sessions = {"own": {"id": "own", "owner_id": None}, "mem": {"id": "mem", "owner_id": "u1"},
                "gone": {"id": "gone", "owner_id": "u2"}}
    accounts = {"u1": {"disk_quota_bytes": 100 * MB}}
    fake = SimpleNamespace(
        db=SimpleNamespace(sessions=SimpleNamespace(get_session=sessions.get), accounts=SimpleNamespace(account_by_id=accounts.get)),
        cfg=SimpleNamespace(cleanup=SimpleNamespace(min_free_gb=2)), quota_mb=lambda s: 300)
    own = asyncio.run(runner.Runner._disk_limits(fake, "own"))
    assert own == disk_watch.DiskLimits(300 * MB, 2 * 2**30)
    member = asyncio.run(runner.Runner._disk_limits(fake, "mem"))
    assert member.account.quota_bytes == 100 * MB and member.account.usage() == 70 * MB   # measured live
    assert asyncio.run(runner.Runner._disk_limits(fake, "gone")).account.quota_bytes == 0  # no account: no growth


def test_watchdog_error_stops_the_command_in_the_container(monkeypatch, tmp_path):
    # Cancelling the docker exec client alone would leave the writer running in the container with nothing watching.
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(500 * MB, 100 * MB), chunks=200)

    free = disk_watch.DiskWatch._free
    calls = []

    def broken(self):
        calls.append(1)
        if len(calls) > 2:     # measures the start, then fails mid-run
            raise OSError("drive gone")
        return free(self)
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", broken)
    with pytest.raises(disk_watch.DiskLimitExceeded, match=r"disk watchdog failed \(OSError: drive gone\)"):
        asyncio.run(box.exec("make huge"))
    assert "rm" in fake.verbs() and fake.written < 20 and events[0][1]["stopped"]


@pytest.mark.parametrize("look", [1, 2, 3])
@pytest.mark.parametrize("passes", [True, False])
def test_a_size_that_is_unknown_for_a_moment_stops_no_command(monkeypatch, tmp_path, look, passes):
    """At the start, while the command runs, and in the last look after it has ended."""
    monkeypatch.setattr(disk_watch, "SIZE_RETRY_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(disk_watch, "MIN_SCAN_SECONDS", 0)
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(500 * MB, 100 * MB), chunks=0)
    real, looks, began, ended = disk_watch.dir_size, [], [], []

    async def command(*_args, **_kwargs):
        began.append(len(looks))
        while len(looks) == began[0] and look == 2:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        ended.append(True)
        return 0, "built", ""

    def size(root):
        looks.append(root)
        at = 3 if ended else 2 if began else 1
        if at == look and not (passes and failed):
            failed.append(at)
            raise SizeUnknown
        return real(root)
    failed: list[int] = []
    monkeypatch.setattr(disk_watch, "dir_size", size)
    monkeypatch.setattr(box, "_client", command)
    if passes:
        assert asyncio.run(box.exec("make"))[:2] == (0, "built")
        assert "rm" not in fake.verbs()
    else:
        with pytest.raises(ToolError, match="could not be measured"):
            asyncio.run(box.exec("make"))
        assert len(failed) >= 2
    assert failed


def test_failed_removal_falls_back_to_kill(monkeypatch, tmp_path):
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200,
                             fail=("rm",))
    with pytest.raises(disk_watch.DiskLimitExceeded, match="was stopped because"):
        asyncio.run(box.exec("make huge"))
    verbs = fake.verbs()
    assert verbs[-2:] == ["rm", "kill"] and fake.written < 20 and events[0][1]["stopped"]


def test_exec_client_outliving_the_drain_leaves_the_container_stopped(monkeypatch, tmp_path):
    # A client still being spawned after the drain finds no container to exec into: it is removed, never restarted.
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200, stuck=True)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="was stopped because"):
        asyncio.run(box.exec("make huge"))
    assert "rm" in fake.verbs() and not {"restart", "start"} & set(fake.verbs()) and events[0][1]["stopped"]


def test_container_that_cannot_be_stopped_is_not_reported_stopped(monkeypatch, tmp_path):
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=40,
                             fail=("rm", "kill"))
    with pytest.raises(disk_watch.DiskLimitExceeded,
                       match=r"could not be stopped \(rm failed; kill failed\)") as err:
        asyncio.run(box.exec("make huge"))
    assert "may still be running" in str(err.value) and "background processes are gone" not in str(err.value)
    assert events[0][1]["stopped"] is False


def test_container_already_stopped_counts_as_stopped(monkeypatch, tmp_path):
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=40,
                             fail=("rm", "kill"))
    docker = sandbox.run_cmd

    async def dies_before_the_kill(args, **kw):
        if args[1] == "kill":
            fake._stop(fake.ctr(args[-1]))
        return await docker(args, **kw)
    monkeypatch.setattr(sandbox, "run_cmd", dies_before_the_kill)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="was stopped because"):
        asyncio.run(box.exec("make huge"))
    assert events[0][1]["stopped"]


def test_free_space_is_polled_while_a_slow_scan_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(disk_watch, "MIN_SCAN_SECONDS", 0.05)    # a scan starts early in the run
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(900 * MB, 950 * MB), chunks=200)
    measure = disk_watch.dir_size
    scans = []

    def slow(root):
        scans.append(root)
        if len(scans) > 1:      # every scan after the starting one takes longer than the whole command would
            time.sleep(1.5)
        return measure(root)
    monkeypatch.setattr(disk_watch, "dir_size", slow)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="data drive"):
        asyncio.run(box.exec("make huge"))
    assert len(scans) > 1 and fake.written < 80   # the floor stopped it while the scan was still running


def test_limit_seen_as_the_command_ends_still_stops_the_container(monkeypatch, tmp_path):
    # The shell exits while a background writer crosses the quota: both tasks finish before the wait resumes.
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=0)

    async def at_once(self):
        return "the workspace grew to 11 MB, past its 10 MB quota"
    monkeypatch.setattr(disk_watch.DiskWatch, "run", at_once)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="past its 10 MB quota"):
        asyncio.run(box.exec("make & exit"))
    assert "rm" in fake.verbs() and events[0][0] == "sandbox_disk_limit"


@pytest.mark.parametrize("limits, match", [
    (disk_watch.DiskLimits(900 * MB, 950 * MB), "data drive"),
    (disk_watch.DiskLimits(10 * MB, 100 * MB), "past its 10 MB quota"),
])
def test_burst_between_polls_is_caught_when_the_command_ends(monkeypatch, tmp_path, limits, match):
    monkeypatch.setattr(disk_watch, "FREE_POLL_SECONDS", 60)     # the watchdog never polls during the command
    box, fake, events = make(monkeypatch, tmp_path, limits, chunks=60, pace=0)
    with pytest.raises(disk_watch.DiskLimitExceeded, match=match):
        asyncio.run(box.exec("make burst"))
    assert fake.written == 60 and "rm" in fake.verbs() and events[0][0] == "sandbox_disk_limit"


def test_final_scan_catches_growth_free_space_does_not_show(monkeypatch, tmp_path):
    # A short command in a slow tree passes its quota while other sessions free as much space (or it writes a sparse
    # file): free space says nothing, so the final scan has to run anyway.
    monkeypatch.setattr(disk_watch, "FREE_POLL_SECONDS", 60)
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=20, pace=0)
    monkeypatch.setattr(disk_watch.DiskWatch, "_free", lambda self: TOTAL)
    measure = disk_watch.dir_size

    def slow(root):
        time.sleep(0.3)         # a scan costs far more than the command runs
        return measure(root)
    monkeypatch.setattr(disk_watch, "dir_size", slow)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="past its 10 MB quota"):
        asyncio.run(box.exec("make"))


def test_free_space_is_polled_during_the_final_scan(monkeypatch, tmp_path):
    # The shell crosses its quota and exits, leaving a writer behind that eats the drive while the final scan runs.
    monkeypatch.setattr(disk_watch, "FREE_POLL_SECONDS", 60)     # no polls during the command itself
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 950 * MB), chunks=20, pace=0)
    docker = sandbox.run_cmd

    async def then_poll_fast(args, **kw):
        result = await docker(args, **kw)
        if args[1] == "exec":
            monkeypatch.setattr(disk_watch, "FREE_POLL_SECONDS", 0.005)
        return result
    monkeypatch.setattr(sandbox, "run_cmd", then_poll_fast)
    measure = disk_watch.dir_size
    scans = []

    def slow(root):
        scans.append(root)
        if len(scans) > 1:
            fake.other = 200 * MB   # the background writer
            time.sleep(1.5)
        return measure(root)
    monkeypatch.setattr(disk_watch, "dir_size", slow)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="data drive"):
        asyncio.run(box.exec("make & exit"))


def test_free_space_is_checked_after_a_quick_final_scan(monkeypatch, tmp_path):
    # The scan itself finds the workspace under its quota, but a writer left behind ate the drive while it ran.
    monkeypatch.setattr(disk_watch, "FREE_POLL_SECONDS", 60)
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(50 * MB, 950 * MB), chunks=20, pace=0.005)
    measure = disk_watch.dir_size
    scans = []

    def writer_runs_during_scan(root):
        scans.append(root)
        if len(scans) > 1:
            fake.other = 200 * MB
        return measure(root)
    monkeypatch.setattr(disk_watch, "dir_size", writer_runs_during_scan)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="data drive"):
        asyncio.run(box.exec("make & exit"))


def test_exec_still_starting_cannot_land_in_the_reset_container(monkeypatch, tmp_path):
    # Another session trips the free-space floor while this exec is still starting. Were its client left alive
    # through the reset, the command would start in a fresh container with nothing watching it.
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(500 * MB, 950 * MB))
    restarts = []
    docker = sandbox.run_cmd

    async def slow_exec(args, **kw):
        if args[1] in ("rm", "kill"):
            restarts.append(args[1])
        if args[1] != "exec":
            return await docker(args, **kw)
        fake.other = 200 * MB           # the other session
        try:
            await asyncio.sleep(0.3)    # exec startup
            started = len(restarts)
            for _ in range(50):
                if len(restarts) != started:
                    return 137, "", ""
                (tmp_path / f"blob{fake.written}").write_bytes(b"\0" * MB)
                fake.written += 1
                await asyncio.sleep(0.001)
            return 0, "built", ""
        finally:
            kw["finished"].set()        # the cancelled client is gone
    monkeypatch.setattr(sandbox, "run_cmd", slow_exec)
    with pytest.raises(disk_watch.DiskLimitExceeded, match="data drive"):
        asyncio.run(box.exec("make"))
    assert restarts == ["rm"] and fake.written == 0


def test_watched_exec_drains_its_client_on_cancel(monkeypatch, tmp_path):
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(500 * MB, 100 * MB), chunks=1)
    asyncio.run(box.exec("true"))
    assert fake.drain > 0


def _execs_into(fake, cid: str) -> list[list[str]]:
    return [c for c in fake.calls if c[1] == "exec" and c[c.index("-w") + 2] == cid]


def test_an_exec_client_outliving_the_drain_cannot_run_in_the_next_container(monkeypatch, tmp_path):
    """The watchdog's drain ends while the old exec client is still alive; the container is removed and the next
    command (a network command, so the new container gets a proxy network) creates a new one. When the old client
    finally sends its exec, it names the removed container's ID: Docker refuses it, and nothing runs in the new
    container but the new command."""
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200, stuck=True)
    old = fake.current()
    old_name = fake.containers[old]["name"]
    with pytest.raises(disk_watch.DiskLimitExceeded):
        asyncio.run(box.exec("make huge"))
    late = _execs_into(fake, old)[0]
    assert old not in fake.containers
    fake.chunks = 0
    assert asyncio.run(box.exec("pip download six", network=True))[0] == 0
    new = fake.current()
    assert new != old and fake.containers[new]["name"] != old_name
    assert fake.execs[-1]["container"] == new and fake.execs[-1]["networks"] == {
        "harness-sandbox", "harness-sandbox-egress-s1"}
    code, _, err = asyncio.run(fake.answer(late))    # the old client acts only now
    assert code != 0 and f"No such container: {old}" in err
    assert [e["command"] for e in fake.execs if e["container"] == new] == ["pip download six"]
    assert fake.by_name == []


def test_the_kill_fallback_never_lets_the_old_container_run_again(monkeypatch, tmp_path):
    """The removal fails and the watchdog kills the container instead. The next command removes that container by
    ID before anything else and creates a new one (with the project setup again); it never starts the old one."""
    box, fake, events = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200,
                             fail=("rm",))
    box.setup = "pip install -e ."
    old = fake.current()
    with pytest.raises(disk_watch.DiskLimitExceeded, match="was stopped because"):
        asyncio.run(box.exec("make huge"))
    assert fake.containers[old]["state"] == "exited" and events[0][1]["stopped"]
    fake.fail, fake.chunks = (), 0
    _, out = asyncio.run(box.exec("true"))
    assert ["docker", "start", old] not in fake.calls and old not in fake.containers
    assert fake.verbs().index("rm", fake.verbs().index("kill")) < fake.verbs().index("create")
    new = fake.current()
    assert new != old and "environment recreated" in out and "setup command was re-run" in out
    assert [e["command"] for e in fake.execs if e["container"] == new] == ["pip install -e .", "true"]


def test_a_killed_container_that_still_cannot_be_removed_runs_nothing(monkeypatch, tmp_path):
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200, fail=("rm",))
    old = fake.current()
    with pytest.raises(disk_watch.DiskLimitExceeded):
        asyncio.run(box.exec("make huge"))
    calls = len(fake.calls)
    with pytest.raises(sandbox.SandboxUnavailable, match="could not remove"):
        asyncio.run(box.exec("true"))
    assert [c[1] for c in fake.calls[calls:]] == ["rm", "kill"]   # by its ID, and nothing else
    assert fake.containers[old]["state"] == "exited" and len(fake.containers) == 2   # the proxy and the old one


def test_a_cancelled_exec_client_not_seen_to_end_gets_its_container_replaced(monkeypatch, tmp_path):
    """Without the watchdog too: a cancelled command whose client is not seen to end leaves its container marked,
    and the next command removes it by ID and creates a new one before running anything."""
    box, fake, _ = make(monkeypatch, tmp_path, None, stuck=True)
    old = fake.current()
    hang = asyncio.Event()

    async def held(args):
        await hang.wait()
        return 0, "late", ""
    fake.hook = lambda args: held(args) if args[1] == "exec" and "sleep" in args[-1] else None

    async def go():
        task = asyncio.create_task(box.exec("sleep 100"))
        while not _execs_into(fake, old):
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await box.exec("true")
    assert asyncio.run(go())[0] == 0
    assert old not in fake.containers and fake.current() != old
    assert fake.verbs().index("rm") < fake.verbs().index("create")


def test_a_cancelled_exec_client_seen_to_end_keeps_its_container(monkeypatch, tmp_path):
    box, fake, _ = make(monkeypatch, tmp_path, None)
    old = fake.current()
    hang = asyncio.Event()

    async def held(args):
        await hang.wait()
        return 0, "late", ""
    fake.hook = lambda args: held(args) if args[1] == "exec" and "sleep" in args[-1] else None

    async def go():
        task = asyncio.create_task(box.exec("sleep 100"))
        while not _execs_into(fake, old):
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await box.exec("true")
    assert asyncio.run(go())[0] == 0
    assert fake.current() == old and "rm" not in fake.verbs()


def test_a_killed_container_is_never_used_by_a_restarted_daemon(monkeypatch, tmp_path):
    """The removal fails, the watchdog kills the container, and the daemon restarts before the next command. The new
    process removes that container by its ID and creates a new one under a new name, with the project setup; it
    never starts or execs in the old one."""
    box, fake, _ = make(monkeypatch, tmp_path, disk_watch.DiskLimits(10 * MB, 100 * MB), chunks=200, fail=("rm",))
    box.setup = "pip install -e ."
    old = fake.current()
    old_name = fake.containers[old]["name"]
    with pytest.raises(disk_watch.DiskLimitExceeded, match="was stopped because"):
        asyncio.run(box.exec("make huge"))
    assert fake.containers[old]["state"] == "exited"
    fake.fail, fake.chunks = (), 0
    calls = len(fake.calls)
    _, out = asyncio.run(restarted_daemon(box).exec("true"))
    later = fake.calls[calls:]
    assert old not in fake.containers and ["docker", "rm", "-f", old] in later
    assert not [c for c in later if c[1] in ("start", "exec") and old in c]
    new = fake.current()
    assert fake.containers[new]["name"] != old_name and "environment recreated" in out
    assert [e["command"] for e in fake.execs if e["container"] == new] == ["pip install -e .", "true"]


def test_a_container_with_an_exec_client_not_seen_to_end_is_never_used_by_a_restarted_daemon(monkeypatch, tmp_path):
    """A cancelled command's client is not seen to end, and the daemon restarts: the new process removes that
    running container by its ID before running anything, so a late call naming it reaches nothing."""
    box, fake, _ = make(monkeypatch, tmp_path, None, stuck=True)
    old = fake.current()
    hang = asyncio.Event()

    async def held(args):
        await hang.wait()
        return 0, "late", ""
    fake.hook = lambda args: held(args) if args[1] == "exec" and "sleep" in args[-1] else None

    async def go():
        task = asyncio.create_task(box.exec("sleep 100"))
        while not _execs_into(fake, old):
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    late = _execs_into(fake, old)[0]
    fake.hook = None
    assert asyncio.run(restarted_daemon(box).exec("true"))[0] == 0
    assert old not in fake.containers and fake.current() != old
    assert [e["command"] for e in fake.execs if e["container"] == old] == []
    code, _, err = asyncio.run(fake.answer(late))
    assert code != 0 and f"No such container: {old}" in err
