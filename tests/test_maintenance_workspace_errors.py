"""A workspace the cleanup can't remove is kept and reported, never aborting the sweep (#1066).

The sandbox runs as root, so a session's `run_shell` can leave root-owned files in its bind-mounted workspace that the
daemon user can't unlink. One such workspace used to abort every hourly cleanup. All paths here are synthetic, under
`tmp_path`; `docker` is a fake that records its arguments or a missing command, never the real one, and nothing
needs root. The hand-back only runs on Linux hosts, but `_daemon_ids` is faked here, so these tests run on every OS.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from harness import maintenance as maintenance_mod
from harness.sandbox import install_identity
from harness import storage
from harness.llm import Completion
from harness.manager import Manager

from test_app_stores import _session
from test_daemon import Script, make_cfg

OLD = time.time() - 30 * 86400


def _manager(tmp_path: Path, monkeypatch) -> Manager:
    async def no_docker(args, timeout=60, input_=None):
        return 0, "", ""
    monkeypatch.setattr(maintenance_mod, "run_cmd", no_docker)   # the container sweep finds no containers
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    return m


def _expired(m: Manager, sid: str, workspace: Path | None = None, **extra) -> Path:
    """A finished session past retention, with a workspace (its row may point elsewhere) and one checkpoint."""
    ws = m.cfg.workspaces_dir / sid
    (ws / "out").mkdir(parents=True)
    (ws / "out" / "result.txt").write_text("x")
    m.db.sessions.insert_session(_session(sid, workspace=str(workspace or ws), created_at=OLD, updated_at=OLD,
                                                **extra))
    m.db.sessions.add_checkpoint(sid, 1, "a" * 40, "b" * 40, "main")
    (storage.checkpoints_dir(m.cfg, "owner") / sid).mkdir(parents=True)
    return ws


def _orphan(m: Manager, name: str) -> Path:
    path = m.cfg.workspaces_dir / name
    (path / "out").mkdir(parents=True)
    old = time.time() - 7200
    os.utime(path, (old, old))
    return path


def _refuse(monkeypatch, refused: set[str]) -> list[Path]:
    """remove_tree raises PermissionError for the named directories, as it does on a root-owned file."""
    real = maintenance_mod.remove_tree
    calls: list[Path] = []

    def remove_tree(path):
        calls.append(Path(path))
        if Path(path).name in refused:
            raise PermissionError(13, "Permission denied", str(Path(path) / "out"))
        real(path)
    monkeypatch.setattr(maintenance_mod, "remove_tree", remove_tree)
    return calls


def _cleanup(m: Manager) -> tuple[dict, dict]:
    full: dict = {}
    real_workspaces = m.maintenance._workspaces

    def capture(now, report):
        full.update(report=report)
        real_workspaces(now, report)
    m.maintenance._workspaces = capture
    counts = asyncio.run(m.maintenance.cleanup())
    return counts, full["report"]


def test_an_undeletable_workspace_is_kept_and_the_sweep_goes_on(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        bad, good = _expired(m, "aaa-bad"), _expired(m, "zzz-good")   # the failing one sorts first
        _refuse(monkeypatch, {"aaa-bad"})
        counts, report = _cleanup(m)                                  # returns normally

        assert report["workspaces_removed"] == ["zzz-good"] and not good.exists()
        (kept,) = report["kept"]
        assert kept["session"] == "aaa-bad"
        assert "PermissionError" in kept["reason"] and "Permission denied" in kept["reason"]
        assert counts["kept"] == 1 and counts["workspaces_removed"] == 1
        assert m.maintenance.last_report == counts                    # the report still lands
        row = m.db.sessions.get_session("aaa-bad")
        assert row["workspace_removed"] == 0 and bad.exists()
        assert [c["turn"] for c in m.db.sessions.checkpoints("aaa-bad", hidden=None)] == [1]
        assert (storage.checkpoints_dir(m.cfg, "owner") / "aaa-bad").is_dir()
        assert m.db.sessions.get_session("zzz-good")["workspace_removed"] == 1
        assert not m.db.sessions.checkpoints("zzz-good", hidden=None)
    finally:
        m.db.close()


def test_an_undeletable_orphan_is_kept_and_the_sweep_goes_on(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        bad, good = _orphan(m, "aaa-orphan"), _orphan(m, "zzz-orphan")
        _refuse(monkeypatch, {"aaa-orphan"})
        _, report = _cleanup(m)

        assert report["orphans_removed"] == ["zzz-orphan"] and not good.exists()
        (kept,) = report["kept"]
        assert kept["session"] == "aaa-orphan" and "PermissionError" in kept["reason"] and bad.exists()
    finally:
        m.db.close()


def test_a_workspace_outside_the_account_root_is_reported_kept(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        outside = tmp_path / "elsewhere" / "escape1"
        outside.mkdir(parents=True)
        ws = _expired(m, "escape1", workspace=outside)
        _, report = _cleanup(m)

        assert report["workspaces_removed"] == []
        assert report["kept"] == [{"session": "escape1", "reason": "workspace path escapes the account root"}]
        assert outside.exists() and ws.exists() and m.db.sessions.get_session("escape1")["workspace_removed"] == 0
    finally:
        m.db.close()


# The hand-back: a fake `docker` records each command line it was given.
class FakeDocker:
    def __init__(self, exit_code: int = 0, missing: bool = False, hang: bool = False):
        self.exit_code, self.missing, self.hang = exit_code, missing, hang
        self.calls: list[str] = []
        self.on_rm = None   # () -> None, called when the helper is removed
        self.on_run = None  # () -> None, called while the helper container runs

    def __call__(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        if self.missing:
            raise FileNotFoundError(2, "No such file or directory", "docker")
        self.calls.append(" ".join(args))
        if args[:2] == ["rm", "-f"]:
            if self.on_rm:
                self.on_rm()
            return subprocess.CompletedProcess(["docker", *args], 0, args[2], "")
        if self.on_run:
            self.on_run()
        if self.hang:   # subprocess.run killed the docker CLI; the container itself runs on in the daemon
            raise subprocess.TimeoutExpired(["docker", *args], timeout)
        return subprocess.CompletedProcess(["docker", *args], self.exit_code, "", "fake docker failed")

    def helper(self) -> str:
        """The name the hand-back gave its container."""
        (run,) = [c for c in self.calls if c.startswith("run ")]
        return re.search(r"--name (\S+)", run).group(1)


def _fake_docker(monkeypatch, **kwargs) -> FakeDocker:
    fake = FakeDocker(**kwargs)
    monkeypatch.setattr(maintenance_mod, "_docker", fake)
    return fake


def _no_docker_executable(monkeypatch) -> list[list[str]]:
    """Every process start of `docker` fails as it does when no docker executable is installed, on every OS (an empty
    PATH doesn't hide it on Windows, which also searches its system folders). Nothing reaches a real docker; the
    returned list records each docker command line that was attempted."""
    real = subprocess.Popen
    spawned: list[list[str]] = []

    class NoDocker(real):  # type: ignore[misc, valid-type]
        def __init__(self, args, *a, **kw):
            argv = [str(x) for x in args] if isinstance(args, (list, tuple)) else [str(args)]
            if Path(argv[0]).stem.lower() == "docker":
                spawned.append(argv)
                raise FileNotFoundError(2, "No such file or directory", argv[0])
            super().__init__(args, *a, **kw)
    monkeypatch.setattr(subprocess, "Popen", NoDocker)
    return spawned


def _link_dir(link: Path, target: Path) -> None:
    if os.name == "nt":  # a junction needs no Developer Mode or symlink privilege
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def _foreign(monkeypatch) -> tuple[int, int]:
    """Make every file look owned by someone else: the daemon pretends to be another uid."""
    ids = (os.getuid() + 1, os.getgid() + 1) if hasattr(os, "getuid") else (1001, 1001)
    monkeypatch.setattr(maintenance_mod, "_daemon_ids", lambda: ids)
    return ids


def test_a_foreign_owned_workspace_is_handed_back_then_removed(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "rooty")
        uid, gid = _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        state = {"handed_back": False}
        real = maintenance_mod.remove_tree
        calls: list[Path] = []

        def remove_tree(path):
            calls.append(Path(path))
            if Path(path) == ws and not state["handed_back"]:
                state["handed_back"] = bool(docker_.calls)   # refuses until docker has run
                if not state["handed_back"]:
                    raise PermissionError(13, "Permission denied", str(ws / "out"))
            real(path)
        monkeypatch.setattr(maintenance_mod, "remove_tree", remove_tree)
        _, report = _cleanup(m)

        name = docker_.helper()
        assert re.fullmatch(r"harness-handback-[0-9a-f]{32}", name)
        sb = m.cfg.sandbox
        assert docker_.calls == [
            f"run --rm --name {name} --label agent-harness.handback=1 --label agent-harness.session={name} "
            f"--label agent-harness.install={install_identity(m.cfg.data_dir)} --network none --memory {sb.memory} "
            f"--cpus {sb.cpus} --pids-limit {sb.pids} --mount type=bind,source={ws.resolve()},target=/w {sb.image} "
            f"chown -R {uid}:{gid} /w",
            f"rm -f {name}"]                              # a no-op once --rm removed it; bounded either way
        assert calls.count(ws) == 2                       # the first try, then exactly one retry
        assert report["workspaces_removed"] == ["rooty"] and report["kept"] == [] and not ws.exists()
        assert m.db.sessions.get_session("rooty")["workspace_removed"] == 1
    finally:
        m.db.close()


@pytest.mark.parametrize("docker", ["fails", "missing"])
def test_a_failed_or_missing_docker_keeps_the_workspace(tmp_path, monkeypatch, docker):
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "rooty")
        _foreign(monkeypatch)
        if docker == "fails":
            docker_ = _fake_docker(monkeypatch, exit_code=1)
        else:  # the real `_docker`, with no docker executable to start
            spawned = _no_docker_executable(monkeypatch)
            docker_ = None
        calls = _refuse(monkeypatch, {"rooty"})
        _, report = _cleanup(m)

        (kept,) = report["kept"]
        assert kept["session"] == "rooty" and "hand" in kept["reason"]
        if docker_ is not None:
            assert len([c for c in docker_.calls if c.startswith("run ")]) == 1 and "fake docker failed" in kept["reason"]
        else:
            assert "FileNotFoundError" in kept["reason"] and spawned and all(a[0] == "docker" for a in spawned)
        assert calls.count(ws) == 1                       # no retry after a failed hand-back
        assert ws.exists() and m.db.sessions.get_session("rooty")["workspace_removed"] == 0
        assert m.db.sessions.checkpoints("rooty", hidden=None)
    finally:
        m.db.close()


def test_a_path_outside_the_workspace_root_never_reaches_docker(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        outside = tmp_path / "elsewhere" / "victim"
        (outside / "out").mkdir(parents=True)
        root = m.cfg.workspaces_dir
        root.mkdir(parents=True, exist_ok=True)
        _refuse(monkeypatch, {"victim", "link"})
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(outside, root)
        link = root / "link"
        _link_dir(link, outside)
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(link, root)
        assert docker_.calls == [] and outside.exists()
    finally:
        m.db.close()


def test_a_tree_the_daemon_owns_is_not_handed_back(tmp_path, monkeypatch):
    """A PermissionError on files the daemon already owns is not the sandbox's doing: docker is not run."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "mine")
        docker_ = _fake_docker(monkeypatch)
        _refuse(monkeypatch, {"mine"})
        _, report = _cleanup(m)
        assert docker_.calls == [] and report["kept"][0]["session"] == "mine" and ws.exists()
    finally:
        m.db.close()


def test_windows_and_macos_hosts_never_hand_back(monkeypatch):
    monkeypatch.setattr(maintenance_mod.sys, "platform", "darwin")
    assert maintenance_mod._daemon_ids() is None
    monkeypatch.setattr(maintenance_mod.sys, "platform", "win32")
    assert maintenance_mod._daemon_ids() is None
    monkeypatch.setattr(maintenance_mod.sys, "platform", "linux")
    assert maintenance_mod._daemon_ids() == ((os.getuid(), os.getgid()) if hasattr(os, "getuid") else None)


def test_a_linked_workspace_root_never_reaches_docker(tmp_path, monkeypatch):
    """A member's `workspaces` folder that is a link elsewhere is no root to hand back under."""
    m = _manager(tmp_path, monkeypatch)
    try:
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        real_root = tmp_path / "elsewhere"
        (real_root / "orphan" / "out").mkdir(parents=True)
        linked = tmp_path / "linked-workspaces"
        _link_dir(linked, real_root)
        _refuse(monkeypatch, {"orphan"})
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(linked / "orphan", linked)
        assert docker_.calls == [] and (real_root / "orphan").exists()
    finally:
        m.db.close()


def test_remove_workspace_without_hand_back_raises_and_marks_nothing(tmp_path, monkeypatch):
    """Deleting a chat runs on the event loop, so it never starts the hand-back's container: the error propagates as
    before, and the session is left for the scheduled cleanup."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "chat1")
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        _refuse(monkeypatch, {"chat1"})
        with pytest.raises(PermissionError):
            m.maintenance.remove_workspace("chat1", hand_back=False)
        assert docker_.calls == [] and ws.exists()
        assert m.db.sessions.get_session("chat1")["workspace_removed"] == 0
        assert m.db.sessions.checkpoints("chat1", hidden=None)
    finally:
        m.db.close()


def test_a_timed_out_hand_back_removes_its_helper_before_keeping_the_workspace(tmp_path, monkeypatch):
    """A timeout kills only the docker CLI: the container would chown on, unlabelled and unlimited, after the cleanup
    reported the workspace kept. The hand-back removes exactly its own helper first."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "slow")
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch, hang=True)
        calls = _refuse(monkeypatch, {"slow"})
        seen: dict = {}
        real_workspaces = m.maintenance._workspaces

        def capture(now, report):
            docker_.on_rm = lambda: seen.setdefault("kept_at_rm", list(report["kept"]))
            real_workspaces(now, report)
        m.maintenance._workspaces = capture
        asyncio.run(m.maintenance.cleanup())

        name = docker_.helper()
        assert docker_.calls[1:] == [f"rm -f {name}"]     # exactly that helper, nothing else
        assert seen["kept_at_rm"] == []                   # removed before the workspace was reported kept
        assert calls.count(ws) == 1 and ws.exists()       # no retry after a failed hand-back
        assert m.db.sessions.get_session("slow")["workspace_removed"] == 0
        assert [c["turn"] for c in m.db.sessions.checkpoints("slow", hidden=None)] == [1]
        assert m.maintenance.last_report["kept"] == 1
    finally:
        m.db.close()


