"""Sandbox cleanup and disk accounting.

Runs every `cleanup.interval_minutes` and on demand (POST /maintenance/cleanup):
- removes the stopped containers of finished sessions after `container_idle_hours` (a follow-up message creates a
  fresh one; anything installed inside the old container is gone), and containers whose session no longer exists;
- deletes the workspaces of finished sessions after `workspace_retention_days`. The branch of a local git project
  was already saved into the source repository at the end of each run, so only the checkout goes. A workspace with work
  that exists only there is kept (`projects.reason_to_keep`): commits of HEAD, a local branch or a stash that weren't
  pushed or saved, uncommitted files, the same in a repository inside it, or when that can't be told. Files that git
  ignores don't count. The log names it with the reason; Discard in review removes it;
- deletes workspace directories that belong to no session. Where the workspaces folder of an App or a member is a link, it
  keeps and reports them instead: the server makes no such link, so somebody else's folders can be there. The owner's own
  workspaces folder is where the configuration says, so there it deletes them also behind a link;
- keeps and reports a workspace it can't remove instead of aborting the sweep, and reports a pass that fails (a missing
  docker executable, say) in `errors` while the other passes run (#1066). On a Linux host the root sandbox
  can leave root-owned files in a workspace, so a tree owned by someone else is first handed back to the daemon user
  by a throwaway container (`chown -R`), then removed once more. The sweep holds the session (`operations`, as a
  rewind or fork does) from a fresh eligibility check in its own write until the removed flag is written, so no send,
  rewind, fork or review starts on the workspace meanwhile;
- asks runners (the MacBook) to delete their finished sessions' workspaces after the same retention, saving the
  branch into the Mac's source repository first. A runner that's offline is simply asked again next time;
- erases App data (#330 decision 5, `app_sweep`, the manager's `sweep_app_data`): the store and folder of a revoked
  App once its 7-day grace is over, and App sessions past their retention, whether or not the App is online.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from . import projects, audit_context, operation_audit, storage
from .app_stores import EXCHANGED, MOVED, WEB_APP_ID, SessionStores, StoreUnread
from .config import Config
from .db import raise_pending_cancel
from .fileops import SizeUnknown, first_part, remove_tree
from .principal import OWNER_USER_ID
from .storage import checkpoints_dir
from .runner_contract import RunnerError
from .runner import ACTIVE, Runner, dir_size, remote_source
from .sandbox import (FULL_ID, INSTALL_LABEL, SandboxUnavailable, install_identity, install_owner,
                      remove_egress_network, run_cmd)

log = logging.getLogger("harness.maintenance")

HAND_BACK_TIMEOUT = 600  # seconds for the `chown -R` container: a large node_modules takes a while
HAND_BACK_RM_TIMEOUT = 60  # seconds for removing that container afterwards


def hand_back_name() -> str:
    return f"harness-handback-{uuid.uuid4().hex}"


def _daemon_ids() -> tuple[int, int] | None:
    """The daemon user's uid and gid where the root sandbox can leave files it can't remove: Linux. Windows and macOS
    run Docker Desktop, which maps a bind mount's ownership to the host user, so they need no hand-back (None)."""
    if sys.platform in ("win32", "darwin") or not hasattr(os, "getuid"):
        return None
    return os.getuid(), os.getgid()


