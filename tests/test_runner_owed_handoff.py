"""An installed Mac update replaces the running runner exactly once, whatever happens to its result.

The hand-over to the new version is owed from the moment the new files go in. The runner hands over as soon as the
Server has the update's result. When that never happens, it hands over once a later poll is accepted and the request is
not repeated. What is owed is on disk (runner/handoff-owed.json), so another process can go on with it, and the helper
that talks to launchd takes that file before it touches launchd, so only one of two helpers ever does.

The first test goes through every combination of what happens to the result, where the process ends, and a second
update. The others take one order each. No Mac, launchctl or real process: see tests/owed_handoff_mac.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
from email.message import Message

import pytest
from fastapi.testclient import TestClient

import old_mac_runner
from harness import updater
from harness.api import create_app
from harness_modules.runners import mac_client
from installer_support import BASH
from old_mac_runner import BeforeDelivery, OldRunner
from owed_handoff_mac import OWED, Killed, Mac
from test_module_runners import runner_manager
from test_version_compat import fake_download

WAITS = "waits for the Mac Runner to restart"


@pytest.fixture
def world(tmp_path, monkeypatch):
    m = runner_manager(tmp_path)
    app = create_app(m)
    with TestClient(app) as client:
        def make(**kwargs) -> Mac:
            return Mac(tmp_path, monkeypatch, client, m.hub, tmp_path / "runner.token", **kwargs)
        yield make
    m.db.close()


@pytest.fixture
def mac(world):
    return world()


def refuse_once(mac, then=lambda: None, seconds: float = 30):
    """The token is wrong when the first result is posted, and right again after `seconds`."""
    def refuse(_payload):
        mac.on_result = lambda payload: None
        mac.refuse_for(seconds, then)
    mac.on_result = refuse


def http_error(status: int):
    raise urllib.error.HTTPError("https://tower.example", status, "refused", Message(), None)


def lose_the_answer(mac):
    def lost(_payload):
        mac.after_result = lambda payload: None
        raise ConnectionResetError("the connection ended before the answer")
    mac.after_result = lost


def take_the_server_away(mac):
    """It can't be reached for five minutes, and then a new process answers."""
    back = mac.now + 300

    def away(_payload):
        if mac.now < back:
            raise ConnectionRefusedError("no Server")
        mac.on_result = lambda payload: None
    mac.on_result = away
    mac.at.append((back, mac.restart_server))


RESULTS = {
    "accepted": lambda mac: None,
    "accepted, answer lost": lose_the_answer,
    "refused, then repeated": refuse_once,
    "refused, then given up": lambda mac: refuse_once(mac, mac.give_up),
    "refused, then the Server restarts": lambda mac: refuse_once(mac, mac.restart_server),
    "the Server is away": take_the_server_away,
    "refused for good": lambda mac: setattr(mac, "on_result", lambda payload: http_error(422)),
}
ENDS = ["", "installing", "installed", "posting", "posted", "scheduled"]


def second_update(mac, kind: str) -> None:
    """Asked for, or run on the Mac, as soon as the first one's outcome is known to whoever asked for it."""
    def ask():
        if kind == "fails":
            fake_download(mac.monkeypatch, bad_hash=True)
        if kind == "on the Mac":
            mac.update_in_terminal()
        else:
            mac.ask()
    mac.when_first_is_over = ask


def never_ends_there(result: str, end: str, second: str) -> bool:
    """The process can't end at a point it never gets to: the Server never takes a result, or the update on the Mac
    comes first."""
    never_taken = result in ("refused, then given up", "refused, then the Server restarts", "refused for good")
    if end == "posted" and never_taken:
        return result == "refused for good" or second in ("", "on the Mac")
    return second == "on the Mac" and end in ("posted", "scheduled") and result not in ("accepted", "refused, then repeated")


@pytest.mark.parametrize("second", ["", "succeeds", "fails", "on the Mac"])
@pytest.mark.parametrize("end", ENDS, ids=[f"ends when {e}" if e else "does not end" for e in ENDS])
@pytest.mark.parametrize("result", RESULTS)
def test_every_order_ends_with_one_handover_to_what_is_installed(mac, result, end, second):
    mac.start()
    mac.ask()
    RESULTS[result](mac)
    mac.kill_at = end
    if second:
        second_update(mac, second)
    mac.run_until_quiet()
    assert bool(mac.kill_at) == never_ends_there(result, end, second), "the process did not end where it should"
    after_install = mac.events[max((i for i, e in enumerate(mac.events) if e == "installed"), default=0):]
    handoffs = [e for e in after_install if e in ("restarted", "reloaded")]
    assert len(handoffs) == 1, mac.events
    installs = mac.events.count("installed") + (end == "installing")
    assert len(mac.handoffs) <= installs, mac.events
    assert "reloaded" in mac.handoffs and mac.loaded == mac.plist.read_text(encoding="utf-8")
    assert not mac.owed.exists() and not mac.helpers
    assert WAITS not in mac.messages[-1]


