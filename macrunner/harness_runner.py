#!/usr/bin/env python3
"""agent-harness runner for the MacBook (Phase 4).

Connects outbound to the daemon on the tower over the tailnet, long-polls for tool requests for sessions that
target this machine, and runs them: file tools directly on the session workspace, shell commands natively under
sandbox-exec (see sandbox.sb), and git work on the user's source repositories outside the sandbox.

Stdlib-only Agent Harness Runner, installed with Agent Harness for Mac (or legacy SSH deploy) as a launchd agent.
Layout under ~/.agent-harness:
    runner/config.json   server URL, runner name and bearer token
    runner/tmp/          host-side git's throwaway git dirs and hooks dirs
    runner/app/          this file, sandbox.sb, and the daemon's shared modules under harness/
    workspaces/<id>/     one per session: a clone of the project repo, or an empty scratch directory
    logs/runner.log      stdout/stderr (launchd)
The sandbox can neither read nor write anything under ~/.agent-harness except the session's own workspace.
"""

from __future__ import annotations

import base64
import codecs
import functools
import io
import json
import logging
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import cast

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

from harness import projects  # noqa: E402
from harness.changes import (MAX_DIFF_CHARS, MAX_SCAN_COMMITS, SCAN_COVERS, published, repo_diffs,  # noqa: E402
                             workspace_changes)
from harness.compat import CLIENT_PROTOCOLS, MAC_CLIENT_VERSION, RUNNER_RESULT_BYTES  # noqa: E402
from harness.fileops import (FILE_TOOLS, TIME_OUT_NOTE, CappedStream, FileOps, ProcessLineSearch, ToolError,  # noqa: E402
                             SizeUnknown, dir_size, remove_tree, resolve_path)
from harness.updater import apply_update, owed_handoff, schedule_launchd_handoff, update_status  # noqa: E402