def test_the_container_sweep_reclaims_a_helper_left_running(tmp_path, monkeypatch):
    """The backstop when `docker rm -f` fails as well: the helper carries this install's label and a session label
    that names no session, so the next sweep's container pass removes it even while it still runs."""
    m = _manager(tmp_path, monkeypatch)
    try:
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch, hang=True)
        ws = _expired(m, "slow")
        _refuse(monkeypatch, {"slow"})
        with pytest.raises(PermissionError):
            m.maintenance._remove_contained(ws, m.cfg.workspaces_dir)
        name = docker_.helper()
        run = next(c for c in docker_.calls if c.startswith("run "))
        labels = ",".join(re.findall(r"--label (\S+)", run))
        assert f"agent-harness.session={name}" in labels.split(",")
        assert f"agent-harness.install={install_identity(m.cfg.data_dir)}" in labels.split(",")

        removed: list[list[str]] = []
        helper_id = "f" * 64

        async def fake_run_cmd(args, timeout=60, input_=None):
            if args[:3] == ["docker", "ps", "-a"]:
                return 0, json.dumps({"ID": helper_id, "Names": name, "State": "running", "Labels": labels}) + "\n", ""
            if args[1:3] == ["network", "inspect"]:
                return 1, "[]", f"Error response from daemon: network {args[-1]} not found"
            removed.append(args)
            return 0, "", ""
        monkeypatch.setattr(maintenance_mod, "run_cmd", fake_run_cmd)
        monkeypatch.setattr("harness.sandbox.run_cmd", fake_run_cmd)   # the proxy-network cleanup
        report: dict = {"containers_removed": []}
        asyncio.run(m.maintenance._containers(time.time(), report))
        assert ["docker", "rm", "-f", helper_id] in removed and report["containers_removed"] == [name]
    finally:
        m.db.close()