@pytest.mark.parametrize("result", ["accepted", "accepted, answer lost", "refused, then repeated"])
def test_the_server_has_the_result_before_the_handover_while_it_still_wants_it(mac, result):
    mac.start()
    task = mac.ask()
    RESULTS[result](mac)
    mac.run(300)
    assert mac.outcome(task)["ok"] is True
    assert mac.events[:2] == ["installed", "delivered"]
    assert mac.handoffs == ["reloaded"]


def test_a_request_that_may_still_be_repeated_is_waited_for(mac):
    """The Server repeats a request 20 s after it handed it out. A poll accepted before that says nothing."""
    mac.start()
    task = mac.ask()
    mac.on_result = lambda payload: (setattr(mac, "on_result", lambda payload: None), http_error(404))
    mac.run(1)
    assert mac.handoffs == [] and not mac.helpers and not task.done()
    mac.run(300)
    assert mac.outcome(task)["ok"] is True
    assert mac.events == ["installed", "delivered", "reloaded"]


def test_an_owed_handover_waits_while_polls_are_refused_and_last_update_says_so(mac):
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=1000)
    mac.run(900)
    assert mac.handoffs == [] and mac.owed.is_file()
    shown = mac.runner.executor.info()["last_update"]
    assert shown["ok"] is True and WAITS in shown["message"]
    mac.run(300)
    assert mac.handoffs == ["reloaded"]
    first_accepted = next(m for m in mac.messages if m)
    assert WAITS in first_accepted      # the Server is told in the poll that ends the wait
    assert mac.messages[-1] == "Mac client updated"
    assert mac.hub.status()[0]["last_update"]["message"] == "Mac client updated"


def test_the_record_is_private_and_says_whether_the_definition_changed(mac):
    mac.start()
    mac.ask()
    refuse_once(mac, seconds=1000)
    mac.run(100)
    owed = json.loads(mac.owed.read_text(encoding="utf-8"))
    assert owed["plist_changed"] is True and owed["version"] == mac_client.package_manifest()["version"]
    written = [mac.owed, mac.base / "runner/last-update.json", mac.base / "runner/previous-plist"]
    assert all(p.is_file() for p in written)
    if os.name == "posix":
        assert [p.stat().st_mode & 0o777 for p in written] == [0o600] * 3


@pytest.mark.parametrize("end", ["installing", "installed"], ids=["before the files are in", "right after"])
def test_an_update_that_was_cut_off_is_never_called_finished(mac, end):
    """The process ends before the record could be written again after the install. The hand-over still comes, since
    some of the new files may be in, but nothing says that the new version is installed."""
    mac.start()
    mac.ask()
    mac.kill_at = end
    mac.run_until_quiet()
    old_files = (mac.base / "runner/app/old.txt").exists()
    assert old_files == (end == "installing")
    waiting = [m for m in mac.messages if WAITS in m]
    assert waiting and all("has not finished" in m and "is installed and waits" not in m for m in waiting)
    assert mac.handoffs == ["reloaded"] and not mac.owed.exists()
    last = mac.last_update()
    assert last["ok"] is False and "has not finished; update again" in last["message"]
    assert mac.messages[-1] == last["message"]


def test_the_record_says_that_the_update_is_finished_only_after_the_install(mac, monkeypatch):
    install, seen = updater._install_targets, []

    def installing(*args):
        seen.append(mac.runner.executor.info()["last_update"])
        install(*args)
        seen.append(mac.runner.executor.info()["last_update"])
    monkeypatch.setattr(updater, "_install_targets", installing)
    mac.start()
    mac.ask()
    refuse_once(mac, seconds=1000)
    mac.run(1)
    assert [s["ok"] for s in seen] == [False, False] and all("has not finished" in s["message"] for s in seen)
    shown = mac.runner.executor.info()["last_update"]
    assert shown["ok"] is True and "is installed and waits" in shown["message"]