VERSION = MAC_CLIENT_VERSION
POLL_TIMEOUT = 60           # the daemon holds a poll for up to 25 s
REPEAT_SECONDS = 60         # the daemon repeats a request it has no result for after 20 s
HANDOFF_SECONDS = 30        # how long launchd may take to replace this process
OUTPUT_CAP = 1_000_000      # characters of command output kept (the daemon trims further for the model)
SESSION_RE = re.compile(r"^[0-9a-f]{10}$")
HTTPS_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(:\d+)?/[^\s'\"`$\\]+")
RID_OPS = frozenset({"shell", "git_clone"})  # the ops that need the request id
# The ops that run host git on the session's workspace once it is there.
GIT_OPS = frozenset({"refresh_origin", "save_branch", "changes", "merge", "push", "scan_input", "secret_published",
                     "cleanup_workspace"})
STAGING_PREFIX, REMOVING_PREFIX = ".seeding-", ".removing-"  # session directories on their way in and out
TOOLS_SUFFIX = ".tools"  # <tmp base>/<session id>.tools: the session's Gradle and Maven homes
# What a session's tools directory gets copied from the owner's read-only build tool homes: (home dir, entries, dir).
TOOL_SEEDS = ((".gradle", ("wrapper/dists", "jdks", "gradle.properties"), "gradle"),
              (".m2", ("repository", "wrapper"), "m2"))
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
WORKSPACE = "/workspace"  # the sandbox path the daemon addresses tool paths by
DIRECT = "the policy decided this call by the path it names"
OFFLINE_RULES = """;; No network except localhost (tests that start a server); no DNS either, so nothing leaks through lookups.
(deny network*)
(allow network-bind network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))"""

log = logging.getLogger("runner")


class OpError(Exception):
    """`shown`: what the Server may say of it outside its log, for an error whose text is not the harness's own."""

    def __init__(self, message: str, kind: str = "internal", shown: str = ""):
        super().__init__(message)
        self.kind = kind
        self.shown = shown


class Project:
    """The fields of the daemon's Project that harness.projects uses."""

    def __init__(self, repo: str, base_branch: str = "", name: str = ""):
        self.repo, self.base_branch, self.name = repo, base_branch, name or repo


class Executor:
    def __init__(self, workspaces: Path, repo_roots: list, profile: Path | None, home: Path,
                 shell: str = "/bin/bash", min_free_gb: float = 10, server: str = ""):
        self.workspaces = resolve_path(workspaces)
        self.repo_roots = [resolve_path(Path(r).expanduser()) for r in repo_roots]
        self.profile_template = profile.read_text(encoding="utf-8") if profile else None
        if self.profile_template is not None and self.profile_template.count("\n{{NETWORK}}") != 1:
            raise ValueError(f"{profile} needs exactly one {{{{NETWORK}}}} placeholder line")
        self.home = home
        self.shell = shell
        self.min_free_gb = min_free_gb
        self.server = server.rstrip("/")
        self.lock = threading.Lock()
        self.procs: dict = {}      # request id -> Popen
        self.proc_sessions: dict = {}  # request id -> session id
        self.seeding: set = set()  # session ids whose tools directory this runner has started seeding
        self.cancelled: set = set()  # request ids cancelled before their process started

    # helpers
    def workspace(self, sid: str, create: bool = False) -> Path:
        if not SESSION_RE.match(sid or ""):
            raise OpError(f"bad session id {sid!r}")
        ws = self.workspaces / sid
        if create:
            ws.mkdir(parents=True, exist_ok=True)
        return ws

    def tmp_base(self) -> Path:
        """The runner's private base for session temp directories (0700, ours), under the per-user temp area the
        sandbox profile allows writes to. Session directories are named by session id, so a restarted runner
        finds the ones its predecessor left."""
        uid = os.getuid() if hasattr(os, "getuid") else 0
        base = Path(tempfile.gettempdir()) / f"harness-runner-{uid}"
        base.mkdir(mode=0o700, exist_ok=True)
        self.check_private(base)
        return base

    @staticmethod
    def check_private(path: Path) -> None:
        if path.is_symlink() or not path.is_dir():
            raise OpError(f"{path} isn't a plain directory",
                          shown="the runner's folder for temporary files isn't a plain directory")
        if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
            raise OpError(f"{path} isn't owned by this user",
                          shown="the runner's folder for temporary files belongs to another user")

    def tmpdir(self, sid: str) -> Path:
        """The session's own TMPDIR, <private base>/<session id>, created with mode 0700 so other users and sessions
        can't read it or plant files in it. It lasts until the workspace is discarded or cleaned up, across runner
        restarts. The first call also starts seeding the session's tools directory in the background."""
        if not SESSION_RE.match(sid or ""):
            raise OpError(f"bad session id {sid!r}")
        with self.lock:
            path = self.tmp_base() / sid
            path.mkdir(mode=0o700, exist_ok=True)
            self.check_private(path)
            seed = sid not in self.seeding and not os.path.lexists(self.tools_dir(sid))
            if seed:
                self.seeding.add(sid)
        if seed:
            threading.Thread(target=self.seed_tools, args=(sid,), name=f"seed-{sid}", daemon=True).start()
        return path

    def tools_dir(self, sid: str) -> Path:
        """The session's Gradle and Maven homes, next to its TMPDIR. Commands can use it but, like the TMPDIR, can't
        replace it with a link: the directory holding both is off limits to the sandbox."""
        return self.tmp_base() / f"{sid}{TOOLS_SUFFIX}"

    def seed_tools(self, sid: str) -> None:
        """Copy the owner's build tool downloads into a staging directory, then rename it to the session's tools
        directory in one step (a rename never follows or replaces a link or a directory already there). It runs
        in the background, so no command waits for it; a build in the first moments of a session may download
        what it needs instead."""
        base = self.tmp_base()
        staging = base / f"{STAGING_PREFIX}{sid}-{uuid.uuid4().hex[:8]}"
        try:
            staging.mkdir(mode=0o700)
            self.seed_tool_homes(staging)
            with self.lock:
                if sid not in self.seeding:  # the session was removed meanwhile
                    return
                staging.rename(self.tools_dir(sid))
        except OSError as e:
            log.info("session %s keeps its own Gradle and Maven homes: %s", sid, e)
        finally:
            if staging.exists():
                remove_tree(staging)

    def sweep_tmp(self) -> None:
        """Remove what a previous runner left half done: staging and removal directories, and tools directories of
        sessions whose TMPDIR is gone."""
        base = self.tmp_base()
        for child in base.iterdir():
            name = child.name
            orphan = name.endswith(TOOLS_SUFFIX) and not (base / name[:-len(TOOLS_SUFFIX)]).exists()
            if (name.startswith((STAGING_PREFIX, REMOVING_PREFIX)) or orphan) and not child.is_symlink():
                remove_tree(child)

    def drop_tmpdir(self, sid: str) -> None:
        if not SESSION_RE.match(sid or ""):
            raise OpError(f"bad session id {sid!r}")
        doomed = []
        with self.lock:  # move them aside under the lock; deleting large trees mustn't hold up other sessions
            for path in (self.tmp_base() / sid, self.tools_dir(sid)):
                if os.path.lexists(path):
                    doomed.append(path.with_name(f"{REMOVING_PREFIX}{path.name}-{uuid.uuid4().hex[:8]}"))
                    path.rename(doomed[-1])
            self.seeding.discard(sid)
        for path in doomed:
            if path.is_symlink():
                path.unlink()
            else:
                remove_tree(path)

    def project(self, params: dict) -> Project:
        repo = params.get("repo") or ""
        if not repo:
            raise OpError("this session has no repository")
        if not projects.is_url(repo):
            path = resolve_path(Path(repo).expanduser())
            if not any(path == root or path.is_relative_to(root) for root in self.repo_roots):
                raise OpError(f"{repo} isn't under an allowed project directory "
                              f"({', '.join(str(r) for r in self.repo_roots)}); see runner/config.json",
                              shown="the project's repository isn't under a directory that the runner may use; see "
                                    "runner/config.json there")
            repo = str(path)
        return Project(repo, params.get("base_branch") or "")

    def borrowing(self, op: str, p: dict):
        """For host git on session `p["session"]`: which repository its workspace borrows objects from, by the project
        and the kind of clone that the Server names (`op_prepare`)."""
        ws, repo = self.workspace(p["session"]), p.get("repo") or ""
        # Without the source git could not read the workspace, and the Changes view would be empty. A cleanup without a
        # repository runs no git.
        unnamed = "base_only" not in p if repo else op != "cleanup_workspace"
        if unnamed and (ws / ".git" / "objects" / "info" / "alternates").exists():
            raise OpError("the Server didn't say which repository this workspace borrows objects from: its project is "
                          "gone, or the Server is older than this runner", "git")

        def borrows() -> tuple[bytes, ...]:
            if not repo or p.get("base_only", True):
                return ()
            return projects.borrowed(self.project(p).repo, shared=True)
        return projects.session_workspace(ws, borrows)

    def disk(self) -> tuple[float, float]:
        self.workspaces.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.workspaces)
        return round(usage.free / 2**30, 1), round(usage.total / 2**30, 1)

    def free_gb(self) -> float:
        return self.disk()[0]

    def info(self) -> dict:
        free_gb, total_gb = self.disk()
        return {"version": VERSION, "protocol": CLIENT_PROTOCOLS["runner"],
                "python": platform.python_version(), "macos": platform.mac_ver()[0],
                "arch": platform.machine(), "free_gb": free_gb, "total_gb": total_gb,
                "workspaces": str(self.workspaces),
                "sandbox": self.profile_template is not None, "repo_roots": [str(r) for r in self.repo_roots],
                "last_update": update_status(self.home / ".agent-harness")}

    # dispatch
    def handle(self, rid: str, op: str, params: dict):
        fn = getattr(self, "op_" + op, None)
        if fn is None:
            raise OpError(f"unknown op {op!r} (runner version {VERSION}); redeploy the runner")
        try:
            if op in GIT_OPS:
                with self.borrowing(op, params):
                    return fn(params)
            return fn(rid, params) if op in RID_OPS else fn(params)
        except ToolError as e:
            raise OpError(str(e), "tool") from e
        except projects.GitError as e:
            raise OpError(str(e), "git", e.shown) from e
        except (OSError, UnicodeError) as e:
            raise OpError(f"{type(e).__name__}: {e}", "tool", projects.shown(e)) from e

    # tools
    def op_file(self, p: dict):
        if p["name"] not in FILE_TOOLS:
            raise OpError(f"not a file tool: {p['name']}")
        ws = self.workspace(p["session"], create=True)
        files = FileOps(ws, int(p.get("context_tokens") or 65536), prefixes=(str(ws), WORKSPACE),
                        read_lines=int(p.get("read_lines") or 400),
                        read_lines_max=int(p.get("read_lines_max") or 2000),
                        search_matches=int(p.get("search_matches") or 100),
                        search_matches_max=int(p.get("search_matches_max") or 500),
                        line_search=ProcessLineSearch)  # the Mac's Python has no time-limited regex engine
        if p.get("direct"):
            files.direct(p["args"].get("path"), DIRECT)
        return getattr(files, p["name"])(**p["args"])

    def op_file_bound(self, p: dict):
        """An approved write_file or edit_file: written only while the file is in its approved state, checked and
        written as one step."""
        ws = self.workspace(p["session"], create=True)
        files = FileOps(ws, int(p.get("context_tokens") or 65536), prefixes=(str(ws), WORKSPACE))
        return files.write_bound(p["name"], p["args"], p["binding"])

    def op_preview(self, p: dict):
        ws = self.workspace(p["session"], create=True)
        return FileOps(ws, 65536, prefixes=(str(ws), WORKSPACE)).preview_diff(p["name"], p["args"])

    def op_card(self, p: dict):
        """An approval card's diff and the binding it approves, from one read of the file."""
        ws = self.workspace(p["session"], create=True)
        diff, binding = FileOps(ws, 65536, prefixes=(str(ws), WORKSPACE)).approval_card(p["name"], p["args"])
        return [diff, binding]

    def op_size(self, p: dict):
        ws = self.workspace(p["session"])
        try:
            return dir_size(ws) if ws.exists() else 0
        except SizeUnknown as e:
            raise OpError(str(e), "size_unknown") from e

    def op_put_file(self, p: dict):
        raw = p.get("content_b64") or ""
        if not isinstance(raw, str) or not raw.strip():
            raise OpError("content_b64 is required", "tool")
        try:
            data = base64.b64decode(raw, validate=True)
        except ValueError as exc:  # binascii.Error is a ValueError
            raise OpError("content_b64 is not valid base64", "tool") from exc
        ws = self.workspace(p["session"], create=True)
        files = FileOps(ws, 65536, prefixes=(str(ws), WORKSPACE))
        return files.write_bytes(p.get("path") or "", data)

    def op_shell(self, rid: str, p: dict):
        ws = self.workspace(p["session"], create=True)
        return self.run_sandboxed(rid, p["session"], ws, p["command"], int(p.get("timeout", 120)),
                                  bool(p.get("network")))

    def op_git_clone(self, rid: str, p: dict):
        url = (p.get("url") or "").strip()
        if not HTTPS_URL_RE.fullmatch(url):
            raise OpError("url must be an https://... URL (local: repositories are only on the tower)", "tool")
        ws = self.workspace(p["session"], create=True)
        files = FileOps(ws, 65536, prefixes=(str(ws), WORKSPACE))
        # Only the repository's name loses its `.git`: a given `dest` is what the Server's policy decided on.
        dest = p.get("dest") or url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if p.get("direct"):
            files.direct(dest, DIRECT)
        target = files.resolve(dest)
        if target == files.root or target.exists() and any(target.iterdir()):
            raise OpError(f"destination already exists and is not empty: {files.rel(target)}", "tool")
        args = ["git", "clone"] + (["--branch", p["branch"]] if p.get("branch") else []) + ["--", url, files.rel(target)]
        out = self.run_sandboxed(rid, p["session"], ws, " ".join(_quote(a) for a in args), 600, network=True)
        if out["code"] != 0:
            raise OpError(f"git clone failed (exit {out['code']}): {out['output'][-2000:].strip()}", "tool")
        return f"cloned {url} into {files.rel(target)}"

    def op_update_client(self, _p: dict):
        if not self.server:
            raise OpError("runner has no configured server for updates")
        try:
            return apply_update(self.server, self.home / ".agent-harness", restart=False, home=self.home)
        except RuntimeError as exc:
            raise OpError(str(exc)) from exc

    def run_sandboxed(self, rid: str, sid: str, ws: Path, command: str, timeout: int, network: bool) -> dict:
        with self.lock:
            self.proc_sessions[rid] = sid  # cancel and kill_session see the request before its process starts
        try:
            return self._run_sandboxed(rid, sid, ws, command, timeout, network)
        finally:
            with self.lock:
                self.procs.pop(rid, None)
                self.proc_sessions.pop(rid, None)
                self.cancelled.discard(rid)

    def _run_sandboxed(self, rid: str, sid: str, ws: Path, command: str, timeout: int, network: bool) -> dict:
        tmp, tools = self.tmpdir(sid), self.tools_dir(sid)
        env = {"PATH": PATH, "HOME": str(self.home), "USER": os.environ.get("USER", ""),
               "LOGNAME": os.environ.get("USER", ""), "SHELL": self.shell, "LANG": "en_US.UTF-8", "TERM": "dumb",
               "TMPDIR": str(tmp), "GIT_TERMINAL_PROMPT": "0", "HARNESS_SESSION": sid,
               "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PYTHONDONTWRITEBYTECODE": "1",
               # ~/.gradle, ~/.m2 and ~/.cache are read-only in the sandbox: builds write to the session's own
               # directories, which start with copies of the owner's Gradle and Maven downloads.
               "GRADLE_USER_HOME": str(tools / "gradle"), "GRADLE_RO_DEP_CACHE": str(self.home / ".gradle" / "caches"),
               "MAVEN_OPTS": f"-Dmaven.repo.local={tools / 'm2' / 'repository'}", "MAVEN_USER_HOME": str(tools / "m2"),
               "XDG_CACHE_HOME": str(tmp / "cache")}
        argv = [self.shell, "-c", command]
        if self.profile_template is not None:
            profile = self.profile_template.replace("\n{{NETWORK}}", "\n" + ("" if network else OFFLINE_RULES))
            argv = ["/usr/bin/sandbox-exec", "-p", profile, "-D", f"WORKSPACE={ws}",
                    "-D", f"WORKSPACES={self.workspaces}", "-D", f"SESSION_TMP={tmp.resolve()}",
                    "-D", f"SESSION_TOOLS={tmp.parent.resolve() / tools.name}", "-D", f"TMP_BASE={tmp.parent.resolve()}",
                    "-D", f"HOME={self.home}"] + argv
        with self.lock:
            if rid in self.cancelled:
                return {"code": -signal.SIGTERM, "output": "[cancelled before it started]"}
            proc = subprocess.Popen(argv, cwd=str(ws), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=os.name == "posix")
            self.procs[rid] = proc
        stdout = cast(io.BufferedReader, proc.stdout)
        kept = CappedStream(OUTPUT_CAP)     # the start and the real end, however much comes between

        def pump() -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            # read1 takes what has come: read would wait for a full block, and a child that holds the pipe never ends it.
            for block in iter(lambda: stdout.read1(65536), b""):
                kept.feed(decoder.decode(block))
            kept.feed(decoder.decode(b"", final=True))

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)  # monotonic: time asleep doesn't count
        except subprocess.TimeoutExpired:
            timed_out = True
            self.kill(proc)
        finally:
            self.end_group(proc)
        reader.join(timeout=10)
        output = kept.get()
        code = proc.returncode
        if timed_out:
            code = 124
            output += f"\n{TIME_OUT_NOTE}{timeout}s]"
        elif code is not None and code < 0:
            output += f"\n[killed by signal {-code}]"
        return {"code": code, "output": output}

    @staticmethod
    def kill(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name == "posix":
                signal_group(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, ProcessLookupError, PermissionError):
            try:
                signal_group(proc.pid, signal.SIGKILL) if os.name == "posix" else proc.kill()
            except (ProcessLookupError, PermissionError):
                pass

    def seed_tool_homes(self, staging: Path) -> None:
        """Copy the owner's Gradle wrapper distributions, provisioned JDKs and gradle.properties, and Maven
        repository and wrapper distributions into `staging` (which no sandboxed command can reach), so ./gradlew, mvn
        and ./mvnw work offline with any version. The tools write lock and status files next to them, and the
        originals stay read-only to the sandbox."""
        for home_dir, entries, session_dir in TOOL_SEEDS:
            for rel in entries:
                src, dst = self.home / home_dir / rel, staging / session_dir / rel
                if src.is_symlink() or not src.exists():
                    continue
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.is_dir():
                        clone_tree(src, dst)
                    else:
                        shutil.copyfile(src, dst)
                except (OSError, subprocess.SubprocessError) as e:
                    log.warning("couldn't copy ~/%s/%s for a session: %s", home_dir, rel, e)
                    # No half copy: the tool then downloads what it needs instead of using a broken tree.
                    if dst.is_dir() and not dst.is_symlink():
                        remove_tree(dst)
                    else:
                        dst.unlink(missing_ok=True)

    @staticmethod
    def end_group(proc: subprocess.Popen) -> None:
        """Stop whatever the command left running in its process group (background jobs, nohup children), so
        nothing from one command keeps running into the next or into the runner's host-side git."""
        if not hasattr(os, "killpg") or proc.poll() is None:
            return
        try:
            signal_group(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def op_cancel(self, p: dict):
        rid = p["request_id"]
        with self.lock:
            proc = self.procs.get(rid)
            pending = proc is None and rid in self.proc_sessions
            if pending:
                self.cancelled.add(rid)
        if proc:
            self.kill(proc)
        return bool(proc) or pending

    def op_kill_session(self, p: dict):
        with self.lock:
            rids = [r for r, s in self.proc_sessions.items() if s == p["session"]]
            procs = [self.procs[r] for r in rids if r in self.procs]
            self.cancelled.update(r for r in rids if r not in self.procs)
        for proc in procs:
            self.kill(proc)
        return len(rids)

    # git projects (outside the sandbox, with the user's git setup)
    def op_prepare(self, p: dict):
        project = self.project(p)
        if self.free_gb() < self.min_free_gb:
            raise OpError(f"only {self.free_gb()} GB free on the MacBook (minimum {self.min_free_gb} GB)")
        ws = self.workspace(p["session"], create=True)
        # --shared: the clone borrows the source's objects (no copy on a full disk). The sandbox can't write to the
        # source, and the session branch is fetched back into it after every run. An App session (`base_only`)
        # gets only the base branch and its objects instead.
        base_only = bool(p.get("base_only"))
        return projects.prepare(project, ws, p["session"], shared=not base_only and not projects.is_url(project.repo),
                                base_only=base_only)

    def op_refresh_origin(self, p: dict):
        said = projects.refresh_origin(self.project(p), self.workspace(p["session"]), p.get("base_branch") or "",
                                       projects.branch_name(p["session"]))
        return {"shown": said} if said and p.get("shown") else said     # an older Server takes the text alone

    def op_save_branch(self, p: dict):
        project, ws, sid = self.project(p), self.workspace(p["session"]), p["session"]
        step = functools.partial(projects.when_there_is_room, iter(projects.ROOM_WAITS))
        saved = step(projects.save_work, ws, f"Uncommitted work at the end of a run (session {sid})")
        published = step(lambda: projects.publish_local(project, ws, p["branch"], last_saved=p.get("saved") or ""))
        return {**saved, "published": bool(published), "head": step(projects.head, ws)[:12], "saved": published[:12],
                **projects.saved_commits(ws, p["base_commit"])}

    def op_changes(self, p: dict):
        ws = self.workspace(p["session"])
        if not ws.exists():
            return {"repos": [], "removed": True}
        return workspace_changes(ws, p.get("base_commit") or None)

    def op_merge(self, p: dict):
        project, ws, sid = self.project(p), self.workspace(p["session"]), p["session"]
        self._review_head(ws, sid, {**p, "action": "merge"})
        try:
            result = projects.merge(project, ws, sid, p["branch"], p["base_branch"], p["title"],
                                    source_ref=p["expect_head"], last_saved=p.get("saved") or "",
                                    start=p.get("base_commit") or "",      # an older Server doesn't send it
                                    may=lambda: projects.check_on_branch(ws, p["branch"], "merge"))
        except projects.GitError as e:
            if not e.saved or "saved" not in p:     # a Server that keeps no record of it takes the error as such
                raise
            result = {"merged": False, "message": "", "error": str(e), "shown": e.shown, "saved": e.saved[:12]}
        result["head"] = p["expect_head"]
        return result

    def op_push(self, p: dict):
        project, ws, sid = self.project(p), self.workspace(p["session"]), p["session"]
        self._review_head(ws, sid, {**p, "action": "push"})
        return {"message": projects.push(project, ws, p["branch"], source_ref=p["expect_head"]),
                "head": p["expect_head"]}

    @staticmethod
    def _review_head(ws: Path, sid: str, p: dict) -> None:
        """Refuse to publish `expect_head`, the scanned commit, unless the workspace is on the session's branch and that
        branch is at this commit. This commit itself is then published, also when the agent commits in the meantime."""
        changed = OpError("the branch changed; review again", "head_changed")
        if not p.get("expect_head"):
            raise changed
        projects.check_on_branch(ws, p["branch"], p["action"])      # the snapshot would commit on another branch
        projects.snapshot(ws, f"Work in progress from session {sid}")
        with projects.shared_reads():       # both from one copy of the refs
            projects.check_on_branch(ws, p["branch"], p["action"])
            tip = projects.git(ws, "rev-parse", "--verify", "-q", f"refs/heads/{p['branch']}^{{commit}}", check=False,
                               read_only=True).out.strip()
        if tip != p["expect_head"]:
            raise changed

    def op_scan_input(self, p: dict):
        """No scanner on the runner: send a complete bounded snapshot to the tower. For a merge or a push the Server names
        the `action`, and the session's `branch` has to be checked out; the answer repeats it, or says why it was
        `refused`."""
        ws, sid = self.workspace(p["session"]), p["session"]
        checked = {"branch": p["branch"]} if p.get("action") else {}    # an older Server names none: publishing checks it
        if checked:
            try:
                projects.check_on_branch(ws, p["branch"], p["action"])
            except projects.OffBranch as e:
                return {"refused": e.shown}
        if p.get("snapshot", True):
            projects.snapshot(ws, f"Work in progress from session {sid}")
        head = projects.head(ws)
        diffs = [{k: v for k, v in d.items() if k != "repo"}
                 for d in repo_diffs(ws, p.get("base_commit") or None, strict=True, net=bool(p.get("net")))]
        data = {"head": head, "diffs": diffs, "covers": list(SCAN_COVERS), **checked}
        if (sum(len(d["commits"]) for d in diffs) > MAX_SCAN_COMMITS
                or len(json.dumps(data).encode("utf-8")) > MAX_DIFF_CHARS):
            return {"unavailable": True, "message": "the scan input exceeds the runner limit"}
        if projects.head(ws) != data["head"] or any(d["head"] != data["head"] for d in diffs if d["path"] == "."):
            raise OpError("the branch changed; review again", "head_changed")
        return data

    def op_secret_published(self, p: dict):
        ws = self.workspace(p["session"])
        path = p["path"]
        repo = resolve_path(ws / path)
        if not repo.is_relative_to(ws.resolve()):
            raise OpError("repository path is outside the workspace")
        return published(repo, p["commit"], p["tips"])

    def op_discard(self, p: dict):
        self.op_kill_session(p)
        project = self.project(p)
        projects.discard(project, p["branch"])
        ws = self.workspace(p["session"])
        remove_tree(ws)
        projects.erase_unfinished_clones(ws, p["session"])
        self.drop_tmpdir(p["session"])
        return {"head": ""}

    def op_cleanup_workspace(self, p: dict):
        """Remove a session's workspace, or say why it stays: it holds work that exists only there, or git can't
        tell."""
        ws, sid = self.workspace(p["session"]), p["session"]
        if ws.exists() and p.get("base_commit"):
            project = self.project(p) if p.get("repo") else None
            merged = (p.get("saved") or "") if p.get("review") == "merged" else ""
            reason = projects.reason_to_keep(project, ws, sid, p["branch"], p["base_commit"], merged)
            if reason:
                return {"removed": False, "reason": reason}
        if ws.exists():
            remove_tree(ws)
        projects.erase_unfinished_clones(ws, sid)
        self.drop_tmpdir(sid)
        return {"removed": True}


def clone_tree(src: Path, dst: Path) -> None:
    """Copy a directory tree without following links. On macOS, `cp -c` makes APFS copy-on-write clones, so even
    large trees cost no time or space, and changes to the copy never reach the original."""
    if sys.platform == "darwin":
        subprocess.run(["/bin/cp", "-cR", str(src), str(dst)], check=True, capture_output=True, timeout=300)
    else:
        shutil.copytree(src, dst, symlinks=True)


def signal_group(pid: int, sig: int) -> None:
    """os.killpg for a command's process group. No Popen child has pid 0 or 1, and signalling either would reach far
    beyond the command: group 0 is the runner's own, and killpg(1) is kill(-1), every process the user may signal.
    Those are logged and refused."""
    if pid <= 1:
        log.error("refusing to signal process group %s", pid)
        return
    os.killpg(pid, sig)


def git_temp_root(home: Path) -> Path:
    """Where host-side git keeps its isolation directories: under runner/, which the sandbox profile denies, so a
    sandboxed command can't plant hooks or config in them."""
    return home / ".agent-harness" / "runner" / "tmp"


def _quote(arg: str) -> str:
    return shlex.quote(arg)


class ResultTooLarge(Exception):
    """A result over the Server's limit for one."""


class Client:
    def __init__(self, server: str, name: str, token: str):
        self.base = f"{server.rstrip('/')}/runners/{name}"
        self.token = token

    def post(self, path: str, body: dict, timeout: float) -> dict:
        data = json.dumps(body).encode("utf-8")
        if path == "/results" and len(data) > RUNNER_RESULT_BYTES:
            # Not sent: the Server refuses it unread, and may close the connection before its answer can be read.
            raise ResultTooLarge(f"{len(data)} bytes")
        req = urllib.request.Request(self.base + path, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self.token}",
            "X-Agent-Harness-Client": f"runner/{CLIENT_PROTOCOLS['runner']}",
            "User-Agent": f"agent-harness-runner/{VERSION}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


class Runner:
    def __init__(self, client: Client, executor: Executor):
        self.client = client
        self.executor = executor
        self.instance = uuid.uuid4().hex
        self.inflight: dict = {}
        self.results: OrderedDict = OrderedDict()  # recent results, to answer a redelivered request
        self.handed_off: set = set()  # update requests whose hand-off to launchd was scheduled
        self.handoffs_tried: set = set()  # owed hand-overs this process started a helper for
        self.handoff_at: float | None = None  # when it started the last one
        self.update_asked_at: float | None = None  # when the server last handed out an update request
        self.lock = threading.Lock()
        self.caffeinate: subprocess.Popen | None = None
        self.stopping = threading.Event()

    def keep_awake(self, on: bool) -> None:
        running = self.caffeinate is not None and self.caffeinate.poll() is None
        if on and not running:
            # -i: no idle sleep while an agent task runs (closing the lid still sleeps). -w: ends with the runner.
            self.caffeinate = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            log.info("keeping the Mac awake while a task runs")
        elif not on and running:
            self.caffeinate.terminate()
            self.caffeinate = None
            log.info("task idle; the Mac may sleep again")

    def post_result(self, payload: dict) -> bool:
        """Post a result until the server takes it (True), refuses it, or the time for it is up (False). Raises
        ResultTooLarge for one over the limit."""
        delay = 1.0
        deadline = time.monotonic() + 24 * 3600
        while not self.stopping.is_set() and time.monotonic() < deadline:
            try:
                self.client.post("/results", payload, timeout=120)
                return True
            except urllib.error.HTTPError as e:
                if e.code == 413:
                    raise ResultTooLarge("refused: HTTP 413") from e
                if e.code in (400, 404, 422):
                    log.exception("result %s refused: HTTP %s", payload["id"], e.code)
                    return False
                log.warning("posting result %s failed: HTTP %s", payload["id"], e.code)
            except (OSError, ValueError) as e:
                log.warning("posting result %s failed: %s", payload["id"], e)
            time.sleep(delay)
            delay = min(30.0, delay * 2)
        return False

    def deliver(self, op: str, payload: dict) -> bool:
        """Post a request's result; True once the server has an answer. One that is too large is replaced, in memory
        too, by a small failure that names the limit: posted again it would only be refused again."""
        try:
            return self.post_result(payload)
        except ResultTooLarge as e:
            log.warning("result %s (%s) is too large: %s", payload["id"], op, e)
        if op == "update_client" and payload["ok"]:
            return False  # an installed update is never reported as a failure
        failure = {"id": payload["id"], "ok": False, "kind": "tool", "error": (
            f"the request ran, but its result is too large to send: a runner's result may be at most "
            f"{RUNNER_RESULT_BYTES // 2**20} MiB. Ask for less at a time")}
        with self.lock:
            self.results[payload["id"]] = failure
        try:
            return self.post_result(failure)
        except ResultTooLarge as e:
            log.warning("the failure for result %s is refused as too large as well: %s", payload["id"], e)
            return False

    def answer(self, op: str, payload: dict) -> None:
        """Post a request's result, new or remembered. An installed update replaces this process, once, and only after
        the server has its result: until then the server would report a restart instead of the update."""
        if not self.deliver(op, payload) or op != "update_client" or not payload["ok"]:
            return
        with self.lock:
            if payload["id"] in self.handed_off:
                return
            self.handed_off.add(payload["id"])
        value = payload.get("value") if isinstance(payload.get("value"), dict) else {}
        self.hand_over(bool(value.get("plist_changed", True)))

    def hand_over(self, definition_changed: bool) -> None:
        """Start the helper that has launchd replace this process. If it can't start, the hand-over stays owed."""
        base = self.executor.home / ".agent-harness"
        plist = self.executor.home / "Library" / "LaunchAgents" / "dev.agent-harness.runner.plist"
        previous = base / "runner" / "previous-plist"
        owed = owed_handoff(base)
        tried = {repr(owed.get("at"))} if owed is not None else set()
        with self.lock:
            self.handoff_at = time.monotonic()
            self.handoffs_tried |= tried
        try:
            schedule_launchd_handoff(
                plist,
                definition_changed=definition_changed,
                previous_plist=previous if previous.is_file() else None,
                base=base,
                python=sys.executable,
                app_dir=base / "runner" / "app",
            )
        except OSError:
            log.exception("the installed update can't replace the runner yet; trying again after a later poll")
            with self.lock:
                self.handoff_at = None
                self.handoffs_tried -= tried

    def handing_over(self) -> bool:
        """Launchd is about to replace this process: new requests are for the next one."""
        return self.handoff_at is not None and time.monotonic() - self.handoff_at < HANDOFF_SECONDS

    def settle_handoff(self, poll_started: float) -> None:
        """After an accepted poll: hand over to an installed update whose result the server no longer asks for (it
        gave up or restarted, or this process did). The server would have repeated the request in a poll that began
        REPEAT_SECONDS after it last handed it out. Nobody waits for this one, so it cuts no running request short."""
        owed = owed_handoff(self.executor.home / ".agent-harness")
        if owed is None:
            return
        with self.lock:
            if (self.inflight or repr(owed.get("at")) in self.handoffs_tried
                    or self.update_asked_at is not None and poll_started - self.update_asked_at < REPEAT_SECONDS):
                return
        log.info("handing over to the installed update; the server no longer asks for its result")
        self.hand_over(owed["plist_changed"])

    def work(self, req: dict) -> None:
        rid, op, params = req["id"], req["op"], req.get("params") or {}
        started = time.monotonic()
        try:
            value = self.executor.handle(rid, op, params)
            payload = {"id": rid, "ok": True, "value": value}
        except OpError as e:
            payload = {"id": rid, "ok": False, "error": str(e), "kind": e.kind, "shown": e.shown}
        except Exception as e:  # noqa: BLE001
            log.exception("request %s (%s) crashed", rid, op)
            payload = {"id": rid, "ok": False, "error": f"runner error: {type(e).__name__}: {e}", "kind": "internal"}
        log.info("%s %s %s in %.1fs", rid, op, "ok" if payload["ok"] else f"failed ({payload.get('kind')})",
                 time.monotonic() - started)
        with self.lock:
            self.results[rid] = payload
            while len(self.results) > 200:
                self.results.popitem(last=False)
        try:
            self.answer(op, payload)
        finally:
            with self.lock:
                self.inflight.pop(rid, None)

    def poll_once(self, delay: float) -> tuple[dict | None, float, float]:
        """One poll. Returns (response or None, seconds to sleep before the next poll, next backoff delay)."""
        try:
            resp = self.client.post("/poll", {"instance": self.instance, "inflight": self.inflight_ids(),
                                              "info": self.executor.info()}, timeout=POLL_TIMEOUT)
            return resp, 0.0, 1.0
        except urllib.error.HTTPError as e:
            refused = e.code in (401, 404)  # a wrong token is a 404, as an unknown name is; a 401 from older Servers
            log.warning("poll refused: HTTP %s%s", e.code, " (check the token and the runner's name)" if refused else "")
            return None, 60 if refused else delay, min(30.0, delay * 2)
        except (OSError, ValueError) as e:  # offline, daemon restarting, just woke up
            log.info("poll failed: %s", e)
            return None, delay, min(30.0, delay * 2)

    def inflight_ids(self) -> list:
        with self.lock:
            return list(self.inflight)

    def dispatch(self, req: dict) -> None:
        rid = req["id"]
        with self.lock:
            if req["op"] == "update_client":
                self.update_asked_at = time.monotonic()
            if rid in self.inflight:
                return
            cached = self.results.get(rid)
            if cached is None:
                if self.handing_over():
                    log.info("not taking request %s: an installed update is replacing this process", rid)
                    return
                self.inflight[rid] = req
        if cached is not None:
            threading.Thread(target=self.answer, args=(req["op"], cached), daemon=True).start()
        else:
            threading.Thread(target=self.work, args=(req,), name=f"req-{rid}", daemon=True).start()

    def loop(self) -> None:
        log.info("runner %s (instance %s) polling %s", VERSION, self.instance[:8], self.client.base)
        delay = 1.0
        while not self.stopping.is_set():
            if self.handing_over():
                time.sleep(1.0)
                continue
            started = time.monotonic()
            resp, sleep_for, delay = self.poll_once(delay)
            if resp is None:
                time.sleep(sleep_for)
                continue
            self.keep_awake(bool(resp.get("keep_awake")))
            for req in resp.get("requests", []):
                self.dispatch(req)
            self.settle_handoff(started)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    home = Path.home()
    config_path = Path(os.environ.get("HARNESS_RUNNER_CONFIG") or home / ".agent-harness/runner/config.json")
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    executor = Executor(
        workspaces=Path(cfg.get("workspaces") or home / ".agent-harness/workspaces").expanduser(),
        repo_roots=cfg.get("repo_roots") or [str(home / "Projects")],
        profile=None if cfg.get("sandbox") is False else APP_DIR / "sandbox.sb",
        home=home, min_free_gb=float(cfg.get("min_free_gb", 10)))
    executor.server = cfg["server"]
    executor.sweep_tmp()
    projects.TEMP_ROOT = git_temp_root(home)
    runner = Runner(Client(cfg["server"], cfg.get("name", "macbook"), cfg["token"]), executor)

    def stop(signum, frame):
        runner.stopping.set()
        with runner.executor.lock:
            procs = list(runner.executor.procs.values())
        for proc in procs:
            Executor.kill(proc)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    runner.loop()


if __name__ == "__main__":
    main()