def test_numeric_sandbox_limits_reach_docker_as_strings(tmp_path, monkeypatch):
    """YAML keeps an unquoted `cpus: 1.5` or `memory: 2` numeric. subprocess refuses a non-string argument with a
    TypeError, which no OSError handler catches, so every argument the hand-back passes must be a string."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "numeric")
        _foreign(monkeypatch)
        m.cfg.sandbox.cpus, m.cfg.sandbox.memory, m.cfg.sandbox.pids = 1.5, 2, 64  # type: ignore[assignment]
        argvs: list[list] = []

        def strict_docker(args, timeout):
            argvs.append(list(args))
            bad = [a for a in args if not isinstance(a, str)]
            if bad:
                raise TypeError(f"expected str, bytes or os.PathLike object, not {type(bad[0]).__name__}")
            return subprocess.CompletedProcess(["docker", *args], 1, "", "fake docker failed")
        monkeypatch.setattr(maintenance_mod, "_docker", strict_docker)
        _refuse(monkeypatch, {"numeric"})
        _, report = _cleanup(m)

        run = next(a for a in argvs if a[0] == "run")
        assert run[run.index("--cpus") + 1] == "1.5" and run[run.index("--memory") + 1] == "2"
        assert run[run.index("--pids-limit") + 1] == "64"
        assert report["kept"][0]["session"] == "numeric" and "fake docker failed" in report["kept"][0]["reason"]
        assert ws.exists()
    finally:
        m.db.close()


def test_a_refused_checkpoint_tree_never_reaches_docker(tmp_path, monkeypatch):
    """Checkpoints are host-side and never mounted into a sandbox, so their folder is no workspace to hand back: a
    PermissionError there keeps the session (flag and rows) without calling docker."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "ckpt")
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        ckpt = storage.checkpoints_dir(m.cfg, "owner") / "ckpt"
        real = maintenance_mod.remove_tree

        def remove_tree(path):
            if Path(path) == ckpt:
                raise PermissionError(13, "Permission denied", str(ckpt))
            real(path)
        monkeypatch.setattr(maintenance_mod, "remove_tree", remove_tree)
        _, report = _cleanup(m)

        assert docker_.calls == []
        assert not ws.exists() and ckpt.exists()
        assert report["kept"][0]["session"] == "ckpt" and "PermissionError" in report["kept"][0]["reason"]
        assert m.db.sessions.get_session("ckpt")["workspace_removed"] == 0
        assert [c["turn"] for c in m.db.sessions.checkpoints("ckpt", hidden=None)] == [1]
    finally:
        m.db.close()