def test_an_unchanged_definition_is_only_restarted(mac):
    mac.plist.write_text(mac.new_plist, encoding="utf-8")
    mac.loaded = mac.new_plist
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up)
    mac.run(600)
    assert mac.handoffs == ["restarted"]


def test_nothing_is_installed_that_is_not_remembered(mac, monkeypatch):
    """The record can't be written: the update fails, and the old files stay."""
    write = updater.write_atomic

    def full(path, text, **kwargs):
        if path.name == OWED:
            raise OSError("no space left on device")
        write(path, text, **kwargs)
    monkeypatch.setattr(updater, "write_atomic", full)
    mac.start()
    task = mac.ask()
    mac.run(200)
    assert "no space left" in mac.outcome(task)
    assert (mac.base / "runner/app/old.txt").read_text() == "old runner"
    assert mac.plist.read_text() == "old plist"
    assert mac.handoffs == [] and not mac.owed.exists()


def test_a_failed_second_update_leaves_the_first_one_owed(mac):
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=10)
    mac.run(1)
    before = mac.owed.read_bytes()
    fake_download(mac.monkeypatch, bad_hash=True)
    with pytest.raises(RuntimeError, match="SHA-256"):
        updater.apply_update("https://tower.example", mac.base, restart=False, home=mac.home)
    assert mac.owed.read_bytes() == before
    shown = mac.runner.executor.info()["last_update"]
    assert shown["ok"] is False and "SHA-256" in shown["message"] and WAITS in shown["message"]
    mac.run(300)
    assert mac.handoffs == ["reloaded"] and mac.last_update()["message"] == "Mac client updated"


@pytest.mark.parametrize("restart", [False, True], ids=["by the runner", "on the Mac"])
def test_a_second_update_that_fails_while_it_installs_puts_the_record_back(mac, monkeypatch, restart):
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=10)
    mac.run(1)
    before = mac.owed.read_bytes()

    def broken(*_args):
        raise OSError("the disk failed")
    monkeypatch.setattr(updater, "_install_targets", broken)
    with pytest.raises(RuntimeError, match="the disk failed"):
        updater.apply_update("https://tower.example", mac.base, restart=restart, home=mac.home)
    assert mac.owed.read_bytes() == before
    assert (mac.base / "runner/previous-plist").read_text() == "old plist"


@pytest.mark.parametrize("changed", [False, True], ids=["definition unchanged", "definition changed"])
def test_an_update_on_the_mac_that_launchd_does_not_load_leaves_the_first_one_owed(mac, changed):
    """Neither the new version nor the restored one gets loaded, and the old process runs on. The first update's files
    are back, so its hand-over is still owed, and the runner does it by itself."""
    if not changed:
        mac.plist.write_text(mac.new_plist, encoding="utf-8")
        mac.loaded = mac.new_plist
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=10)
    mac.run(1)
    before = json.loads(mac.owed.read_text(encoding="utf-8"))
    mac.fail_kickstart, mac.stuck_bootouts = 1, 2 if changed else 1
    with pytest.raises(RuntimeError, match="restored launchd job failed to reload"):
        mac.update_in_terminal()
    assert mac.handoffs == [] and not mac.dead
    assert json.loads(mac.owed.read_text(encoding="utf-8")) == before
    shown = mac.runner.executor.info()["last_update"]
    assert shown["ok"] is False and "failed to reload" in shown["message"] and WAITS in shown["message"]
    mac.fail_kickstart = 0
    mac.run_until_quiet()
    assert mac.handoffs == ["reloaded" if changed else "restarted"] and not mac.owed.exists()
    assert mac.last_update()["ok"] is True and mac.loaded == mac.new_plist


def test_the_restored_version_that_launchd_loads_is_the_handover(mac):
    """Guard. The update on the Mac fails, and the reload that follows starts the first update's files."""
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=10)
    mac.run(1)
    mac.fail_bootstrap = 1
    with pytest.raises(RuntimeError, match="prior client preserved"):
        mac.update_in_terminal()
    assert mac.handoffs == ["reloaded"] and not mac.owed.exists()
    mac.run_until_quiet()
    assert mac.handoffs == ["reloaded"]


