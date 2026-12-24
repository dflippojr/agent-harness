"""Transactional updater shared by the native Mac CLI and runner."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

try:  # package import in the repo/runner bundle; top-level import in the installed CLI bundle
    from .atomic_io import write_atomic
    from .compat import CLIENT_PROTOCOLS, MAC_CLIENT_VERSION
except ImportError:  # pragma: no cover - exercised by the installed artifact
    from harness_atomic_io import write_atomic
    from harness_compat import CLIENT_PROTOCOLS, MAC_CLIENT_VERSION


def _download(url: str, destination: Path | None = None) -> bytes:
    request = urllib.request.Request(url, headers={
        "User-Agent": f"agent-harness-updater/{MAC_CLIENT_VERSION}",
        "X-Agent-Harness-Client": f"cli/{CLIENT_PROTOCOLS['cli']}",
    })
    with urllib.request.urlopen(request, timeout=120) as response:
        if destination is None:
            return response.read()
        with destination.open("wb") as out:
            shutil.copyfileobj(response, out, length=1024 * 1024)
    return b""


def _safe_extract(package: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(package, "r:gz") as archive:
        for member in archive.getmembers():
            target = (root / member.name).resolve()
            if root != target and root not in target.parents:
                raise ValueError(f"unsafe package path: {member.name}")
            if member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
                raise ValueError(f"unsupported package entry: {member.name}")
        archive.extractall(root)


LAUNCH_AGENT_LABEL = "dev.agent-harness.runner"
PREVIOUS_PLIST_NAME = "previous-plist"
OWED_HANDOFF_NAME = "handoff-owed.json"
_MAX_RESULT_CHARS = 64 * 1024   # a result file is a few hundred
_BOOTOUT_ATTEMPTS = 5
_BOOTOUT_POLL_SECONDS = 1.0
_HANDOFF_DELAY_SECONDS = 1.0
_PROGRAM_ARGUMENTS_RE = re.compile(
    r"<key>ProgramArguments</key>\s*<array>(.*?)</array>", re.DOTALL)
_PLIST_STRING_RE = re.compile(r"<string>([^<]*)</string>")


def _last_update_path(base: Path) -> Path:
    return base / "runner" / "last-update.json"


def _write_result(base: Path, result: dict, path: Path | None = None) -> None:
    path = path or _last_update_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(result, indent=2, sort_keys=True) + "\n", private=True)


def _read_result(path: Path) -> dict | None:
    """The result in a file, or None if there is none, or not one that can be sent on as JSON."""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(_MAX_RESULT_CHARS + 1)
        if len(text) > _MAX_RESULT_CHARS:
            return None
        value = json.loads(text)
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (OSError, ValueError, RecursionError):  # ValueError: not JSON or not UTF-8 text, too
        return None
    return value if isinstance(value, dict) else None


# The owed hand-over: an update the runner installed under itself runs only once launchd has replaced the runner, which
# waits until the Server has the update's result. What is owed is the update's result in a file of its own. It is
# written before the new files go in, so nothing is installed that is not remembered, and again once they are in: only
# then it says `installed`, and an update cut off in between is never reported as finished. Whoever does the hand-over
# takes the file first, by renaming it to last-update.json: of two helpers one gets it, and the runner launchd starts
# next does not find it. It is owed again if launchd then loads neither the new definition nor the one before.

def _owed_handoff_path(base: Path) -> Path:
    return base / "runner" / OWED_HANDOFF_NAME


def _owed(result: dict | None) -> dict:
    """The owed result. One that can't be read counts as an update that has not finished, with a changed definition:
    reloading is always safe."""
    result = result or {}
    version, installed = str(result.get("version") or ""), result.get("installed") is True
    unfinished = f"the update to Mac client {version} has not finished" if version else "the last update has not finished"
    return {**result, "installed": installed, "ok": installed, "version": version,
            "message": "Mac client updated" if installed else unfinished,
            "plist_changed": result.get("plist_changed") is not False}


def owed_handoff(base: Path) -> dict | None:
    """The result of the installed update that has not replaced the runner yet, or None."""
    path = _owed_handoff_path(base)
    return _owed(_read_result(path)) if path.is_file() else None


def _drop_owed_handoff(base: Path) -> None:
    with contextlib.suppress(OSError):
        _owed_handoff_path(base).unlink()


def _set_aside(base: Path) -> Path | None:
    """Give the record another name while launchd is asked to start a runner, which must not find it. Renaming it, there
    and back, needs no room on the disk."""
    path = _owed_handoff_path(base)
    aside = path.with_name(path.name + ".aside")
    try:
        os.replace(path, aside)
    except OSError:
        return None
    return aside


def _settle_aside(base: Path, aside: Path | None, *, started: bool) -> None:
    """Drop the record if launchd started a runner: that was the hand-over. Otherwise put it back."""
    with contextlib.suppress(OSError):
        if aside is not None and started:
            aside.unlink()
        elif aside is not None:
            os.replace(aside, _owed_handoff_path(base))


def _when(result: dict) -> float:
    at = result.get("at")
    return at if isinstance(at, (int, float)) else 0.0


def update_status(base: Path) -> dict | None:
    """What last-update.json holds, and whether an installed update still waits for the runner to restart."""
    last, owed = _read_result(_last_update_path(base)), owed_handoff(base)
    if owed is None:
        return last
    waits = (f"Mac client {owed['version']}".rstrip() + " is installed and" if owed["installed"]
             else f"{owed['message']}; what is installed") + " waits for the Mac Runner to restart"
    if last is not None and last.get("ok") is False and _when(last) > _when(owed):  # a later update failed
        return {**last, "message": f"{last.get('message')}; {waits}"}
    return {**owed, "message": waits}


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def _launchd_target(uid: int | None = None) -> tuple[str, str]:
    uid = os.getuid() if uid is None else uid
    domain = f"gui/{uid}"
    return domain, f"{domain}/{LAUNCH_AGENT_LABEL}"


def previous_plist_path(base: Path) -> Path:
    return base / "runner" / PREVIOUS_PLIST_NAME


def unload_launch_agent(*, uid: int | None = None) -> None:
    _, target = _launchd_target(uid)
    _launchctl("bootout", target, check=False)
    for _ in range(_BOOTOUT_ATTEMPTS):
        probe = _launchctl("print", target, check=False)
        if probe.returncode != 0:
            return
        time.sleep(_BOOTOUT_POLL_SECONDS)
    raise RuntimeError(f"launchd job {target} did not unload after bootout")


def load_launch_agent(plist: Path, *, uid: int | None = None) -> None:
    domain, target = _launchd_target(uid)
    _launchctl("bootstrap", domain, str(plist))
    _launchctl("enable", target)


def kickstart_launch_agent(*, uid: int | None = None) -> None:
    _, target = _launchd_target(uid)
    _launchctl("kickstart", "-k", target)


def _program_arguments(plist: Path) -> list[str]:
    try:
        text = plist.read_text(encoding="utf-8")
    except OSError:
        return []
    match = _PROGRAM_ARGUMENTS_RE.search(text)
    if not match:
        return []
    return _PLIST_STRING_RE.findall(match.group(1))


def verify_launch_agent_loaded(plist: Path, *, uid: int | None = None) -> None:
    _, target = _launchd_target(uid)
    probe = _launchctl("print", target, check=False)
    stdout = probe.stdout or ""
    if probe.returncode != 0:
        raise RuntimeError(f"launchd job {target} is not loaded after reload")
    missing = [arg for arg in _program_arguments(plist) if arg and arg not in stdout]
    if missing:
        raise RuntimeError(
            f"launchd job {target} is not running the installed plist "
            f"(missing {missing[0]})")


def reload_launch_agent(plist: Path, *, uid: int | None = None) -> None:
    """Unload the current launchd job and load the installed plist.

    `kickstart -k` restarts the already-loaded definition and does not pick up
    ProgramArguments or other plist changes. install.sh uses bootout + bootstrap
    for the same reason.
    """
    unload_launch_agent(uid=uid)
    load_launch_agent(plist, uid=uid)


def activate_launch_agent(plist: Path, *, definition_changed: bool,
                         uid: int | None = None) -> None:
    """Make launchd run `plist`: reload the definition when it changed, else kickstart."""
    if definition_changed:
        reload_launch_agent(plist, uid=uid)
    else:
        kickstart_launch_agent(uid=uid)
    verify_launch_agent_loaded(plist, uid=uid)


def perform_launchd_handoff(plist: Path, *, definition_changed: bool,
                            previous_plist: Path | None, base: Path,
                            uid: int | None = None) -> dict:
    """Activate the installed plist and record the outcome in last-update.json.

    Used by the CLI updater synchronously and by the Mac runner's detached helper
    after the update result has been posted. Bootstrap failure restores the
    previous plist and reloads it.
    """
    _drop_owed_handoff(base)  # this is it, also when a runner that knows no record asked for it
    return _hand_off(None, plist, definition_changed=definition_changed, previous_plist=previous_plist, base=base,
                     uid=uid)


def _hand_off(owed: dict | None, plist: Path, *, definition_changed: bool, previous_plist: Path | None, base: Path,
              uid: int | None) -> dict:
    """perform_launchd_handoff, for the record that was taken if there is one."""
    prior = owed or _read_result(_last_update_path(base)) or {}
    finished = owed is None or owed["installed"]
    message = str(prior.get("message") or "Mac client updated")
    try:
        activate_launch_agent(plist, definition_changed=definition_changed, uid=uid)
        result = {
            "ok": finished,
            "version": str(prior.get("version") or ""),
            "build_id": prior.get("build_id", ""),
            "at": time.time(),
            "message": message if finished else f"{message}; update again",
            "plist_changed": definition_changed,
        }
        _write_result(base, result)
        if previous_plist is not None and previous_plist.exists():
            previous_plist.unlink()
        return result
    except Exception as exc:
        message = f"update failed; prior launchd job restored: {exc}"
        if previous_plist is not None and previous_plist.is_file():
            shutil.copyfile(previous_plist, plist)  # the copy is owner-only; the plist keeps its own mode
        try:
            if plist.is_file():
                reload_launch_agent(plist, uid=uid)
                verify_launch_agent_loaded(plist, uid=uid)
        except Exception as reload_exc:
            message = f"{message}; restored launchd job failed to reload: {reload_exc}"
            if owed is not None and not owed.get("retried"):  # once, or a launchd that never does it goes on for ever
                installed = finished and not definition_changed  # a changed one was just put back to the old one
                with contextlib.suppress(OSError):
                    _write_result(base, _owed({**owed, "installed": installed, "retried": True}),
                                  _owed_handoff_path(base))
        result = {
            "ok": False,
            "version": str(prior.get("version") or ""),
            "build_id": prior.get("build_id", ""),
            "at": time.time(),
            "message": message,
            "plist_changed": definition_changed,
        }
        _write_result(base, result)
        return result


def perform_owed_handoff(plist: Path, *, definition_changed: bool, previous_plist: Path | None, base: Path,
                         uid: int | None = None) -> dict | None:
    """The hand-over for a runner that recorded what it owes: does nothing if another helper has taken the record."""
    try:
        os.replace(_owed_handoff_path(base), _last_update_path(base))
    except OSError:
        return None
    owed = _owed(_read_result(_last_update_path(base)))
    with contextlib.suppress(OSError):  # only matters for a record that could not be read
        _write_result(base, owed)
    return _hand_off(owed, plist, definition_changed=definition_changed or owed["plist_changed"],
                     previous_plist=previous_plist, base=base, uid=uid)


def schedule_launchd_handoff(plist: Path, *, definition_changed: bool,
                             previous_plist: Path | None, base: Path,
                             python: str, app_dir: Path) -> subprocess.Popen:
    """Run the shared launchd activate helper after this process can return.

    The Mac runner is the launchd job being replaced, so bootout must happen in a
    detached helper after the HTTP result is posted.
    """
    env = os.environ.copy()
    env["HARNESS_LAUNCHD_HANDOFF"] = json.dumps({
        "plist": str(plist),
        "definition_changed": bool(definition_changed),
        "previous_plist": str(previous_plist) if previous_plist else "",
        "base": str(base),
        "delay": _HANDOFF_DELAY_SECONDS,
        "owed": str(_owed_handoff_path(base)),
    })
    env["HARNESS_LAUNCHD_APP"] = str(app_dir)
    # The updater it imports is the installed one, which may be older than this and not know the record.
    code = (
        "import json,os,sys,time;"
        "from pathlib import Path;"
        "cfg=json.loads(os.environ['HARNESS_LAUNCHD_HANDOFF']);"
        "time.sleep(float(cfg.get('delay') or 0));"
        "sys.path.insert(0, os.environ['HARNESS_LAUNCHD_APP']);"
        "from harness import updater;"
        "prev=cfg.get('previous_plist');"
        "owed=getattr(updater,'perform_owed_handoff',None);"
        "owed or Path(cfg['owed']).unlink(missing_ok=True);"
        "(owed or updater.perform_launchd_handoff)(Path(cfg['plist']),"
        " definition_changed=bool(cfg.get('definition_changed')),"
        " previous_plist=Path(prev) if prev else None,"
        " base=Path(cfg['base']))"
    )
    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "env": env}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    return subprocess.Popen([python, "-c", code], **kwargs)


RUNNER_PLIST_NAME = "dev.agent-harness.runner.plist"


def _fetch_verified_package(server: str, work: Path) -> tuple[dict, Path]:
    """Download the manifest and package, verify size and SHA-256, and extract; returns (manifest, extracted dir)."""
    manifest_url = urllib.parse.urljoin(server.rstrip("/") + "/", "mac-client/manifest.json")
    manifest = json.loads(_download(manifest_url).decode("utf-8"))
    required = {"version", "sha256", "bytes", "package_url"}
    if not required <= set(manifest):
        raise ValueError("update manifest is missing required fields")
    package_url = urllib.parse.urljoin(server.rstrip("/") + "/", str(manifest["package_url"]).lstrip("/"))
    if urllib.parse.urlsplit(package_url).netloc != urllib.parse.urlsplit(server).netloc:
        raise ValueError("update manifest points outside the configured server")
    package = work / "package.tar.gz"
    _download(package_url, package)
    if package.stat().st_size != int(manifest["bytes"]):
        raise ValueError("downloaded package size does not match the manifest")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    if digest != str(manifest["sha256"]).lower():
        raise ValueError("downloaded package SHA-256 does not match the manifest")
    extracted = work / "extracted"
    _safe_extract(package, extracted)
    for required_path in ("app/harness_runner.py", "client/harness_cli.py", "client/harness_client.py",
                          RUNNER_PLIST_NAME):
        if not (extracted / required_path).is_file():
            raise ValueError(f"update package is missing {required_path}")
    return manifest, extracted


def _stage_targets(extracted: Path, work: Path, base: Path, home: Path,
                   plist_target: Path) -> list[tuple[Path, Path]]:
    """Prepare the new runtime, client, and plist next to the download; returns (staged, install target) pairs."""
    runner_new = work / "runner-app.new"
    client_new = work / "client.new"
    shutil.copytree(extracted / "app", runner_new)
    client_new.mkdir()
    for source in (extracted / "client").iterdir():
        shutil.copy2(source, client_new / source.name)
    client_config = base / "client" / "config.json"
    if client_config.exists():
        shutil.copy2(client_config, client_new / "config.json")

    targets = [(runner_new, base / "runner" / "app"), (client_new, base / "client")]
    plist_new = work / "plist.new"
    plist_text = (extracted / RUNNER_PLIST_NAME).read_text(encoding="utf-8")
    plist_text = plist_text.replace("__HOME__", str(home)).replace(
        "__PYTHON__", str(base / "venv" / "bin" / "python"))
    plist_new.write_text(plist_text, encoding="utf-8")
    targets.append((plist_new, plist_target))
    return targets


def _install_targets(targets: list[tuple[Path, Path]], backup: Path, moved: list[tuple[Path, Path]],
                     installed: list[Path]) -> None:
    backup.mkdir()
    for index, (source, target) in enumerate(targets):
        target.parent.mkdir(parents=True, exist_ok=True)
        prior = backup / str(index)
        if target.exists():
            os.replace(target, prior)
            moved.append((prior, target))
        os.replace(source, target)
        installed.append(target)


def _roll_back(installed: list[Path], moved: list[tuple[Path, Path]]) -> None:
    for target in reversed(installed):
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
    for prior, target in reversed(moved):
        if prior.exists():
            os.replace(prior, target)


def apply_update(server: str, base: Path | None = None, *, restart: bool = True,
                 home: Path | None = None) -> dict:
    """Download, verify, stage, atomically install, and optionally restart launchd.

    Client and runner configuration live outside the replaced runtime directories.
    Any failure rolls the prior runtime back before it is reported. Without `restart` the hand-over to launchd is
    recorded as owed (owed_handoff). An update installed while one is owed takes it over: launchd still runs the
    definition from before the first, so that is the one kept to go back to, and a change since then still counts.
    With `restart` this start is the hand-over that was owed, unless launchd starts nothing.
    """
    base = (base or Path.home() / ".agent-harness").expanduser()
    home = (home or Path.home()).expanduser()
    plist_target = home / "Library" / "LaunchAgents" / RUNNER_PLIST_NAME
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".update-", dir=str(base)))
    moved: list[tuple[Path, Path]] = []
    installed: list[Path] = []
    launchd_unloaded = False
    aside: Path | None = None
    owed = owed_handoff(base)
    recorded = False
    result = {"ok": False, "version": "", "at": time.time(), "message": "update did not complete"}
    try:
        manifest, extracted = _fetch_verified_package(server, work)
        targets = _stage_targets(extracted, work, base, home, plist_target)
        prior_plist_text = plist_target.read_text(encoding="utf-8") if plist_target.is_file() else None
        plist_changed = (prior_plist_text != targets[-1][0].read_text(encoding="utf-8")
                         or bool(owed and owed["plist_changed"]))
        done = {"ok": True, "version": str(manifest["version"]), "build_id": manifest.get("build_id", ""),
                "at": time.time(), "message": "Mac client updated", "plist_changed": plist_changed}
        if not restart:
            previous = previous_plist_path(base)
            previous.parent.mkdir(parents=True, exist_ok=True)
            if prior_plist_text is not None and not (owed and previous.is_file()):
                write_atomic(previous, prior_plist_text, private=True)
            recorded = True
            _write_result(base, _owed({**done, "installed": False}), _owed_handoff_path(base))
        _install_targets(targets, work / "backup", moved, installed)
        if restart:
            aside = _set_aside(base)
            launchd_unloaded = True
            activate_launch_agent(plist_target, definition_changed=plist_changed)
            done["at"] = time.time()
        else:
            _write_result(base, _owed({**done, "installed": True}), _owed_handoff_path(base))
        _write_result(base, done)
        _settle_aside(base, aside, started=True)
        return done
    except Exception as exc:
        _roll_back(installed, moved)
        if recorded:
            if owed is None:
                _drop_owed_handoff(base)
            else:
                with contextlib.suppress(OSError):  # replaced in one step: this update's record serves as well
                    _write_result(base, owed, _owed_handoff_path(base))
        message = f"update failed; prior client preserved: {exc}"
        started = False
        if launchd_unloaded and plist_target.is_file():
            try:
                reload_launch_agent(plist_target)
                verify_launch_agent_loaded(plist_target)
                started = True
            except Exception as reload_exc:
                message = f"{message}; restored launchd job failed to reload: {reload_exc}"
        _settle_aside(base, aside, started=started)
        result.update({"at": time.time(), "message": message})
        _write_result(base, result)
        raise RuntimeError(result["message"]) from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)