# The cleanup claim (r7): the sweep holds the session, as a rewind or fork does, from its fresh eligibility check
# until the removed flag is written, so nothing resumes or rewrites the workspace between the decision and the rm.
def _foreign_then_removable(monkeypatch, ws: Path, docker_: FakeDocker) -> list[Path]:
    """remove_tree refuses `ws` until docker has run (the hand-back), then removes it."""
    real = maintenance_mod.remove_tree
    calls: list[Path] = []

    def remove_tree(path):
        calls.append(Path(path))
        if Path(path) == ws and not docker_.calls:
            raise PermissionError(13, "Permission denied", str(ws / "out"))
        real(path)
    monkeypatch.setattr(maintenance_mod, "remove_tree", remove_tree)
    return calls


def _sweep_running(m: Manager, docker_: FakeDocker, action) -> tuple[dict, dict]:
    """Run the cleanup; while its helper container runs, run `action()` on the event loop and record the outcome."""
    outcome: dict = {}

    async def sweep():
        loop = asyncio.get_running_loop()

        def on_run():
            future = asyncio.run_coroutine_threadsafe(action(), loop)
            try:
                outcome["result"] = future.result(timeout=30)
            except Exception as e:  # noqa: BLE001 - the test inspects whatever the action raised
                outcome["error"] = e
            outcome["held"] = dict(m.operations)
        docker_.on_run = on_run
        return await m.maintenance.cleanup()
    full: dict = {}
    real_workspaces = m.maintenance._workspaces

    def capture(now, report):
        full.update(report=report)
        real_workspaces(now, report)
    m.maintenance._workspaces = capture
    asyncio.run(sweep())
    return outcome, full["report"]