@pytest.mark.parametrize("changed", [False, True], ids=["definition unchanged", "definition changed"])
def test_a_handover_that_launchd_does_not_do_is_tried_once_more_by_the_next_process(mac, changed):
    """The helper gets nothing loaded, and the old process runs on. With a changed definition the old one is back on
    disk, so the update is not finished any more; otherwise only the restart is missing."""
    if not changed:
        mac.plist.write_text(mac.new_plist, encoding="utf-8")
        mac.loaded = mac.new_plist
    mac.start()
    mac.ask()
    mac.fail_kickstart, mac.stuck_bootouts = 1, 2 if changed else 1
    mac.run_until_quiet()
    mac.fail_kickstart = 0
    assert mac.asked_launchd.count("bootout") == (2 if changed else 1) and mac.handoffs == []
    assert mac.owed.is_file() and WAITS in mac.messages[-1] and "failed to reload" in mac.messages[-1]
    mac.runner = None
    mac.run_until_quiet()
    assert mac.handoffs == ["reloaded" if changed else "restarted"] and not mac.owed.exists()
    assert mac.last_update()["ok"] is not changed and ("update again" in mac.last_update()["message"]) == changed


def test_a_launchd_that_never_reloads_is_not_asked_for_ever(mac):
    mac.start()
    mac.ask()
    mac.stuck_bootouts = 1000
    for _ in range(4):
        mac.run_until_quiet()
        mac.runner = None
    assert mac.asked_launchd.count("bootout") == 4      # two helpers, each with one reload to go back
    assert mac.handoffs == [] and not mac.owed.exists()
    assert mac.last_update()["ok"] is False and "failed to reload" in mac.last_update()["message"]


def test_a_record_that_can_not_be_put_back_is_still_owed(mac, monkeypatch):
    """The second update fails, and then the disk has no room: the first one's hand-over is not lost with it."""
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=10)
    mac.run(1)
    write, records = updater.write_atomic, []

    def full_after_the_first(path, text, **kwargs):
        if path.name == OWED:
            records.append(text)
            if len(records) > 1:
                raise OSError("no space left on device")
        write(path, text, **kwargs)

    def broken(*_args):
        raise OSError("the disk failed")
    with monkeypatch.context() as m:
        m.setattr(updater, "write_atomic", full_after_the_first)
        m.setattr(updater, "_install_targets", broken)
        with pytest.raises(RuntimeError, match="the disk failed"):
            updater.apply_update("https://tower.example", mac.base, restart=False, home=mac.home)
    assert len(records) == 2 and mac.owed.is_file()
    mac.run_until_quiet()
    assert mac.handoffs == ["reloaded"] and mac.loaded == mac.new_plist


def test_the_definition_launchd_had_is_restored_when_a_second_update_can_not_be_loaded(mac):
    """Two updates, one hand-over, and launchd refuses the new definition: the one it had loaded comes back, not the
    one the first update brought. It is recorded as failed and not tried again."""
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up)
    second_update(mac, "succeeds")
    mac.fail_bootstrap = 1
    mac.run_until_quiet()
    assert mac.events == ["installed", "installed", "delivered", "reloaded"]
    assert mac.loaded == mac.plist.read_text(encoding="utf-8") == "old plist"
    assert mac.last_update()["ok"] is False and "prior launchd job restored" in mac.last_update()["message"]
    assert not mac.owed.exists()


@pytest.mark.parametrize("delay", [1, 40], ids=["fast helper", "slow helper"])
@pytest.mark.parametrize("result", ["accepted", "refused, then given up"])
def test_two_helpers_make_one_handover(mac, result, delay):
    """The process ends after it started the helper, and the next one finds the record before that helper takes it."""
    mac.start()
    mac.ask()
    RESULTS[result](mac)
    mac.kill_at, mac.helper_delay = "scheduled", delay
    mac.run(600)
    assert mac.handoffs == ["reloaded"] and not mac.helpers


def test_a_helper_that_can_not_start_is_tried_again(mac, monkeypatch):
    start, failures = mac.start_helper, []

    def fail_twice(*args, **kwargs):
        if len(failures) < 2:
            failures.append(1)
            raise OSError("too many processes")
        return start(*args, **kwargs)
    monkeypatch.setattr(updater.subprocess, "Popen", fail_twice)
    mac.start()
    task = mac.ask()
    mac.run(600)
    assert mac.outcome(task)["ok"] is True
    assert len(failures) == 2 and mac.handoffs == ["reloaded"]