def _docker(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _session_workspace(db, sid: str) -> str | None:
    """The resolved workspace of the session `sid`, or None if this install does not know it."""
    s = db.sessions.get_session(sid)
    return str(Path(s["workspace"]).resolve()) if s and s.get("workspace") else None


def _remove_helper(name: str) -> None:
    """`docker rm -f` the hand-back container `name`, bounded. After a normal exit `--rm` has removed it already."""
    try:
        _docker(["rm", "-f", name], HAND_BACK_RM_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("could not remove hand-back container %s (the next sweep will): %s", name, e)


def _owned_by_other(path: Path, uid: int) -> bool:
    """True when anything in the tree at `path` (links not followed) belongs to a user other than `uid`."""
    try:
        if path.lstat().st_uid != uid:
            return True
    except OSError:
        return False
    for top, dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in (*dirs, *files):
            try:
                if os.lstat(os.path.join(top, name)).st_uid != uid:
                    return True
            except OSError:
                continue
    return False


class HandBackFailed(PermissionError):
    """Its text can hold what Docker said. `shown` is for a session (`projects.shown`)."""
    shown = ("files there belong to another user, and Docker did not hand them back to the user that runs the server. Ask "
             "the person who runs the server whether Docker is up")


class Maintenance:
    def __init__(self, cfg: Config, db: SessionStores, runner: Runner, image_archive=None):
        self.cfg = cfg
        self.db = db
        self.runner = runner
        self.image_archive = image_archive
        self._task: asyncio.Task | None = None
        self.last_report: dict = {}
        self._kept: dict[str, str] = {}     # session: why the last clean-up kept its workspace
        self.operations: dict[str, str] = {}    # the manager's sessions held by a rewind, fork or review
        self.app_sweep = None                    # async (now) -> report: erases expired and revoked App data
        self.status_extras: dict = {}            # name -> () -> dict: what a module adds to usage() (backup)
        self._lock = asyncio.Lock()
        runner.hand_back = self._hand_back

    def start(self) -> None:
        if self._task is None and self.cfg.cleanup.interval_minutes > 0:
            self._task = asyncio.create_task(self._loop(), name="maintenance")

    def reschedule(self) -> None:
        """Apply a live change to cleanup.interval_minutes by restarting the sweep task."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self.cfg.cleanup.interval_minutes > 0:
            self._task = asyncio.create_task(self._loop(), name="maintenance")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(120)  # let resumed sessions settle after a restart
        while True:
            try:
                await self.cleanup()
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.exception("cleanup failed")
            raise_pending_cancel()  # whatever the cleanup made of it, a cancelled loop never sleeps on (#1226)
            await asyncio.sleep(self.cfg.cleanup.interval_minutes * 60)

    # cleanup
    async def cleanup(self, now: float | None = None, *, context=None) -> dict:
        async with self._lock:
            scheduled = context is None
            context = context or audit_context.AuditContext("system", "system", "", "maintenance")
            async with operation_audit.async_operation(self.db, context, uuid.uuid4().hex, "maintenance.cleanup",
                                           {"trigger": "scheduled" if scheduled else "manual"},
                                           scheduled=scheduled) as audit:
                now = now or time.time()
                report = {"at": now, "containers_removed": [], "workspaces_removed": [], "orphans_removed": [],
                          "kept": [], "apps_erased": [], "sessions_expired": [], "errors": []}
                if self.app_sweep is not None:  # first, so the sweep below removes the containers of what it erased
                    try:
                        report.update(await self.app_sweep(now))
                    except Exception as e:  # noqa: BLE001 - the rest of the cleanup still runs
                        log.exception("App data sweep failed")
                        raise_pending_cancel(e)
                # One failing pass (a missing docker executable included) is reported and never stops the others,
                # the report or the audit update (#1066).
                await self._pass("containers", self._containers(now, report), report)
                await self._pass("workspaces", asyncio.to_thread(self._workspaces, now, report), report)
                await self._pass("remote workspaces", self._remote_workspaces(now, report), report)
                self._log_kept(report["kept"])
                if any(report[k] for k in ("containers_removed", "workspaces_removed", "orphans_removed",
                                           "apps_erased", "sessions_expired")):
                    log.info("cleanup: %s", {k: len(v) for k, v in report.items() if isinstance(v, list)})
                # Preserve aggregate effect evidence even if audit settlement fails.
                self.last_report = {key: len(value) if isinstance(value, list) and key not in ("errors", "warnings") else value
                                    for key, value in report.items()}
                audit.update(removed=sum(len(report[k]) for k in (
                    "containers_removed", "workspaces_removed", "orphans_removed", "apps_erased")),
                    kept=len(report["kept"]), expired=len(report["sessions_expired"]))
            return self.last_report

    def _log_kept(self, kept: list[dict]) -> None:
        """Name each kept workspace with its reason in the log, once until the reason changes: the report that the API
        returns holds counts only."""
        # What an App's unread store keeps has been logged when it could not be read (`SessionStores.unread`).
        reasons = {entry["session"]: first_part(str(entry["reason"]), 500) for entry in kept if "app" not in entry}
        for sid, reason in reasons.items():
            if self._kept.get(sid) != reason:
                log.warning("cleanup kept workspace %s: %r", sid, reason)
        self._kept = reasons

    @staticmethod
    async def _pass(name: str, work, report: dict) -> None:
        """Await one cleanup pass; a failure is logged and recorded in `report["errors"]` as "<pass>: <Type>: <message>"
        instead of ending the cleanup, unless the cleanup was cancelled meanwhile: then the cancel is raised."""
        try:
            await work
        except Exception as e:  # noqa: BLE001 - any pass's failure must leave the other passes running
            log.exception("cleanup pass %s failed", name)
            report["errors"].append(f"{name}: {type(e).__name__}: {e}"[:500])
            raise_pending_cancel(e)

    async def _containers(self, now: float, report: dict) -> None:
        if self.cfg.fake_model is not None:
            # A fake-model test instance (#588) shares the Docker engine with the real harness, whose session
            # containers it doesn't know: it must never remove them as orphans.
            return
        code, out, _ = await run_cmd(["docker", "ps", "-a", "--no-trunc", "--filter", "label=agent-harness.session",
                                      "--format", "{{json .}}"], timeout=60)
        if code != 0:
            return
        try:
            unread = await asyncio.to_thread(self.db.unread_apps)
        except OSError as e:
            log.warning("container sweep: the Apps' folder can't be listed (%s), so each container of an unknown session is "
                        "left alone", type(e).__name__)
            unread = None
        idle = self.cfg.cleanup.container_idle_hours * 3600
        install = install_identity(self.cfg.data_dir)
        for line in out.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            labels = {k: v for k, _, v in (kv.partition("=") for kv in item.get("Labels", "").split(",") if "=" in kv)}
            sid = labels.get("agent-harness.session", "")
            if labels.get(INSTALL_LABEL, install) != install:   # another install's, on the same engine
                continue
            try:
                s = self.db.sessions.get_session(sid) if sid else None
            except Exception as e:  # noqa: BLE001 - one session that can't be read holds up no other's container
                log.warning("container sweep: %s was left alone, its session can't be read: %s", item.get("Names"),
                            type(e).__name__)
                continue
            if s is None and sid and (unread is None or WEB_APP_ID in unread or self.db.app_of(sid)
                                      or any(self._may_have_workspace(app_id, sid) for app_id in unread)):
                log.info("container sweep: %s was left alone, it may belong to a session of a store that isn't known",
                         item.get("Names"))
                continue
            if INSTALL_LABEL not in labels and s is None:
                # No install label and a session this install does not know: it may be another install's (one that
                # does not label its containers), so it is left alone.
                log.info("container sweep: %s has no install label and its session is not this install's, so it was "
                         "left alone", item.get("Names"))
                continue
            if item.get("State") == "running" and s is not None:
                continue
            if s is not None and (s["status"] in ACTIVE or now - s["updated_at"] < idle):
                continue
            cid = str(item.get("ID", ""))
            if not FULL_ID.fullmatch(cid):
                log.warning("container sweep: could not read the ID of %s", item.get("Names"))
                continue
            await run_cmd(["docker", "rm", "-f", cid], timeout=60)   # by its full ID, never by a name
            if sid:  # a network command cut short by a crash can leave the session's proxy network behind (#671)
                try:   # checked: it is gone afterwards; one holding another install's containers is left alone
                    owns = install_owner(install, lambda sid_: _session_workspace(self.db, sid_))
                    await remove_egress_network(self.cfg.sandbox, sid, owns)
                except SandboxUnavailable as e:
                    log.warning("could not remove the proxy network of %s (the next sweep tries again): %s",
                                item["Names"], e)
            self.runner._sandboxes.pop(sid, None)
            report["containers_removed"].append(item["Names"])

    def _may_have_workspace(self, app_id: str, sid: str) -> bool:
        root = storage.workspaces_dir(self.cfg, OWNER_USER_ID, app_id)
        try:
            return storage.is_there(root / sid) or bool(storage.lost_link(root))
        except OSError:
            return True

    async def _container_sizes(self) -> list[dict]:
        if self.cfg.fake_model is not None:
            return []  # the shared Docker engine's session containers are the real harness's, not this instance's
        try:
            code, text, _ = await run_cmd(["docker", "ps", "-a", "-s", "--filter", "label=agent-harness.session",
                                           "--format", "{{.Names}}\t{{.State}}\t{{.Size}}"], timeout=120)
        except FileNotFoundError:  # no Docker CLI on this machine
            return []
        if code != 0:
            return []
        return [dict(zip(("name", "state", "size"), line.split("\t"), strict=False)) for line in text.splitlines()]

    def _workspace_roots(self, kept: Callable[[str, Exception], None]) -> list[Path]:
        """The folders with the workspaces of each account. `kept` hears of what can't be looked at."""
        from .storage import is_reparse_point
        roots = [self.cfg.workspaces_dir]
        for parent in (self.cfg.data_dir / "users", self.cfg.data_dir / "apps"):  # members' and Apps' (#330)
            try:
                children = list(parent.iterdir()) if parent.is_dir() and not is_reparse_point(parent) else []
            except OSError as e:
                kept(parent.name, e)
                continue
            for child in children:
                try:
                    if child.is_dir() and not is_reparse_point(child):
                        roots.append(child / "workspaces")
                except OSError as e:
                    kept(child.name, e)
        return roots

    def _workspaces(self, now: float, report: dict) -> None:
        """One workspace that can't be removed must not end the sweep, whatever it raises (#1066), nor may one account
        whose workspaces can't be listed: the report names it."""
        from .storage import is_reparse_point
        retention = self.cfg.cleanup.workspace_retention_days * 86400

        def kept(name: str, e: Exception, what: str = "list the workspaces") -> None:
            report["kept"].append({"session": name, "reason": f"could not {what}: {type(e).__name__}: {e}"})
        unread: dict[str, StoreUnread] = {}
        for root in self._workspace_roots(kept):
            app_id = self._whose_store(root)
            if why := self.db.unread(app_id):
                unread[app_id] = why
                continue
            try:
                paths = sorted(root.iterdir()) if root.is_dir() else []
            except OSError as e:
                kept(root.parent.name, e)
                continue
            for path in paths:
                try:
                    if path.is_dir() and not is_reparse_point(path):
                        self._clean_workspace(path, now, retention, report, root)
                except StoreUnread as e:
                    unread[app_id] = e
                    break
                except Exception as e:  # noqa: BLE001 - see above
                    kept(path.name, e, "remove the workspace")
                    fault = f"workspaces: {type(e).__name__}: {e}"[:500]
                    # Not about this one folder, or its App.
                    if not isinstance(e, OSError) and fault not in report["errors"]:
                        log.exception("cleanup of workspace %s failed", path.name)
                        report["errors"].append(fault)
        if unread:
            report["kept"] += [{"session": "", "app": app_id, "reason": str(why)} for app_id, why in unread.items()]
            owners = unread.pop(WEB_APP_ID, None)
            report["warnings"] = ["the store of the owner's and members' sessions is not the one that the server has open, so "
                                  "nothing in their workspaces was removed as left over. The server's log names it. " + MOVED] if owners else []
            if unread:
                report["warnings"].append(f"the sessions of {len(unread)} App(s) could not be read, so nothing in their folders "
                                          "was removed as left over. The server's log names each App and says what to do")

    def _whose_store(self, root: Path) -> str:
        """The App in whose store the sessions with a workspace in `root` are."""
        return root.parent.name if root.parent.parent == self.cfg.data_dir / "apps" else WEB_APP_ID

    def _clean_workspace(self, path, now: float, retention: float, report: dict, root: Path | None = None) -> None:
        s = self.db.sessions.get_session(path.name)
        if s is None:
            if now - path.stat().st_mtime <= 3600:  # never race a session being created
                return
            root = root or path.parent
            # Asked again for each: the store can go or be exchanged at any time.
            if why := self.db.unread(self._whose_store(root)):
                raise why
            if self.db.app_of(path.name):
                if self.db.sessions.get_session(path.name):     # it was read only now
                    return
                report["kept"].append({"session": path.name, "reason": "its App's store has no such session any more, though "
                                       "it had one. After the next start the workspace counts as left over and is removed, so "
                                       f"move what you need. If the store is the wrong one: {EXCHANGED}"})
                return
            if root != self.cfg.workspaces_dir and storage.is_reparse_point(root):
                report["kept"].append({"session": storage.readable(path), "reason": "no session has that name, and the "
                                       "workspaces folder is a link, so whose it is can't be told"})
                return
            self._remove_contained(path, root)
            report["orphans_removed"].append(path.name)
            return
        if not self._expired(s, now, retention):
            return
        with self._claim(s["id"], now, retention) as s:
            if s is None:  # it moved on since the first read: a message, another operation or a removal
                return
            try:
                reason = self._another_folder(s) or self.unsaved_work(s)
            except Exception as e:  # noqa: BLE001 - an odd repository keeps its own workspace and no other
                log.exception("could not check workspace %s", s["id"])
                reason = f"could not check it: {type(e).__name__}"
            if reason:
                report["kept"].append({"session": s["id"], "reason": reason})
                return
            if not self.remove_workspace(s["id"]):
                report["kept"].append({"session": s["id"], "reason": "workspace path escapes the account root"})
                return
            report["workspaces_removed"].append(s["id"])

    def _expired(self, s: dict, now: float, retention: float) -> bool:
        return not (s["status"] in ACTIVE or s["id"] in self.operations or s["workspace_removed"]
                    or now - s["updated_at"] < retention)

    @contextlib.contextmanager
    def _claim(self, sid: str, now: float, retention: float):
        """Hold session `sid` as "cleanup" for the block and yield its row, or yield None when it is no longer
        eligible. Claimed in one write with a fresh read, as `Manager._exclusive` claims a rewind: a send's write
        lands wholly before it (the claim sees the new message) or after it (the send sees the claim, then the
        removed flag). Released however the block ends."""
        held: dict = {}

        def claim() -> None:
            s = self.db.sessions.get_session(sid)
            if s is not None and self._expired(s, now, retention):
                self.operations[sid] = "cleanup"
                held["s"] = s
        self.db.for_session(sid).write(claim)
        try:
            yield held.get("s")
        finally:
            if held:
                self.operations.pop(sid, None)

    async def _remote_workspaces(self, now: float, report: dict) -> None:
        retention = self.cfg.cleanup.workspace_retention_days * 86400
        hub = self.runner.hub
        for s in self.db.sessions.sessions_with_status("done", "failed", "cancelled"):
            target = s["target"]
            if target == "tower" or s["workspace_removed"] or now - s["updated_at"] < retention:
                continue
            if not hub.online(target):
                continue
            await self._remote_cleanup_one(hub, s, report)

    async def _remote_cleanup_one(self, hub, s: dict, report: dict) -> None:
        from . import catalog
        from .principal import session_user_id
        project = catalog.get_project(self.cfg, self.db, session_user_id(s), s.get("project") or "")
        try:
            result = await hub.call(s["target"], "cleanup_workspace", {
                "session": s["id"], **remote_source(self.db, s, project), "branch": s["branch"],
                "base_commit": s["base_commit"], "review": s["review"],
                "saved": self._merged_head(s)}, timeout=300, wait_if_offline=False)
        except RunnerError as e:
            report["kept"].append({"session": s["id"], "reason": str(e)})
            return
        except Exception as e:  # noqa: BLE001 - offline between the check and the call
            report["kept"].append({"session": s["id"], "reason": f"{type(e).__name__}: {e}"})
            return
        if result.get("removed"):
            self.db.sessions.update_session(s["id"], workspace_removed=1)
            report["workspaces_removed"].append(s["id"])
        else:
            report["kept"].append({"session": s["id"], "reason": result.get("reason", "kept by the runner")})

    def _another_folder(self, s: dict) -> str:
        """Why the workspace that the row of session `s` has is not its to save or remove, or ''. For one outside the
        workspaces folder `remove_workspace` says so."""
        path, root = Path(s["workspace"]), storage.session_dirs(self.cfg, s)["workspaces"]
        if storage.is_own_workspace(path, root, s["id"]):
            return ""
        try:
            if not storage.contained(path, root, allow_missing=True):
                return ""
        except ValueError:      # no file can have that path, so it isn't the session's own either
            pass
        return "its record names another folder as its workspace"

    def unsaved_work(self, s: dict) -> str:
        """Why deleting this workspace would lose work, or ''."""
        from . import catalog
        from .principal import session_user_id
        project = catalog.get_project(self.cfg, self.db, session_user_id(s), s.get("project") or "")
        return projects.reason_to_keep(project, Path(s["workspace"]), s["id"], s["branch"], s["base_commit"],
                                       self._merged_head(s))

    def _merged_head(self, s: dict) -> str:
        """The start of the commit that was merged, '' for a session that isn't."""
        if s["review"] != "merged":
            return ""
        return next((e["data"]["head"] for e in reversed(self.db.sessions.events(s["id"])) if e["type"] == "review"), "")

    def remove_workspace(self, sid: str, *, hand_back: bool = True) -> bool:
        """Delete session `sid`'s workspace and checkpoints. False when its path escapes the account root or is another
        folder than the session's own, so nothing was deleted: no caller may say then that it was. An OSError from the
        removal propagates, and the session keeps `workspace_removed=0` and its checkpoint rows (#1066). A caller on the
        event loop passes `hand_back=False`: the hand-back's container can take minutes, and the scheduled cleanup hands
        the tree back later."""
        s = self.db.sessions.get_session(sid)
        path, root = Path(s["workspace"]), storage.session_dirs(self.cfg, s)["workspaces"]
        try:
            storage.require_own_workspace(path, root, sid)
        except storage.ContainmentError as e:
            log.warning("refusing to delete workspace for %s: %s", sid, storage.readable(str(e)))
            return False
        self._remove_contained(path, root, hand_back=hand_back)
        self.remove_checkpoints(s)
        self.db.sessions.update_session(sid, workspace_removed=1)
        return True

    def remove_checkpoints(self, s: dict) -> None:
        """Delete the own checkpoints of session `s`, `<checkpoints>/<session id>`, wherever its recorded workspace is, and
        then their rows. OSError when they stay, also for a link there."""
        root = storage.session_dirs(self.cfg, s)["checkpoints"]
        # Checkpoints are host-side and never mounted into a sandbox, so no sandbox left them root-owned, and their
        # folder is outside the workspace root the hand-back is confined to: never hand it back.
        self._remove_contained(storage.own_workspace(root, s["id"]), root, hand_back=False)
        self.db.sessions.delete_checkpoints(s["id"], [c["turn"] for c in self.db.sessions.checkpoints(s["id"], hidden=None)])

    def _remove_contained(self, path: Path, root: Path, *, hand_back: bool = True) -> None:
        """remove_tree(path), handing a tree the root sandbox left behind back to the daemon user first when the
        removal is refused (#1066), then trying once more. Raises OSError when the tree stays."""
        try:
            remove_tree(path)
        except PermissionError:
            if not hand_back or not self._hand_back(path, root):
                raise
            remove_tree(path)

    @staticmethod
    def end_hand_back(name: str, over: Callable[[], bool]) -> None:
        """Remove the container `name` of a hand-back until that is `over`: it may only just be starting."""
        while not over():
            _remove_helper(name)
            time.sleep(0.2)

    def _hand_back(self, path: Path, root: Path, only: str = "", name: str = "") -> bool:
        """`chown -R` the tree at `path` (or `only` that entry of it) to the daemon user in a throwaway sandbox
        container, as bakeoff's `give_back` does. The mount is `path` either way: the sandbox can't swap that for a
        link, but it can swap `only`, which then leads nowhere outside the container. False when there is nothing to
        hand back: not a Linux host, a tree the daemon already owns, or a path that isn't a folder right in `root` itself,
        such as a link to another session's (which never reaches Docker). Raises PermissionError when the hand-back itself
        fails, Docker missing included."""
        ids = _daemon_ids()
        if ids is None or storage.is_reparse_point(root):
            return False
        try:
            resolved = storage.require_contained(path, root, allow_missing=False)
        except storage.ContainmentError:
            log.warning("refusing to hand back %s: path escapes the account root", path.name)
            return False
        if resolved != storage.resolve_path(root) / path.name or "," in str(resolved) \
                or not _owned_by_other(resolved / only, ids[0]):
            return False  # never the root itself, nor where a link leads; a comma would end --mount's source= field
        uid, gid = ids
        sb = self.cfg.sandbox
        # A timeout kills only the docker CLI, and the container would chown on. So it has a name of its own to remove
        # it by afterwards, the limits of a sandbox, and, should that removal fail too, this install's label and a
        # session label that names no session, which the next sweep's container pass (_containers) removes as an
        # orphan.
        name = name or hand_back_name()
        args = ["run", "--rm", "--name", name, "--label", "agent-harness.handback=1",
                "--label", f"agent-harness.session={name}", "--label", f"{INSTALL_LABEL}={install_identity(self.cfg.data_dir)}",
                "--network", "none",
                "--memory", str(sb.memory), "--cpus", str(sb.cpus), "--pids-limit", str(sb.pids),
                "--mount", f"type=bind,source={resolved},target=/w", sb.image, "chown", "-R", f"{uid}:{gid}",
                f"/w/{only}" if only else "/w"]
        try:
            done = _docker(args, HAND_BACK_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HandBackFailed(f"could not hand {path.name} back to the daemon user: {type(e).__name__}: {e}") \
                from e
        finally:
            _remove_helper(name)
        if done.returncode != 0:
            detail = first_part(((done.stderr or "") + (done.stdout or "")).strip(), 300)
            raise HandBackFailed(f"could not hand {path.name} back to the daemon user: docker exited "
                                 f"{done.returncode}: {detail}")
        log.info("handed workspace %s back to the daemon user", path.name)
        return True

    # reporting
    async def usage(self) -> dict:
        def measure() -> dict:
            def mb(path: Path) -> float:
                try:
                    return round(dir_size(path) / 2**20, 1)
                except SizeUnknown as e:    # the page opens all the same, as for an account that can't be measured
                    log.warning("%s is shown as 0 MB: %s", path, e)
                    return 0.0
            root = self.cfg.workspaces_dir
            sizes = []
            if root.is_dir():
                for path in root.iterdir():
                    if path.is_dir():
                        sizes.append({"session": path.name, "mb": mb(path)})
            ckpt_root = checkpoints_dir(self.cfg, OWNER_USER_ID)
            checkpoints = []
            if ckpt_root.is_dir():
                for path in ckpt_root.iterdir():
                    if path.is_dir():
                        checkpoints.append({"session": path.name, "mb": mb(path)})
            disk = shutil.disk_usage(self.cfg.data_dir)
            return {"workspaces": sorted(sizes, key=lambda x: -x["mb"]),
                    "workspaces_mb": round(sum(x["mb"] for x in sizes), 1),
                    "checkpoints": sorted(checkpoints, key=lambda x: -x["mb"]),
                    "checkpoints_mb": round(sum(x["mb"] for x in checkpoints), 1),
                    "free_gb": round(disk.free / 2**30, 1), "total_gb": round(disk.total / 2**30, 1)}

        out = await asyncio.to_thread(measure)
        out["containers"] = await self._container_sizes()
        out["quota_mb"] = self.cfg.cleanup.workspace_quota_mb
        out["runners"] = self.runner.hub.status()
        out["last_cleanup"] = self.last_report
        out["backup"] = {"enabled": False}      # replaced by the backup module's status while it is present
        out.update({name: status() for name, status in self.status_extras.items()})
        out["image_archive"] = self.image_archive.health() if self.image_archive else {"enabled": False}
        return out