async def _claim_rewind(m: Manager, sid: str):
    async with m._exclusive(sid, "rewind", "busy"):
        return "claimed"


async def _delete_chat(m: Manager, sid: str):
    return m.delete_chat(sid)


@pytest.mark.parametrize("action", ["send", "rewind", "delete_chat", "compare_drop"])
def test_nothing_resumes_or_rewinds_a_session_during_its_hand_back(tmp_path, monkeypatch, action):
    """Every way into an idle session's workspace refuses while the cleanup holds it: a message, a rewind (fork and
    review take the same claim), deleting a chat, and a compare group dropping a member it never checked out."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "held", **({"kind": "chat"} if action == "delete_chat" else {}))
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        _foreign_then_removable(monkeypatch, ws, docker_)
        act = {"send": lambda: m.send("held", "carry on"), "rewind": lambda: _claim_rewind(m, "held"),
               "delete_chat": lambda: _delete_chat(m, "held"), "compare_drop": lambda: m._compare_drop("held")}[action]
        outcome, report = _sweep_running(m, docker_, act)

        error = outcome.get("error")
        assert error is not None and getattr(error, "status", None) == 409, outcome
        assert "workspace cleanup" in str(error)
        assert outcome["held"] == {"held": "cleanup"}
        assert report["workspaces_removed"] == ["held"] and not ws.exists()
        row = m.db.sessions.get_session("held")
        assert row["workspace_removed"] == 1 and row["status"] == "done"
        assert m.operations == {}                          # released once the flag is written
    finally:
        m.db.close()


def _stale_first_read(monkeypatch, m: Manager, sid: str, stale: dict, then=None) -> None:
    """The next read of `sid` returns `stale`, as if it happened before a concurrent write (`then()`, run just after
    it, is one); later reads are live."""
    sessions = m.db.sessions
    real = sessions.get_session
    state = {"served": False}

    def get_session(ref):
        if ref == sid and not state["served"]:
            state["served"] = True
            if then:
                then()
            return dict(stale)
        return real(ref)
    monkeypatch.setattr(sessions, "get_session", get_session)


@pytest.mark.parametrize("change", ["queued", "touched", "removed", "held"])
def test_the_claim_rechecks_eligibility_in_its_own_write(tmp_path, monkeypatch, change):
    """The sweep's first read may predate a send, a new message or another operation: the claim reads again."""
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "moved")
        stale = m.db.sessions.get_session("moved")
        if change == "queued":
            m.db.sessions.update_session("moved", status="queued")
        elif change == "touched":
            m.db.sessions.update_session("moved", updated_at=time.time())
        elif change == "removed":
            m.db.sessions.update_session("moved", workspace_removed=1)
        _stale_first_read(monkeypatch, m, "moved", stale)
        if change == "held":  # another operation claims after the sweep's first check, before the sweep's own claim
            real_expired, checks = m.maintenance._expired, []

            def expired_then_claimed(s, now, retention):
                answer = real_expired(s, now, retention)
                checks.append(answer)
                if len(checks) == 1:
                    m.operations["moved"] = "rewind"
                return answer
            m.maintenance._expired = expired_then_claimed
        _, report = _cleanup(m)

        assert report["workspaces_removed"] == [] and ws.exists()
        assert m.db.sessions.checkpoints("moved", hidden=None)
        assert m.operations == ({"moved": "rewind"} if change == "held" else {})
    finally:
        m.db.close()