def test_a_helper_that_dies_first_is_left_to_the_next_process(mac):
    """This process starts one helper for an update, not one after every poll."""
    started = []
    mac.start_helper = lambda *args, **kwargs: started.append(1)
    mac.monkeypatch.setattr(updater.subprocess, "Popen", mac.start_helper)
    mac.start()
    mac.ask()
    mac.run(1000)
    assert started == [1] and mac.owed.is_file()
    assert WAITS in mac.messages[-1]
    mac.runner = None
    mac.monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **kw: Mac.start_helper(mac, *a, **kw))
    mac.run(200)
    assert mac.handoffs == ["reloaded"]


def test_a_late_handover_waits_until_no_request_runs(mac):
    """The runner ends with its commands. A hand-over nobody waits for any more does not cut one short."""
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=100)
    mac.run(70)
    assert mac.owed.is_file()
    mac.runner.inflight["busy"] = {"id": "busy", "op": "shell"}
    mac.run(500)
    assert mac.handoffs == [] and WAITS in mac.messages[-1]
    del mac.runner.inflight["busy"]
    mac.run(100)
    assert mac.handoffs == ["reloaded"]


def test_no_new_request_is_taken_once_the_helper_runs(mac):
    """A second update taken in the last second would be cut off while it installs. The next process gets it."""
    mac.start()
    mac.ask()
    mac.helper_delay = 5
    later = []
    mac.at.append((mac.now, lambda: later.append(mac.ask())))
    mac.run(300)
    assert mac.events == ["installed", "delivered", "reloaded", "installed", "delivered", "restarted"]
    assert mac.outcome(later[0])["ok"] is True


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 100_000, b'{"at": [1], "message": 5}',
                                     b'{"message": "\\ud800"}', b'{"at": NaN}', b" " * 200_000],
                         ids=["empty", "cut", "a list", "null", "not text", "nested", "wrong types", "a surrogate",
                              "NaN", "too long"])
@pytest.mark.parametrize("name", [OWED, "last-update.json"])
def test_a_broken_file_never_stops_the_runner(mac, name, content):
    """A broken record still counts as owed, once. A broken last-update.json is no last update."""
    path = mac.base / "runner" / name
    path.write_bytes(content)
    mac.loaded = mac.plist.read_text(encoding="utf-8")
    mac.start()
    mac.run(200)
    assert mac.messages, "no poll was accepted"
    if name == OWED:
        assert WAITS in mac.messages[0]
        assert mac.handoffs == ["reloaded"] and not path.exists()
    else:
        assert mac.handoffs == [] and path.read_bytes() == content


def test_a_full_disk_does_not_lose_a_handover_that_was_taken(mac, monkeypatch):
    """Taking the record needs no room. launchd has the new definition before anything is written again."""
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up, seconds=100)
    mac.run(70)
    write, full = updater.write_atomic, []

    def no_room(path, text, **kwargs):
        if not mac.handoffs:
            full.append(path.name)
            raise OSError("no space left on device")
        write(path, text, **kwargs)
    monkeypatch.setattr(updater, "write_atomic", no_room)
    mac.run_until_quiet()
    assert full == ["last-update.json"] and mac.handoffs == ["reloaded"]
    assert mac.last_update()["ok"] is True


def test_a_record_that_can_not_be_taken_never_restarts_the_runner(mac, monkeypatch):
    """Otherwise each new process would find it and restart again."""
    mac.start()
    mac.ask()
    refuse_once(mac, mac.give_up)
    replace = os.replace

    def refuse_owed(source, target):
        if os.path.basename(source) == OWED:
            raise PermissionError("read-only")
        replace(source, target)
    monkeypatch.setattr(updater.os, "replace", refuse_owed)
    mac.run(600)
    assert mac.handoffs == [] and mac.owed.is_file()


# Versions that know no record

@pytest.mark.parametrize("runner", [OldRunner, BeforeDelivery])
def test_a_runner_installed_before_hands_over_to_this_version(world, runner):
    """Its own code starts the helper, which runs the new updater. A record from an earlier version is dropped."""
    mac = world(runner=runner)
    mac.monkeypatch.setattr(old_mac_runner, "schedule_launchd_handoff", old_schedule)
    mac.start()
    task = mac.ask()
    mac.owed.write_text("{}", encoding="utf-8")
    mac.run(100)
    assert mac.outcome(task)["ok"] is True
    assert mac.handoffs == ["reloaded"] and not mac.owed.exists()