@pytest.mark.parametrize("ending", ["removed", "kept", "timeout", "escape"])
def test_the_claim_is_released_however_the_removal_ends(tmp_path, monkeypatch, ending):
    m = _manager(tmp_path, monkeypatch)
    try:
        if ending == "escape":
            outside = tmp_path / "elsewhere" / "rel"
            outside.mkdir(parents=True)
            _expired(m, "rel", workspace=outside)
        else:
            _expired(m, "rel")
        if ending in ("kept", "timeout"):
            _foreign(monkeypatch)
            _fake_docker(monkeypatch, exit_code=1, hang=ending == "timeout")
            _refuse(monkeypatch, {"rel"})
        _, report = _cleanup(m)

        assert m.operations == {}
        assert (report["workspaces_removed"] == ["rel"]) == (ending == "removed")
    finally:
        m.db.close()


def test_a_send_that_read_the_session_before_its_cleanup_is_refused(tmp_path, monkeypatch):
    """A send that passed its first check before the cleanup claimed the session delivers after the claim is gone:
    its write sees the removed flag rather than restarting the session on a deleted workspace."""
    m = _manager(tmp_path, monkeypatch)
    try:
        _expired(m, "late")
        stale = m.db.sessions.get_session("late")
        _cleanup(m)
        assert m.db.sessions.get_session("late")["workspace_removed"] == 1
        _stale_first_read(monkeypatch, m, "late", stale)
        with pytest.raises(Exception) as e:
            asyncio.run(m.send("late", "carry on"))
        assert getattr(e.value, "status", None) == 409 and "cleaned up" in str(e.value)
        assert m.db.sessions.get_session("late")["status"] == "done"
    finally:
        m.db.close()


def test_a_rewind_claim_on_a_removed_workspace_is_refused(tmp_path, monkeypatch):
    """A rewind or fork that checked the workspace before a cleanup removed it rechecks in its claim."""
    m = _manager(tmp_path, monkeypatch)
    try:
        _expired(m, "gone")
        _cleanup(m)
        with pytest.raises(Exception) as e:
            asyncio.run(_claim_rewind(m, "gone"))
        assert getattr(e.value, "status", None) == 409 and "cleaned up" in str(e.value)
        assert m.operations == {}
    finally:
        m.db.close()


# r8: one pass that fails (a missing docker executable included) never aborts the others.
PASSES = ("containers", "workspaces", "remote workspaces")
FAILURES = {
    "missing-docker": lambda: FileNotFoundError(2, "No such file or directory", "docker"),
    "oserror": lambda: PermissionError(13, "Permission denied", "/x"),
    "typeerror": lambda: TypeError("expected str, bytes or os.PathLike object, not int"),
    "timeout": lambda: subprocess.TimeoutExpired(["docker", "ps"], 60),
}


@pytest.mark.parametrize("failure", list(FAILURES))
@pytest.mark.parametrize("failing", PASSES)
def test_a_failing_pass_is_reported_and_the_other_passes_run(tmp_path, monkeypatch, failing, failure):
    m = _manager(tmp_path, monkeypatch)
    try:
        ran: list[str] = []
        error = FAILURES[failure]()

        def pass_(name, is_async):
            if is_async:
                async def run(now, report):
                    ran.append(name)
                    if name == failing:
                        raise error
            else:
                def run(now, report):
                    ran.append(name)
                    if name == failing:
                        raise error
            return run
        m.maintenance._containers = pass_("containers", True)
        m.maintenance._workspaces = pass_("workspaces", False)
        m.maintenance._remote_workspaces = pass_("remote workspaces", True)
        counts = asyncio.run(m.maintenance.cleanup())          # returns normally

        assert ran == list(PASSES)                              # every later pass still ran
        (reported,) = counts["errors"]
        assert reported.startswith(f"{failing}: {type(error).__name__}")
        assert m.maintenance.last_report == counts and counts["kept"] == 0
    finally:
        m.db.close()


def test_a_missing_docker_executable_keeps_the_workspace_through_cleanup(tmp_path, monkeypatch):
    """End to end with the real `run_cmd` and `_docker` and no docker executable to start: the container pass fails and is
    reported, and the root-owned workspace still reaches `kept` with the hand-back's reason."""
    m = Manager(make_cfg(tmp_path), chat=Script([Completion(content="ok")]))
    try:
        assert m.cfg.fake_model is None                         # the container pass really runs `docker ps`
        ws = _expired(m, "nodocker")
        _foreign(monkeypatch)
        _refuse(monkeypatch, {"nodocker"})
        spawned = _no_docker_executable(monkeypatch)
        counts = asyncio.run(m.maintenance.cleanup())

        (reported,) = counts["errors"]
        assert reported.startswith("containers: FileNotFoundError")
        assert counts["kept"] == 1 and ws.exists()
        assert [a[:2] for a in spawned] == [["docker", "ps"], ["docker", "run"], ["docker", "rm"]]
        assert m.db.sessions.get_session("nodocker")["workspace_removed"] == 0
        assert [c["turn"] for c in m.db.sessions.checkpoints("nodocker", hidden=None)] == [1]
    finally:
        m.db.close()


def test_a_clean_sweep_reports_no_errors(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        _expired(m, "fine")
        counts = asyncio.run(m.maintenance.cleanup())
        assert counts["errors"] == [] and counts["workspaces_removed"] == 1
    finally:
        m.db.close()


# Security r3: a claim lasts until every thread it awaits has settled, even when the awaiter is cancelled.
def test_a_cancelled_compare_drop_keeps_its_claim_until_the_removal_settles(tmp_path, monkeypatch):
    """Cancelling the coroutine doesn't stop its removal thread: the claim (and the refusal of sends) must last
    until that thread is done, or a resumed session loses its workspace to the retry."""
    import threading
    from harness.manager import HarnessError
    m = _manager(tmp_path, monkeypatch)
    try:
        ws = _expired(m, "member")
        _foreign(monkeypatch)
        docker_ = _fake_docker(monkeypatch)
        _foreign_then_removable(monkeypatch, ws, docker_)
        entered, release = threading.Event(), threading.Event()

        def block():
            entered.set()
            assert release.wait(30)
        docker_.on_run = block

        async def refuse_review(*a, **kw):  # a member that was never checked out: review refuses it
            raise HarnessError(409, "no branch")
        monkeypatch.setattr(m, "review", refuse_review)
        seen: dict = {}

        async def scenario():
            task = asyncio.create_task(m._compare_drop("member"))
            while not entered.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.05)
            seen["held"] = dict(m.operations)
            try:
                await m.send("member", "carry on")
            except HarnessError as e:
                seen["send"] = e.status
            release.set()
            try:
                await task
            except asyncio.CancelledError:
                seen["cancelled"] = True
        asyncio.run(scenario())

        assert seen["held"] == {"member": "review"}      # still held while the removal thread runs
        assert seen["send"] == 409
        assert seen.get("cancelled") is True               # the cancel still reaches the caller, after the removal
        assert m.operations == {}
        row = m.db.sessions.get_session("member")
        assert row["workspace_removed"] == 1 and row["status"] == "done" and not ws.exists()
    finally:
        m.db.close()