def test_an_installed_version_without_the_record_is_handed_over_to(mac, monkeypatch):
    """The Server was rolled back: the updater that was installed can't take the record, so the helper removes it."""
    monkeypatch.delattr(updater, "perform_owed_handoff")
    mac.start()
    mac.ask()
    mac.run(200)
    assert mac.handoffs == ["reloaded"] and not mac.owed.exists()


def reload_as_the_installer(tmp_path, *, unloads: bool, starts: bool) -> tuple[int, list[str]]:
    """The installer's own lines from the end of the old job to the start of the new one, and its clean-up, with
    `launchctl` a shell function. Returns its exit code and, for each call, whether a runner would find the record."""
    lines = mac_client.source("macrunner/install.sh").read_text(encoding="utf-8").splitlines()

    def between(first: str, last: str) -> list[str]:
        start = next(i for i, line in enumerate(lines) if line.startswith(first))
        return lines[start:next(i for i in range(start, len(lines)) if lines[i].startswith(last)) + 1]
    script = [
        "set -euo pipefail", 'HOME="$1"; BASE="$1/.agent-harness"; LABEL=x; DOMAIN=gui/501; PLIST="$1/x.plist"', "sleep() { :; }",
        "launchctl() {",
        f'  if [[ -f "$BASE/runner/{OWED}" ]]; then echo "$1 owed"; else echo "$1 -"; fi >> "$HOME/calls"',
        '  case "$1" in', f"    print) {'false' if unloads else 'true'} ;;", f"    bootstrap) {'true' if starts else 'false'} ;;",
        "  esac", "}",
        *between('TEMP_SRC=""', "trap cleanup EXIT"), *between("launchctl bootout", "launchctl enable")]
    path = tmp_path / "reload.sh"
    path.write_bytes(("\n".join(script) + "\n").encode("utf-8"))
    assert BASH, "bash is not installed"
    done = subprocess.run([BASH, path.as_posix(), tmp_path.as_posix()], capture_output=True, text=True, timeout=30,
                          check=False)
    return done.returncode, (tmp_path / "calls").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("unloads,starts", [(True, True), (True, False), (False, False)],
                         ids=["starts", "does not start", "stays loaded"])
@pytest.mark.parametrize("owed", [b'{"installed": true}', None], ids=["owed", "nothing owed"])
def test_the_installer_drops_the_record_only_when_launchd_starts_the_runner(tmp_path, owed, unloads, starts):
    runner = tmp_path / ".agent-harness/runner"
    runner.mkdir(parents=True)
    if owed is not None:
        (runner / OWED).write_bytes(owed)
    code, calls = reload_as_the_installer(tmp_path, unloads=unloads, starts=starts)
    assert (code == 0) == starts
    if unloads:
        assert "bootstrap -" in calls       # the runner launchd starts here does not find it
    left = {p.name: p.read_bytes() for p in runner.iterdir()}
    assert left == ({} if starts or owed is None else {OWED: owed})


def old_schedule(plist, *, definition_changed, previous_plist, base, python, app_dir):
    """schedule_launchd_handoff of the 4.3 that is installed, its helper code unchanged."""
    env = {"HARNESS_LAUNCHD_HANDOFF": json.dumps({
        "plist": str(plist), "definition_changed": bool(definition_changed),
        "previous_plist": str(previous_plist) if previous_plist else "", "base": str(base), "delay": 0}),
        "HARNESS_LAUNCHD_APP": str(app_dir)}
    code = (
        "import json,os,sys,time;"
        "from pathlib import Path;"
        "cfg=json.loads(os.environ['HARNESS_LAUNCHD_HANDOFF']);"
        "time.sleep(float(cfg.get('delay') or 0));"
        "sys.path.insert(0, os.environ['HARNESS_LAUNCHD_APP']);"
        "from harness.updater import perform_launchd_handoff;"
        "prev=cfg.get('previous_plist');"
        "perform_launchd_handoff(Path(cfg['plist']),"
        " definition_changed=bool(cfg.get('definition_changed')),"
        " previous_plist=Path(prev) if prev else None,"
        " base=Path(cfg['base']))"
    )
    return updater.subprocess.Popen([python, "-c", code], env=env)


def test_the_stand_in_ends_the_process(mac):
    """Guard for the stand-in: a runner that launchd replaced does not go on."""
    mac.start()
    mac.launchctl(["launchctl", "kickstart", "-k", "x"])
    with pytest.raises(Killed):
        mac.advance(1)