def _bare_threads(src: str) -> tuple[set[str], list[str]]:
    """The methods of `Manager` (in `src`) that run while a session claim is held, and where one of them, or a
    claimed block itself, starts a thread other than through `_settled_thread`: with `to_thread`, with
    `run_in_executor` (whatever the pool) or by hand. Walks every method reachable from a claimed block, or from a
    method that enters a claim on an exit stack."""
    import ast
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Manager")
    methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    claims = {"_exclusive", "_erase_claim", "_held"}

    def self_calls(node) -> set[str]:
        return {c.func.attr for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and isinstance(c.func.value, ast.Name) and c.func.value.id == "self" and c.func.attr in methods}

    def stacks_a_claim(node) -> bool:
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "enter_async_context" and any(
                    isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute) and a.func.attr in claims
                    for a in node.args))
    roots: list[ast.AST] = []
    for fn in methods.values():
        for node in ast.walk(fn):
            if isinstance(node, (ast.With, ast.AsyncWith)) and any(
                    isinstance(i.context_expr, ast.Call) and isinstance(i.context_expr.func, ast.Attribute)
                    and i.context_expr.func.attr in claims for i in node.items):
                roots.extend(node.body)
            elif isinstance(node, (ast.With, ast.AsyncWith)) and any(      # the block of the exit stack itself
                    not isinstance(stmt, (ast.With, ast.AsyncWith)) and any(stacks_a_claim(c) for c in ast.walk(stmt))
                    for stmt in node.body):
                roots.extend(node.body)
    seen: set[str] = set()
    todo = [name for r in roots for name in self_calls(r)]
    while todo:
        name = todo.pop()
        if name in seen or name in claims:
            continue
        seen.add(name)
        todo.extend(self_calls(methods[name]))
    bare = set()
    for node in roots + [methods[n] for n in seen if n != "_settled_thread"]:
        for c in ast.walk(node):
            called = getattr(c.func, "attr", getattr(c.func, "id", "")) if isinstance(c, ast.Call) else ""
            if called in ("to_thread", "run_in_executor", "Thread"):
                bare.add(f"manager.py:{c.lineno}")
    return seen, sorted(bare)


def test_no_claimed_operation_awaits_a_bare_thread():
    """Class check: every thread a Manager method starts while a session claim is held goes through
    `_settled_thread`, so what follows a cancelled await (an undo, a release) never runs beside the thread. The claim
    itself waits for its threads on the loop's default pool however they were started, but not for a pool of its
    own or a thread started by hand (`tests/test_claim_settlement.py`), so a Manager method may use neither. Other
    modules are not read here."""
    import inspect
    from harness import manager as manager_mod
    seen, bare = _bare_threads(inspect.getsource(manager_mod))
    assert {"_review_local", "_erase_session", "_erase_app", "_rewind"} <= seen   # the walk reaches the claimed work
    assert bare == [], f"claimed awaits of a bare thread: {bare}"


@pytest.mark.parametrize("claimed", ["direct", "helper", "exit stack"])
@pytest.mark.parametrize("start,bare", [
    ("await asyncio.to_thread(work)", True),
    ("await to_thread(work)", True),
    ("await loop.run_in_executor(None, work)", True),
    ("await loop.run_in_executor(POOL, work)", True),
    ("threading.Thread(target=work).start()", True),
    ("Thread(target=work).start()", True),
    ("await self._settled_thread(work)", False),
])
def test_the_bare_thread_check_sees_each_way_to_start_one(claimed, start, bare):
    """Controls: these 21 cases are a self-test of the guard above, not of `harness`, and pass on the base too."""
    block = {"direct": f"async with self._exclusive(sid, 'review', ''):\n            {start}",
             "helper": "async with self._erase_claim(sid):\n            await self.helper()",
             "exit stack": "async with AsyncExitStack() as stack:\n"
                           "            await stack.enter_async_context(self._erase_claim(sid))\n"
                           f"            {start}"}[claimed]
    src = f"""class Manager:
    async def _settled_thread(self, fn):
        await asyncio.to_thread(fn)
    async def unclaimed(self):
        await asyncio.to_thread(print)
    async def helper(self):
        {start}
    async def operation(self, sid):
        {block}
"""
    assert len(_bare_threads(src)[1]) == int(bare)
