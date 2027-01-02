"""Per-turn workspace checkpoints (#261): snapshot, rewind and fork.

A checkpoint is a commit in a private bare repository that lives beside the account's workspaces, never inside
the workspace or the sandbox mount, so an agent cannot read, rewrite or delete it. The snapshot is built host-side
with a throwaway `GIT_INDEX_FILE`: the agent's branch, index and staging area are never touched. The same
mechanism serves git projects and scratch workspaces. Commits sit on the hidden ref
`refs/harness/checkpoints/<session>/<turn>` and are never pushed (review pushes only the session branch).

What a rewind restores: every file `git add -A` would see (tracked, untracked, deleted), and every file that the workspace's
own repository tracks, also when a rule names it: git ignores no tracked file (#1383). Files that are ignored and not tracked
(virtualenvs, build output) are neither snapshotted nor removed; a rewind after which git would no longer ignore one of
them is refused, since the next save would commit it. The snapshot's message has their names (`_IGNORED`), so that a rewind
can tell a file that was there then from one that is new. Without that line a snapshot is from before #1383, or there were too
many names, or git's index couldn't be read: it may lack tracked files, and a rewind to it is refused where that matters. A file
that is there when a rewind writes it again keeps who can read and write it; git only knows who can run it. What only
`.git/info/exclude` or a `core.excludesFile` names counts as any other file, here and in a save, which goes by the host user's
own one. A repository nested in the workspace (a clone)
is snapshotted as its plain files, never its own .git: restoring a checkpoint that has the clone brings its files
back without their history, and rewinding to before the clone removes its directory, .git and ignored files included. For git
projects the session branch is also reset to the HEAD recorded with the checkpoint; a HEAD that was detached then
is detached again at that commit, and no branch moves. Anything outside the workspace (installed packages,
processes, images already written to artifacts) is not rewound. A merge, cherry-pick or revert that was open is ended
(`projects.put_open_state`), also when it was open at the checkpoint; what `git merge --autostash` had put aside is dropped.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from itertools import accumulate, islice
from pathlib import Path

from . import projects
from .projects import GITLINK, GitError, Refusal, _why, ending, git_could_not, index_entries, named

log = logging.getLogger("harness.checkpoints")

CAP = 50                      # visible checkpoints kept per session
MUTATING_TOOLS = ("run_shell", "write_file", "edit_file", "git_clone", "apply_delegated_edit")
# The run fields a turn writes (update_state, update_notes) that the next turn reads (`new_run` carries them, and
# compaction re-injects them): a checkpoint keeps them with its context, and rewind and fork restore them.
TURN_RUN_KEYS = ("state", "notes")
# A run field set when a rewind restored the files but could neither record itself nor put the files back: the
# workspace no longer matches the context, so a send is refused until a rewind succeeds (which clears it).
UNSETTLED = "rewind_unsettled"
REF_PREFIX = "refs/harness/checkpoints"
UNDO_PREFIX = "refs/harness/rewind-undo"     # the workspace as it was before a rewind, while that rewind runs
STAGE_PREFIX = "refs/harness/staged"         # a new checkpoint until its database record commits
REPLACED_PREFIX = "refs/harness/replaced"    # a rewound-past checkpoint a new one of its turn replaces, until then
_LOOK_MOST, _LOOK_SECONDS, _LOOK_AT_ONCE = 20_000, 20, 500    # how far a rewind looks for ignored files that lose their rule
_EMPTY = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"     # the id of an empty file, in an index that is only asked for names
# The last line of a snapshot's message, a JSON list: what was ignored and not tracked then, and behind a "/" what was tracked
# and missing in a folder that was ignored as a whole. There is none when it would be longer than this.
_IGNORED, _NAMES_MOST, _LINE_MOST = "Ignored: ", 20_000, 1_000_000
_INDEX_LOCKS: dict[str, threading.Lock] = {}     # one staging at a time per store: they share its folder


@dataclass
class Plan:
    """The file operations of one restore: `tree` to reach from `current`."""
    tree: str
    current: str
    dirs: list[str]          # nested repositories to remove whole
    extra: list[str]         # files to remove
    changed: list[str]       # files to write
    aside: dict[str, Path] = field(default_factory=dict)    # those of `dirs` that a restore took away, and where they are
    left: set[str] = field(default_factory=set)     # files that stay although `tree` lacks them
    undoes: "Plan | None" = None    # the plan that this one takes back; what is left to do is looked up then
    modes: dict[str, int] = field(default_factory=dict)     # what a restore found: kind and permissions (`st_mode`)

    def back(self) -> "Plan":
        """The plan for `restore` that takes this one back, however far it got."""
        return Plan(self.current, self.tree, [], [], [], undoes=self)


def index_stats(raw: bytes) -> tuple[int, int]:
    """(entries, total file bytes) of a git index. Bytes are summed for the version 2/3 layout git writes by
    default; another version reports 0 bytes."""
    if len(raw) < 12 or raw[:4] != b"DIRC":
        return 0, 0
    return int.from_bytes(raw[8:12], "big"), sum(size for _, size, _ in index_entries(raw))


def ref_name(sid: str, turn: int) -> str:
    return f"{REF_PREFIX}/{sid}/{turn}"


def eligible(s: dict) -> bool:
    """Tower sessions with a workspace on disk. Mac Runner sessions are out of scope (the protocol has no snapshot ops)."""
    return (s.get("target") == "tower" and s.get("kind", "agent") == "agent" and not s.get("workspace_removed")
            and Path(s["workspace"]).is_dir())


class Store:
    """The checkpoint repository of one session: `<base>/repo.git` plus gzipped model contexts."""

    def __init__(self, base: Path):
        self.base = Path(base)
        self.repo = self.base / "repo.git"
        self.contexts = self.base / "context"
        self.files = self.bytes = 0   # what the last snapshot holds, for its trace span

    # git plumbing -----------------------------------------------------------------------------------------------
    def _git(self, workspace: Path | None, index: Path | None, *args: str, input_: str | None = None,
             check: bool = True, umask: int = -1) -> projects.GitResult:
        """Always lossless: a name that isn't UTF-8, or has a carriage return, is read and passed on as it is."""
        env = projects._isolate_env()
        env.update({"GIT_DIR": str(self.repo), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": projects.AGENT_NAME, "GIT_AUTHOR_EMAIL": projects.AGENT_EMAIL,
                    "GIT_COMMITTER_NAME": projects.AGENT_NAME, "GIT_COMMITTER_EMAIL": projects.AGENT_EMAIL})
        if workspace is not None:
            env["GIT_WORK_TREE"] = str(workspace)
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        flags = ["-c", "core.autocrlf=false", "-c", "core.fsmonitor=", "-c", "core.longpaths=true",
                 "-c", "core.quotepath=off", "-c", "core.safecrlf=false", "-c", "gc.auto=0"]
        return projects._run(flags + list(args), check=check, input_=input_, env=env,
                             cwd=str(workspace) if workspace is not None else None, own_index=index,
                             lossless=True, umask=umask)

    def _ref(self, ref: str) -> str:
        """The id that `ref` holds, '' when there is no such ref. GitError when git can't tell, as `projects.yes_or_no`
        has it for a workspace: only exit code 1 without a message is a no, and only when no file is there, since git
        says the same of a file of a ref that it can't open, and of a link that leads nowhere."""
        read = self._git(None, None, "rev-parse", "--verify", "-q", ref, check=False)
        if read.code != 0 and (read.code != 1 or read.err.strip()):
            raise GitError(f"git could not read {ref} (exit code {read.code}): {ending(read.err, most=300)}",
                           shown="git could not read the checkpoints of this session")
        if read.code != 0 and self._ref_file(ref):
            raise GitError(f"git could not read the file of {ref}", shown="git could not read the checkpoints of this session")
        return read.out.strip()

    def _ref_file(self, ref: str) -> bool:
        """Whether something other than a folder is where git keeps the ref, or nobody can say so."""
        try:
            return not stat.S_ISDIR(os.lstat(self.repo / ref).st_mode)
        except OSError as e:
            return e.errno not in (errno.ENOENT, errno.ENOTDIR)

    def init(self) -> None:
        if (self.repo / "HEAD").exists():
            return
        self.base.mkdir(parents=True, exist_ok=True)
        self.contexts.mkdir(parents=True, exist_ok=True)
        projects._run(["init", "--bare", "-q", str(self.repo)], env=projects._isolate_env())

    def _lock(self) -> threading.Lock:
        return _INDEX_LOCKS.setdefault(str(self.base), threading.Lock())

    def _tree_of(self, workspace: Path, index: Path, also: set[str]) -> tuple[str, list[str], list[str]]:
        """The workspace's tree and its nested repositories, staged into an `index` of the caller's own; and those of the files
        `also` that a rule names. They are in the tree too, if they are there."""
        with self._lock():      # a snapshot removes the private copies it finds
            tree, _, _, nested = self._build(workspace, index)
            hidden = self._add_hidden(workspace, index, also)
            if hidden:
                tree = self._git(workspace, index, "write-tree").out.strip()
        return tree, nested, hidden

    def _add_hidden(self, workspace: Path, index: Path, also: set[str]) -> list[str]:
        """Add those of the files `also` to a staged `index` that it lacks because a rule names them; returns them."""
        staged = {path for _, _, path in index_entries(index.read_bytes())} if also and index.is_file() else set()
        lacks = sorted(path for path in also - staged if _is_file(workspace, path))
        if not lacks:
            return []
        # Only what a rule names. On a disk that takes `A` and `a` for one name, a file can be staged by its other name.
        look = index.with_name(f"{index.name}.look")
        look.unlink(missing_ok=True)
        self._name_in(workspace, look, lacks)
        hidden = self._names(self._git(workspace, look, "ls-files", "-c", "-i", "-z", "--exclude-standard").out)
        if hidden:
            self._add(workspace, index, hidden, index.parent)
        return hidden

    def _build(self, workspace: Path, index: Path, inside: str = "") -> tuple[str, int, int, list[str]]:
        """Stage the workspace into `index` and write its tree: (tree, files, bytes, nested repository paths).
        A repository nested in the workspace (a clone) is staged as its plain files, recursively, where git alone
        records a gitlink or refuses one with no commit yet. The nested repository's own .git is never stored.
        `inside` is the nested repository to stage, as a path below the workspace."""
        at = workspace / inside if inside else workspace
        if projects._FD_OPS:
            top = self._stage(workspace, index, inside)
        else:       # Windows, where only scratch workspaces get here: git opens the files by name
            top = self._stage_by_name(at, index)
        nested_bytes, nested = 0, list(top)
        for i, rel in enumerate(top):
            tree, _, size, inner = self._build(workspace, index.with_name(f"{index.name}.{i}"),
                                               f"{inside}/{rel}" if inside else rel)
            self._git(at, index, "read-tree", f"--prefix={rel}/", tree)
            nested_bytes += size        # entries read from a tree carry no size; their own index had it
            nested += [f"{rel}/{n}" for n in inner]
        tree = self._git(at, index, "write-tree").out.strip()
        files, size = index_stats(index.read_bytes()) if index.is_file() else (0, 0)
        return tree, files, size + nested_bytes, nested

    def _stage(self, workspace: Path, index: Path, inside: str) -> list[str]:
        """Bring `index` up to the files in the workspace, or in its nested repository `inside`; returns the
        repositories nested there, which it leaves out. Git lists the files, `projects.store_files` stores them."""
        at = workspace / inside if inside else workspace

        def run(*args: str, paths=(), tree: Path = at) -> projects.GitResult:
            done = self._git(tree, index, *args, check=False,
                             input_="".join(f"{path}\0" for path in paths) if paths else None)
            if done.code != 0 or "Ignoring path " in done.err:
                raise git_could_not("could not stage the workspace", done)
            return done

        def listing() -> tuple[list, list[str]]:
            listed = [entry.partition(" ")[::2] for entry in run(
                "ls-files", "-t", "-z", "-d", "-m", "-o", "--exclude-standard").out.split("\0") if entry]
            return listed, [path[:-1] for _, path in listed if path.endswith("/")]  # "dir/": a nested repository

        kept = index.is_file()
        for _ in range(projects._STORE_TRIES):
            listed, top = listing()
            if top and kept:            # the nested repositories' files join an index only once it is complete
                index.unlink()
                listed, top = listing()
            kept = False
            gone = {path for tag, path in listed if tag == "R" or tag == "C" and projects._is_folder(at / path)}
            there = {path for _, path in listed if not path.endswith("/")} - gone
            if gone:
                run("update-index", "--force-remove", "-z", "--stdin", paths=sorted(gone))
            missed: list[str] = []
            if there:
                folder = self.base / f"files.{uuid.uuid4().hex}"
                folder.mkdir(mode=0o700)
                try:
                    _, missed = projects.store_files(
                        projects._resolve(workspace), sorted(there), folder, prefix=inside,
                        store=lambda tree, paths: run(*projects._STORE, paths=paths, tree=tree))
                finally:
                    with contextlib.suppress(OSError):      # the next snapshot removes what is left
                        projects._remove_folder(folder)
                self._git(at, index, "update-index", "-q", "--refresh", check=False)
            if not missed:
                return top
        if missed:
            run("update-index", "--force-remove", "-z", "--stdin", paths=missed)
        return top

    def _stage_by_name(self, at: Path, index: Path) -> list[str]:
        added = self._git(at, index, "add", "-A", "--", ".", check=False)
        raw = index.read_bytes() if added.code == 0 and index.is_file() else b""
        if added.code == 0 and not any(mode == GITLINK for mode, _, _ in index_entries(raw)):
            return []
        index.unlink(missing_ok=True)
        listed = self._git(at, index, "ls-files", "-o", "-z", "--exclude-standard").out
        top = [n[:-1] for n in self._names(listed) if n.endswith("/")]
        if not top:
            raise git_could_not("could not stage the workspace", added)
        spec = ".\0" + "".join(f":(exclude,literal){rel}\0" for rel in top)
        self._git(at, index, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", input_=spec)
        return top

    # snapshot ---------------------------------------------------------------------------------------------------
    def snapshot(self, workspace: Path, sid: str, turn: int, head: str, branch: str, publish: bool = True,
                 unless_tree: str = "") -> str:
        """Commit the workspace's current files (without those that are ignored and not tracked) to the hidden ref; returns the sha.
        With `publish` False no ref is written until `stage` and `Store.publish` name the commit, so a rewound-past
        checkpoint with the same turn number survives a snapshot that is then dropped. Returns "" without committing when the files
        are exactly `unless_tree`: staging them then wrote no object the repository did not already hold."""
        self.init()
        tracked = None
        try:
            tracked = tracked_files(workspace)
        except (GitError, OSError, subprocess.SubprocessError) as e:
            # A snapshot without them is worth having, and doesn't say that it has them.
            log.warning("checkpoint %s/%s is without the tracked files that a rule names: %s", sid, turn, e)
        with self._lock():
            tree, nested = self._tree_kept(workspace, tracked or set())
            if unless_tree and tree == unless_tree:
                return ""
            message = f"checkpoint {turn}\n\nHarness-Session: {sid}\nHarness-Turn: {turn}\nHead: {head}\nBranch: {branch}\n"
            if tracked is not None:
                try:
                    message += self._ignored_now(workspace, nested, tracked, head)
                except (GitError, OSError, subprocess.SubprocessError) as e:
                    log.warning("checkpoint %s/%s doesn't say which files were ignored: %s", sid, turn, e)
            sha = self._git(None, None, "commit-tree", tree, input_=message).out.strip()
        if publish:
            self._git(None, None, "update-ref", ref_name(sid, turn), sha)
        return sha

    def _ignored_now(self, workspace: Path, nested: list[str], tracked: set[str], head: str) -> str:
        """The line `_IGNORED` for a snapshot, '' when there are too many names. A folder that is ignored as a whole ("dir/") isn't
        looked into. Just after `_tree_kept`, whose index this reads."""
        found: set[str] = set()
        for repository in ["", *nested]:
            index = self.base / ("index.none" if repository else "index")
            said = self._git(workspace / repository, index, "ls-files", "-o", "-i", "-z", "--exclude-standard", "--directory").out
            found.update(f"{repository}/{name}" if repository else name for name in self._names(said))
        names = sorted(found)       # git also names a folder in which each file is ignored by itself, before those files
        names = [name for at, name in enumerate(names) if name[-1] != "/" or not "".join(names[at + 1:at + 2]).startswith(name)]
        folders = {name for name in names if name.endswith("/")}
        if folders:     # also the files of the commit: `git rm` takes one out of the index
            names += sorted(f"/{path}" for path in tracked.union(files_of(workspace, head))
                            if any(f"{at}/" in folders for at in _above(path)) and not _is_file(workspace, path))
        line = f"{_IGNORED}{json.dumps(names)}\n" if len(names) <= _NAMES_MOST else ""
        return line if len(line) <= _LINE_MOST else ""

    def _ignored_then(self, sha: str) -> set[str] | None:
        """The names in the line `_IGNORED` of the snapshot `sha`; None when it has no such line, and for a tree."""
        said = self._git(None, None, "cat-file", "commit", sha, check=False)
        last = said.out.rstrip("\n").rpartition("\n")[2] if said.code == 0 else ""
        try:
            names = json.loads(last[len(_IGNORED):]) if last.startswith(_IGNORED) else None
        except (ValueError, RecursionError):
            return None
        return set(names) if isinstance(names, list) and all(isinstance(name, str) for name in names) else None

    def _name_in(self, workspace: Path, index: Path, paths: list[str]) -> None:
        """Add `paths` to an index that is only asked for names."""
        self._git(workspace, index, "update-index", "--replace", "-z", "--index-info",
                  input_="".join(f"100644 {_EMPTY} 0\t{path}\0" for path in paths))

    def _tree_kept(self, workspace: Path, tracked: set[str]) -> tuple[str, list[str]]:
        """The workspace's tree, and its nested repositories, staged into the store's own index, which survives between
        snapshots so `git add` re-hashes only the files whose size or time changed. It is thrown away and rebuilt from nothing
        when it cannot be trusted: a failed or interrupted git call (one may have left a nested repository's entry), or a
        file that is now ignored and not `tracked` (a fresh index never holds one)."""
        index = self.base / "index"
        for stale in self.base.glob("index.*"):      # leftovers of a nested build or an interrupted git
            stale.unlink(missing_ok=True)
        for stale in self.base.glob("files.*"):      # private copies that an interrupted snapshot left
            with contextlib.suppress(OSError):
                projects._remove_folder(stale)
        reused = index.is_file()
        try:
            if reused and (projects.holds_submodule(index) or not tracked.issuperset(self._names(
                    self._git(workspace, index, "ls-files", "-c", "-i", "--exclude-standard", "-z").out))):
                index.unlink()
            tree, self.files, self.bytes, nested = self._build(workspace, index)
            _, staged = index_stats(index.read_bytes()) if index.is_file() else (0, 0)
            if self._add_hidden(workspace, index, tracked):
                tree = self._git(workspace, index, "write-tree").out.strip()
                self.files, size = index_stats(index.read_bytes())
                self.bytes += size - staged
            return tree, nested
        except BaseException:
            index.unlink(missing_ok=True)
            raise
        finally:
            for stale in self.base.glob("index.*"):
                stale.unlink(missing_ok=True)

    def stage(self, sid: str, turn: int, sha: str, context: bytes) -> None:
        """Hold a snapshot taken with `publish` False, with its `pack_context`ed model context, under temporary
        names: a rewound-past checkpoint of the same turn stays untouched until `publish` renames them over it;
        `unstage` drops them instead."""
        self._git(None, None, "update-ref", f"{STAGE_PREFIX}/{sid}/{turn}", sha)
        self.contexts.mkdir(parents=True, exist_ok=True)
        (self.contexts / f"staged-{turn}.json.gz").write_bytes(context)

    def publish(self, sid: str, turn: int, sha: str, done: set) -> None:
        """Name a staged snapshot as checkpoint `turn`. A rewound-past checkpoint of that number is set aside, not
        overwritten, so until `drop_replaced` removes it `unpublish` can put it back. Each step taken is added to
        `done`, which `unpublish` reads."""
        ref, aside = ref_name(sid, turn), f"{REPLACED_PREFIX}/{sid}/{turn}"
        context, staged = self.contexts / f"{turn}.json.gz", self.contexts / f"staged-{turn}.json.gz"
        old = self._ref(ref)
        if old:
            self._git(None, None, "update-ref", aside, old)
            done.add("ref_aside")
        if context.exists():
            os.replace(context, self.contexts / f"replaced-{turn}.json.gz")
            done.add("context_aside")
        self._git(None, None, "update-ref", ref, sha)
        done.add("ref")
        os.replace(staged, context)
        done.add("context")

    def unpublish(self, sid: str, turn: int, done: set) -> None:
        """Undo the steps of `publish` in `done` (putting back what it set aside) and drop the staged names."""
        ref, aside = ref_name(sid, turn), f"{REPLACED_PREFIX}/{sid}/{turn}"
        context = self.contexts / f"{turn}.json.gz"
        if "context" in done:
            context.unlink(missing_ok=True)
        if "context_aside" in done:
            os.replace(self.contexts / f"replaced-{turn}.json.gz", context)
        if "ref" in done:
            if "ref_aside" in done:
                old = self._git(None, None, "rev-parse", "--verify", "-q", aside).out.strip()
                self._git(None, None, "update-ref", ref, old)
            else:
                self._git(None, None, "update-ref", "-d", ref)
        if "ref_aside" in done:
            self._git(None, None, "update-ref", "-d", aside, check=False)
        self.unstage(sid, turn)

    def drop_replaced(self, sid: str, turn: int) -> None:
        """Once the new checkpoint's record has committed: delete what `publish` set aside and the staged ref."""
        self._git(None, None, "update-ref", "-d", f"{REPLACED_PREFIX}/{sid}/{turn}", check=False)
        (self.contexts / f"replaced-{turn}.json.gz").unlink(missing_ok=True)
        self._git(None, None, "update-ref", "-d", f"{STAGE_PREFIX}/{sid}/{turn}", check=False)

    def unstage(self, sid: str, turn: int) -> None:
        self._git(None, None, "update-ref", "-d", f"{STAGE_PREFIX}/{sid}/{turn}", check=False)
        (self.contexts / f"staged-{turn}.json.gz").unlink(missing_ok=True)

    def size_of(self, sha: str) -> int:
        """Bytes the objects of this snapshot would take on their own; 0 when git cannot tell."""
        result = self._git(None, None, "rev-list", "--objects", "--disk-usage", sha, check=False)
        return int(result.out.strip()) if result.code == 0 and result.out.strip().isdigit() else 0

    def tree_of_commit(self, sha: str) -> str:
        return self._git(None, None, "rev-parse", f"{sha}^{{tree}}", check=False).out.strip()

    def delete(self, sid: str, turns: list[int]) -> None:
        for turn in turns:
            self._git(None, None, "update-ref", "-d", ref_name(sid, turn), check=False)
            (self.contexts / f"{turn}.json.gz").unlink(missing_ok=True)

    def reclaim(self) -> None:
        """Drop objects no hidden ref reaches any more, and the kept index (about 90 bytes a file, rebuilt by the
        next snapshot). Best effort: a failure only costs disk."""
        (self.base / "index").unlink(missing_ok=True)
        if (self.repo / "HEAD").exists():
            self._git(None, None, "reflog", "expire", "--expire=now", "--all", check=False)
            self._git(None, None, "gc", "--prune=now", "--quiet", check=False)

    # model context ----------------------------------------------------------------------------------------------
    @staticmethod
    def pack_context(context: list, run: dict | None = None) -> bytes:
        """The model context and the `TURN_RUN_KEYS` of the session's run, as one file."""
        carried = {k: run[k] for k in TURN_RUN_KEYS if k in (run or {})}
        return gzip.compress(json.dumps({"context": context, "run": carried}).encode("utf-8"))

    def save_context(self, turn: int, context: list, run: dict | None = None) -> None:
        self.contexts.mkdir(parents=True, exist_ok=True)
        (self.contexts / f"{turn}.json.gz").write_bytes(self.pack_context(context, run))

    def load_turn(self, turn: int) -> tuple[list, dict]:
        """The model context and the run fields (`TURN_RUN_KEYS`) saved with a checkpoint. A checkpoint saved
        before the run fields were kept gives none, so a rewind clears them rather than keep later ones."""
        path = self.contexts / f"{turn}.json.gz"
        if not path.is_file():
            raise Refusal(f"checkpoint {turn} has no saved context", 410)
        saved = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
        if isinstance(saved, list):
            return saved, {}
        return saved["context"], {k: v for k, v in (saved.get("run") or {}).items() if k in TURN_RUN_KEYS}

    def load_context(self, turn: int) -> list:
        return self.load_turn(turn)[0]

    # restore ----------------------------------------------------------------------------------------------------
    def plan(self, workspace: Path, sha: str, tmp: Path, tracked: set[str] | None = None, head: str = "",
             session: Path | None = None) -> Plan:
        """What restoring `sha` (a commit or tree) must change in the workspace, without changing anything. With `tracked`, for
        a rewind, refuses when that would remove a file that git ignores, or take away the rule that names it, and when nobody
        can tell how a tracked file was that a rule names. `tracked` are the files in the workspace's own index: git doesn't
        ignore those, also when a rule names them. `head` is the commit that the index will have after the rewind.
        `session`, for a fork, is the workspace that the snapshot is of."""
        then, rewinds = self._ignored_then(sha), tracked is not None
        if tracked is None:
            try:
                tracked = tracked_files(workspace)
            except GitError:
                if then is not None:
                    raise
                tracked = set()     # as for a snapshot that was taken while the index couldn't be read
        current, nested, hidden = self._tree_of(workspace, tmp / "now", tracked)
        tree = self._git(None, None, "rev-parse", f"{sha}^{{tree}}").out.strip()
        plan = self._plan(tree, current, nested)
        commit, now = files_of(workspace, head) if rewinds else {}, self._listed(current)
        try:
            # A file of the commit has a version to compare with. A fork's own rules, the commit's, needn't be the checkpoint's.
            newer = (set(hidden) if rewinds else tracked).intersection(plan.extra) - commit.keys()
            lacks = commit.keys() - self._listed(tree).keys()
            unsure, was_there = self._not_said(workspace, tree, newer | lacks, then, tmp, session or workspace,
                                              {*commit} if rewinds else tracked)
            again = sorted(path for path in commit.keys() - tracked - now.keys() if _is_file(workspace, path))
            stays = newer & was_there if rewinds else newer & (was_there | unsure)
            leaves = stays | (lacks & (was_there | unsure)).intersection(plan.extra)
            if leaves:
                plan = self._plan(tree, self._without(workspace, current, leaves, tmp), nested)
                plan.left = leaves
            if not rewinds:
                return plan
            self._refuse_lost_rules(workspace, plan, [path for path in nested if not _inside(f"{path}/", plan.dirs)],
                                    tracked - stays, tmp)
            if again:       # not "delete it": the next save would commit that
                it = "it" if len(again) == 1 else "them"
                raise Refusal(f"nothing was rewound: git ignores {_some(again)} now, but the commit of that checkpoint tracks "
                              f"{it}, so a later save would commit what is in {it}. Rewind to another checkpoint", 409)
            # Of a file that it lacks, all that is known is the commit's. Git's marks for files not to look at don't matter here.
            unknown = {path for path in lacks & (was_there | unsure) if now.get(path) != commit[path]} | newer & unsure
            if unknown:
                raise Refusal(f"nothing was rewound: git tracks {_some(sorted(unknown))} although a rule names "
                              f"{'it' if len(unknown) == 1 else 'them'}, and that checkpoint doesn't say how "
                              f"{'it was or whether it was' if len(unknown) == 1 else 'they were or whether they were'} there. "
                              "Fork from that checkpoint instead", 409)
            unseen = [path for path, how in self._differ(tree, plan.current).items() if how == "D" and _is_file(workspace, path)]
            if unseen:
                other = self._differ(tree, self._with(workspace, tree, unseen, tmp))
                plan.changed = [path for path in plan.changed if path not in unseen or path in other]
            at = self._in_the_way(workspace, plan, unseen)
        except OSError as e:
            raise Refusal(f"nothing was rewound: could not look through the files that git ignores: {_why(e)}", 409) from e
        if at:
            raise Refusal(f"nothing was rewound: {named(at)}, which git ignores, is in the way of a file of the checkpoint. "
                          "Delete it or move it out of the workspace, then rewind again", 409)
        return plan

    def _not_said(self, workspace: Path, tree: str, paths: set[str], then: set[str] | None, tmp: Path, session: Path,
                  committed: set[str]) -> tuple[set[str], set[str]]:
        """Of `paths`, which the snapshot `tree` lacks: those of which it doesn't say whether they were there, and those that
        were. `then` is its `_ignored_then`. Without that it lacks a file also when its rules named it; `session` is the workspace
        that it is of, and `committed` are the files of its commit."""
        listed = self._listed(tree)
        paths = {path for path in paths if listed.keys().isdisjoint(_above(path))}      # no file is in a link or a file
        if not paths:
            return set(), set()
        if then is not None:
            return {path for path in paths if f"/{path}" not in then and any(f"{at}/" in then for at in _above(path))}, paths & then
        index, rules = tmp / "then", [path for path, kind in listed.items()
                                      if kind.startswith("100") and path.rpartition("/")[2] == ".gitignore"]
        self._git(workspace, index, "read-tree", tree)
        own = {f"{at}/.gitignore" if at else ".gitignore" for path in paths for at in ("", *_above(path))} - {*rules}
        # One of the commit that it lacks was deleted then, or named itself: nobody knows what it said of the files below it.
        lost = tuple(path.removesuffix(".gitignore") for path in own & committed)
        # Another one that names itself is missing for the same reason as they are: take those that git ignores now as they are.
        found = sorted(path for path in own - committed if _is_file(session, path) and not os.path.islink(session / path))
        if found:
            found = self._names(self._git(session, tmp / "none", "--literal-pathspecs", "ls-files", "-o", "-i", "-z",
                                          "--exclude-standard", "--", *found).out)
            self._add(session, index, found, tmp)
        seen = {*self._seen(index, rules + found, "", sorted(paths), tmp / uuid.uuid4().hex)}
        return {path for path in paths if path not in seen or path.startswith(lost)}, set()

    def _plan(self, tree: str, current: str, nested: list[str]) -> Plan:
        found = self._differ(tree, current)
        return Plan(tree, current, self._absent_dirs(tree, nested), [path for path, how in found.items() if how == "A"],
                    [path for path, how in found.items() if how != "A"])

    def _without(self, workspace: Path, tree: str, paths: set[str], tmp: Path) -> str:
        index = tmp / uuid.uuid4().hex
        self._git(workspace, index, "read-tree", tree)
        self._git(workspace, index, "update-index", "--force-remove", "-z", "--stdin", input_="\0".join(sorted(paths)) + "\0")
        return self._git(workspace, index, "write-tree").out.strip()

    def _with(self, workspace: Path, tree: str, paths: list[str], tmp: Path) -> str:
        """`tree` with the files `paths` as they are in the workspace, ignored or not."""
        index = tmp / uuid.uuid4().hex
        self._git(workspace, index, "read-tree", tree)
        self._add(workspace, index, paths, tmp)
        return self._git(workspace, index, "write-tree").out.strip()

    def _listed(self, tree: str) -> dict[str, str]:
        """The files of a tree, each with its mode, type and id."""
        entries = self._names(self._git(None, None, "ls-tree", "-r", "-z", tree).out)
        return {path: kind for kind, _, path in (entry.partition("\t") for entry in entries)}

    def _differ(self, tree: str, other: str) -> dict[str, str]:
        """The paths in which `other` differs from `tree`, each with git's letter: A (only in `other`), D (only in `tree`),
        M or T."""
        said = self._names(self._git(None, None, "diff-tree", "-r", "-z", "--no-renames", "--name-status", tree, other).out)
        return dict(zip(said[1::2], said[::2], strict=True))

    def _refuse_lost_rules(self, workspace: Path, plan: Plan, nested: list[str], tracked: set[str], tmp: Path) -> None:
        """Refuse when a file that `.gitignore` files ignore now, and that isn't `tracked`, would not be ignored after `plan`: the
        next save would commit it. Each of the repositories `nested`, which stay, goes by the rules in it alone. A
        folder that is ignored as a whole afterwards too isn't looked into. Where the look ends at a limit, that is a refusal."""
        if all(path.rpartition("/")[2] != ".gitignore" or _inside(path, plan.dirs) for path in [*plan.extra, *plan.changed]):
            return
        rules = [path for path, kind in self._listed(plan.tree).items()
                 if kind.startswith("100") and path.rpartition("/")[2] == ".gitignore"]
        index, until, left = tmp / "rules", time.monotonic() + _LOOK_SECONDS, _LOOK_MOST
        self._git(workspace, index, "read-tree", plan.tree)
        for repository in ["", *nested]:
            inside = f"{repository}/" if repository else ""
            now = self._git(workspace / repository, tmp / "none", "ls-files", "-o", "-i", "-z", "--exclude-standard",
                            "--directory")
            waiting = [inside + name for name in self._names(now.out)]
            self._add_rules(workspace, index, rules, waiting, tmp)
            while waiting:
                some = waiting[-_LOOK_AT_ONCE:]
                del waiting[-_LOOK_AT_ONCE:]
                left -= len(some)
                if left < 0 or time.monotonic() > until:
                    raise Refusal("nothing was rewound: the .gitignore files would change, and git ignores too many files to see "
                                  f"whether it still would after this rewind, {named(some[0])} among them. Delete them or move "
                                  "them out of the workspace, or rewind to a checkpoint that has the rules of now", 409)
                lost = []
                for path in self._seen(index, rules, repository, some, tmp / uuid.uuid4().hex):
                    if not path.endswith("/") or os.path.lexists(workspace / path / ".git"):
                        if path not in tracked:
                            lost.append(path)
                        continue
                    with os.scandir(workspace / path) as entries:
                        below = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in islice(entries, _LOOK_MOST + 1)]
                    found = [f"{path}{name}/" if folder else path + name for name, folder in below]
                    self._add_rules(workspace, index, rules, found, tmp)
                    waiting += found
                if lost:
                    raise Refusal(f"nothing was rewound: git ignores {_some(sorted(lost))} now and would not after this rewind, so the "
                                  "next save would commit them. Delete them or move them out of the workspace, or rewind to a "
                                  "checkpoint that has the rule", 409)

    def _add_rules(self, workspace: Path, index: Path, rules: list[str], ignored: list[str], tmp: Path) -> None:
        """Add those of the files `ignored` that are rules themselves to `rules` and to `index`: ignored by what is in them, as
        a rule, they are in no checkpoint, and a rewind leaves them."""
        found = [path for path in ignored if path.rpartition("/")[2] == ".gitignore" and path not in rules
                 and stat.S_ISREG(os.lstat(workspace / path).st_mode)]
        if found:
            self._add(workspace, index, found, tmp)
            rules += found

    def _add(self, workspace: Path, index: Path, found: list[str], tmp: Path) -> None:
        """Put the files `found` into `index`, ignored or not."""
        def store(tree: Path, paths) -> projects.GitResult:
            return self._git(tree, index, *projects._STORE, input_="".join(f"{path}\0" for path in paths))
        if projects._FD_OPS:
            folder = tmp / f"files.{uuid.uuid4().hex}"
            folder.mkdir(mode=0o700)
            try:
                projects.store_files(projects._resolve(workspace), found, folder, store)
            finally:
                with contextlib.suppress(OSError):      # the next snapshot removes what is left
                    projects._remove_folder(folder)
        else:       # Windows, where only scratch workspaces get here: git opens the files by name
            store(workspace, found)

    def _seen(self, index: Path, rules: list[str], repository: str, paths: list[str], folder: Path) -> list[str]:
        """Those of `paths` in `repository` (a folder ends in "/") that git doesn't ignore by the files `rules` in `index`. Git is
        asked as for a snapshot, in the new `folder`: it gets the rules, and something empty at each path."""
        at = folder / repository
        at.mkdir(parents=True)
        if rules:       # a link would be written as a plain file
            self._git(folder, index, "-c", "core.symlinks=false", "checkout-index", "-f", "-z", "--stdin",
                      input_="\0".join(rules) + "\0")
        for path in paths:
            with contextlib.suppress(FileExistsError, NotADirectoryError):  # a folder for a file: see `_in_the_way`
                if path.endswith("/"):      # a repository: git lists it by its name, whatever is in it
                    for part in ("objects", "refs"):
                        (folder / path / ".git" / part).mkdir(parents=True)
                    (folder / path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
                else:
                    (folder / path).parent.mkdir(parents=True, exist_ok=True)
                    (folder / path).touch(exist_ok=False)
        seen = self._git(at, folder.with_name(f"{folder.name}.none"), "ls-files", "-o", "-z", "--exclude-standard").out
        asked = set(paths)
        return [path for path in (f"{repository}/{name}" if repository else name for name in self._names(seen)) if path in asked]

    @staticmethod
    def _in_the_way(workspace: Path, plan: Plan, unseen: list[str]) -> str:
        """An ignored file that git would remove, or write over, to write one of the checkpoint; '' when there is none. `unseen`:
        the ignored ones at a path of the checkpoint's. What the plan removes itself isn't in the way."""
        goes = {*plan.extra, *plan.dirs}
        for path in plan.changed:
            for at in accumulate(path.split("/"), lambda folder, name: f"{folder}/{name}"):
                if at in goes or not os.path.lexists(workspace / at):
                    break
                if not projects._is_folder(workspace / at):
                    if at != path or path in unseen:
                        return at
                    break
            else:
                waiting = [path]        # a folder in the place of a file
                while waiting:
                    at = waiting.pop()
                    with os.scandir(workspace / at) as entries:
                        for entry in entries:
                            name = f"{at}/{entry.name}"
                            if name in goes:
                                continue
                            if not entry.is_dir(follow_symlinks=False):
                                return name
                            waiting.append(name)
        return ""

    @staticmethod
    def busy(workspace: Path, plan: Plan) -> list[str]:
        """The paths `plan` must remove or replace that another process holds open. Windows refuses to rename a
        file (or a folder holding one) opened without delete sharing, as it refuses to remove or replace it, so
        each is renamed aside and straight back: nothing changes, and nothing is half done when one is locked. The
        aside name is a fresh one that does not exist (POSIX rename would replace it), so no other file is touched."""
        locked: list[str] = []
        for rel in [*plan.dirs, *plan.extra, *plan.changed]:
            path = workspace / rel
            if not os.path.lexists(path):
                continue
            aside = path.with_name(f".{path.name}.{uuid.uuid4().hex}.harness-probe")
            while os.path.lexists(aside):
                aside = path.with_name(f".{path.name}.{uuid.uuid4().hex}.harness-probe")
            try:
                os.rename(path, aside)
            except OSError as e:
                locked.append(f"{named(rel)}: {_why(e)}")
                continue
            try:
                os.rename(aside, path)
            except OSError as e:
                raise Refusal(f"could not put {named(rel)} back after probing it (it is at {named(aside.name)}): {_why(e)}",
                              500) from e
        return locked

    def restore(self, workspace: Path, sha: str, plan: Plan | None = None, session: Path | None = None) -> list[str]:
        """Make the workspace's files match the checkpoint (`plan`, when given, is this restore's own `plan`, or the
        `Plan.back` of an earlier one). Returns the paths that could not be fixed (locked files on Windows, for instance),
        in words that can be shown; an empty list means a verified exact restore, but that one by `Plan.back` leaves what
        something else has made meanwhile. With a `plan`, a clone made after the checkpoint is kept aside until `release`.
        `session` is that of `plan`."""
        failures: list[str] = []
        with tempfile.TemporaryDirectory(prefix="harness-ckpt-") as tmp:
            own, undoes = plan is None, plan.undoes if plan else None
            if plan is None:
                plan = self.plan(workspace, sha, Path(tmp), session=session)
            if undoes:
                plan = self._rest_of(workspace, undoes, Path(tmp))
            plan.modes.update(undoes.modes if undoes else {})
            for rel in {at for path in [*plan.dirs, *plan.extra, *plan.changed] for at in (path, *_above(path))} - plan.modes.keys():
                if all(projects._is_folder(workspace / folder) for folder in _above(rel)):      # what is in the workspace itself
                    with contextlib.suppress(OSError):
                        plan.modes[rel] = os.lstat(workspace / rel).st_mode
            for rel in plan.dirs:                           # a clone made after the checkpoint goes, .git and all
                failures += self._remove_dir(workspace, rel) if own else self._put_aside(workspace, rel, plan)
                if failures and not own:    # the rest would remove its files, or write over it
                    return failures
            for rel in plan.extra:
                failures += self._remove(workspace, rel)
            if undoes:
                failures += self._bring_back(workspace, undoes)
                plan.changed = [path for path in plan.changed if not _inside(path, undoes.dirs)
                                or not os.path.lexists(workspace / path)]
            if plan.changed:
                want_index = Path(tmp) / "want"
                self._git(workspace, want_index, "read-tree", plan.tree)
                failures += self._write(workspace, want_index, plan)
            # Each file that one of the two has, whatever the rules are by now.
            after, _, _ = self._tree_of(workspace, Path(tmp) / "after", {*self._listed(plan.tree), *self._listed(plan.current)})
            if after != plan.tree and not failures:
                wrong = [path for path, how in self._differ(plan.tree, after).items()
                         if how != "A" or undoes is None and path not in plan.left]
                if wrong:
                    failures.append(f"the workspace still differs from the checkpoint after restoring: {_some(wrong)}")
        return failures

    def _write(self, workspace: Path, index: Path, plan: Plan) -> list[str]:
        """Write the files `plan.changed` from `index`. One that is in `plan.modes` is at no moment wider than what was there."""
        failures, groups = [], {}
        _make_folders(workspace, plan)
        probe = index.with_name("usual")        # the umask can't be asked for without changing it
        probe.touch(mode=0o777)
        usual = 0o777 & ~probe.stat().st_mode
        for path in plan.changed:
            groups.setdefault(_umask(plan.modes.get(path, 0), usual), []).append(path)
        for umask, paths in groups.items():
            result = self._git(workspace, index, "checkout-index", "-f", "-z", "--stdin", input_="\0".join(paths) + "\0",
                               check=False, umask=umask)
            if result.code != 0:
                what = "could not write a checkpoint's files"
                failures.append(projects.tell(what, git_could_not(what, result)))
        return failures

    def _rest_of(self, workspace: Path, done: Plan, tmp: Path) -> Plan:
        """What there is to do to take `done` back. Not a `plan` for the workspace of before: in the middle of a rewind other
        rules can be in force than before and after, and an ignored file would count as new. Only what `done` made goes."""
        now, _, _ = self._tree_of(workspace, tmp / "now", {*self._listed(done.tree), *self._listed(done.current)})
        found = self._differ(done.tree, done.current)
        made = [path for path in done.changed if found[path] == "D" and _is_file(workspace, path)]
        left = [path for path, how in self._differ(done.current, now).items() if how != "A"]
        return Plan(done.current, now, [], made, left)

    def _put_aside(self, workspace: Path, rel: str, plan: Plan) -> list[str]:
        """Move a clone out of the workspace, to where `_bring_back` finds it until `release`. It is removed for good when the
        store is on another file system."""
        try:
            if not projects._is_folder(workspace / rel):        # it went with the one around it
                return []
            at = self.base / "aside" / uuid.uuid4().hex
            at.parent.mkdir(mode=0o700, exist_ok=True)
            os.rename(workspace / rel, at)
            plan.aside[rel] = at
            self._prune_empty(workspace, (workspace / rel).parent)
        except OSError as e:
            return self._remove_dir(workspace, rel) if e.errno == errno.EXDEV else [
                f"{named(rel)}, a clone that the checkpoint doesn't have, could not be moved out of the way: {_why(e)}"]
        return []

    @staticmethod
    def _bring_back(workspace: Path, plan: Plan) -> list[str]:
        failures = []
        for rel, at in reversed(list(plan.aside.items())):
            try:
                folder = workspace
                for part in rel.split("/")[:-1]:
                    folder /= part
                    if not projects._is_folder(folder):
                        folder.mkdir(mode=_folder_mode(plan, folder.relative_to(workspace).as_posix()))     # fails on a link
                os.rename(at, workspace / rel)
                del plan.aside[rel]
            except OSError as e:
                failures.append(f"{named(rel)}: {_why(e)}")
        return failures

    def hold(self, sid: str, tree: str) -> None:
        """Keep a tree (the workspace just before a rewind) from `reclaim` until `release`."""
        self._git(None, None, "update-ref", f"{UNDO_PREFIX}/{sid}", tree)

    def release(self, sid: str) -> None:
        from .fileops import remove_tree
        try:        # the clones that the rewind took away
            remove_tree(self.base / "aside")
        except OSError as e:
            log.warning("could not remove the clones that a rewind of %s took away: %s", sid, e)
        self._git(None, None, "update-ref", "-d", f"{UNDO_PREFIX}/{sid}", check=False)

    def holds(self, sid: str) -> bool:
        """Whether `hold` still keeps a tree: the rewind it was for never reached its `release`. Read from the
        repository's files, so a look through every store runs no git process (but for a repository that keeps its
        refs in a reftable)."""
        ref = f"{UNDO_PREFIX}/{sid}"
        if (self.repo / ref).is_file():
            return True
        if (self.repo / "reftable").is_dir():
            return bool(self._ref(ref))
        packed = self.repo / "packed-refs"          # `reclaim` packs loose refs
        return packed.is_file() and any(line.endswith(b" " + ref.encode("utf-8"))
                                        for line in packed.read_bytes().splitlines())

    @staticmethod
    def _names(raw: str) -> list[str]:
        return [n for n in raw.split("\0") if n]

    def _absent_dirs(self, tree: str, paths: list[str]) -> list[str]:
        """Those of `paths` that are not a directory in `tree`."""
        if not paths:
            return []
        # Not by the paths: asked for a folder and one in it, git tells of one only.
        present = set(self._names(self._git(None, None, "ls-tree", "-r", "-d", "-z", "--name-only", tree).out))
        return [p for p in paths if p not in present]

    @staticmethod
    def _remove(workspace: Path, rel: str) -> list[str]:
        path = workspace / rel
        try:
            path.unlink(missing_ok=True)
            Store._prune_empty(workspace, path.parent)
        except OSError as e:
            return [f"{named(rel)}: {_why(e)}"]
        return []

    @staticmethod
    def _remove_dir(workspace: Path, rel: str) -> list[str]:
        from .fileops import remove_tree
        path = workspace / rel
        try:
            remove_tree(path)
            Store._prune_empty(workspace, path.parent)
        except OSError as e:
            return [f"{named(rel)}: {_why(e)}"]
        return []

    @staticmethod
    def _prune_empty(workspace: Path, parent: Path) -> None:
        while parent != workspace and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent

    # fork -------------------------------------------------------------------------------------------------------
    def import_from(self, other: "Store", sha: str, ref: str) -> None:
        """Copy one checkpoint (and its objects) from another session's store, so the fork outlives pruning."""
        self.init()
        self._git(None, None, "fetch", "--quiet", "--no-tags", str(other.repo), f"{sha}:{ref}")


def _some(paths: list[str]) -> str:
    return ", ".join(map(named, paths[:3])) + (" and others" if len(paths) > 3 else "")


def _inside(path: str, folders: list[str]) -> str:
    """The innermost of `folders` that `path` lies in, '' when it lies in none."""
    return max((folder for folder in folders if path.startswith(f"{folder}/")), key=len, default="")


def _above(path: str) -> list[str]:
    """The folders that `path` lies in, the outermost first."""
    return list(accumulate(path.split("/"), lambda folder, name: f"{folder}/{name}"))[:-1]


def _is_file(workspace: Path, rel: str) -> bool:
    """Whether `rel` is a file or a link in the workspace itself, not behind a link."""
    try:
        mode = os.lstat(workspace / rel).st_mode
    except OSError:
        return False
    return (stat.S_ISREG(mode) or stat.S_ISLNK(mode)) and all(projects._is_folder(workspace / folder) for folder in _above(rel))


def tracked_files(workspace: Path) -> set[str]:
    """The files in the workspace's index: git ignores none of them, whoever's rules name them. Read from the file itself where
    it has git's usual form, since this runs for each snapshot and a git process in a workspace costs several. GitError when
    the ids in it aren't SHA-1: neither this nor the host's git, which doesn't get that setting, can tell its names then."""
    if not (workspace / ".git").exists():
        return set()
    git_dir, metadata, _ = projects._resolve_workspace_git(workspace)
    raw = projects.read_state_file(git_dir, "index")
    if raw is None:
        return set()
    # A right checksum at the end shows SHA-1 ids. Git can leave it out (`index.skipHash`): then it's for the settings to say.
    if hashlib.sha1(raw[:-20], usedforsecurity=False).digest() != raw[-20:]:
        config = (projects.read_state_file(metadata, "config") or b"").decode("utf-8", "replace")
        ids = projects._run(["config", "--file", "-", "--get", "extensions.objectformat"], check=False,
                            env=projects._isolate_env(), input_=config)
        if ids.code != 1 and ids.out.strip() != "sha1":     # 1: not set
            raise Refusal("the harness can't read the workspace's git index: its ids aren't SHA-1, or the git settings there "
                          "can't be read")
    entries = list(index_entries(raw))
    # "link" begins the part that names another file with the rest of the entries; a folder stands for the files in it.
    if raw[:4] == b"DIRC" and len(entries) == int.from_bytes(raw[8:12], "big") and b"link\0" not in raw \
            and not any(stat.S_ISDIR(mode) for mode, _, _ in entries):
        return {path for _, _, path in entries}
    return set(Store._names(projects.git(workspace, "ls-files", "-c", "-z", read_only=True, lossless=True).out))


def files_of(workspace: Path, commit: str) -> dict[str, str]:
    """The files of a commit, which are the index after `reset_branch`, each with its mode, type and id as `Store._listed` has
    them; none when the commit is missing, which that refuses. A submodule is no file."""
    if not commit or not (workspace / ".git").exists():
        return {}
    listed = projects.git(workspace, "ls-tree", "-r", "-z", commit, check=False, read_only=True, lossless=True)
    if listed.refused is not None:      # git has not looked
        raise listed.refused
    entries = (entry.partition("\t") for entry in Store._names(listed.out))
    return {path: kind for kind, _, path in entries if not kind.startswith("160000 ")}


def _umask(was: int, usual: int) -> int:
    """The umask with which git makes a file where `was` (`st_mode`, 0 for nothing) has been; -1 for the `usual` one. A file keeps
    who can read and write it. In the place of a folder it gets the usual permissions, but only for those who could look into that."""
    if stat.S_ISDIR(was):
        was = was & (was & 0o111) * 6 | 0o600       # without the right to enter a folder, the one to read it opens nothing
    elif stat.S_ISREG(was):
        usual = 0
    else:
        return -1
    return usual | 0o777 & ~(was & 0o666 | (was & 0o444) >> 2)      # those who can read it can run it, if anybody


def _folder_mode(plan: Plan, at: str) -> int:
    """For `mkdir`: what a folder there had, and the usual permissions when there was none."""
    was = plan.modes.get(at, 0)
    return (stat.S_IMODE(was) if stat.S_ISDIR(was) else 0o777) | 0o700


def _make_folders(workspace: Path, plan: Plan) -> None:
    """The folders that the files `plan.changed` lack, not wider than they were: git would make them with the umask of the files."""
    for at in sorted({at for path in plan.changed for at in _above(path)}):
        if not os.path.lexists(workspace / at) and all(projects._is_folder(workspace / above) for above in _above(at)):
            with contextlib.suppress(OSError):      # git says what is wrong
                (workspace / at).mkdir(mode=_folder_mode(plan, at))


def reset_branch(workspace: Path, head: str, branch: str) -> None:
    """Point the session branch and the index at the commit recorded with the checkpoint, leaving the files to
    `Store.restore` (so every file change of a rewind is planned and probed first). No branch means HEAD was
    detached then: detach it at that commit again and leave every branch where it is."""
    if not head or not (workspace / ".git").exists():
        return
    found = projects.git(workspace, "cat-file", "-e", f"{head}^{{commit}}", check=False, read_only=True)
    if found.refused is not None:       # git has not looked
        raise found.refused
    if found.code != 0:
        raise Refusal(f"commit {head[:12]} recorded with this checkpoint is no longer in the workspace", 410)
    if branch:
        projects.git(workspace, "symbolic-ref", "HEAD", projects.branch_ref(branch))
    else:
        projects.git(workspace, "update-ref", "--no-deref", "HEAD", head)
    projects.git(workspace, "reset", "-q", head)         # moves the branch (or detached HEAD) and the index only


def end_open_state(workspace: Path, before: dict | None) -> None:
    """End an open merge, cherry-pick or revert, for a rewind: before it changes anything else, since git takes the next
    commit for the end of an open merge. That commit would say that it has the other side's work, and the files of the
    checkpoint don't. `before` is what `git_state` gave; `put_open_state` undoes this."""
    if before is not None:
        projects.put_open_state(projects._resolve_workspace_git(workspace)[0], {})


def put_open_state(workspace: Path, before: dict | None) -> None:
    """Open again what `end_open_state` ended. Only for a workspace that is otherwise as it was, files and all."""
    if before is not None:
        projects.put_open_state(projects._resolve_workspace_git(workspace)[0], before["open"])


def git_state(workspace: Path, branch: str) -> dict | None:
    """What `reset_branch` changes, for `put_git_state` to undo: HEAD, ORIG_HEAD, the index, and the branch's tip, '' when
    there is no such branch; and, as `open`, what `end_open_state` removes. Raises GitError when git can't tell. The tip
    is the id the ref holds, also when that commit is missing: a rewind can still leave such a branch behind."""
    if not (workspace / ".git").exists():
        return None
    index_dir, metadata, _ = projects._resolve_workspace_git(workspace)
    tip = ""
    if branch:
        read = projects.git(workspace, "rev-parse", "-q", "--verify", projects.branch_ref(branch), check=False,
                            read_only=True)
        if read.code != 0 and (read.code != 1 or read.err.strip()):     # 1 without a message: no such branch
            raise Refusal(f"git could not read the session branch (exit code {read.code})")
        tip = read.out.strip()
    head = projects.read_state_file(metadata, "HEAD") or b""
    projects.head_names(head)           # `put_git_state` writes back no other
    return {"head": head, "index": projects.read_state_file(index_dir, "index"), "branch": branch, "tip": tip,
            "orig_head": projects.read_state_file(metadata, "ORIG_HEAD"), "open": projects.read_open_state(index_dir)}


def put_git_state(workspace: Path, state: dict | None) -> None:
    """Put back what `git_state` saved. HEAD, ORIG_HEAD and the index are written through `projects.put_state_file`, which
    refuses a link at each name or on the path to it (GitError). They are put back also when the branch can't be (its
    commit is missing, say), which then raises at the end."""
    if state is None:
        return
    index_dir, metadata, _ = projects._resolve_workspace_git(workspace)
    problem = None
    if state["branch"]:
        ref, tip = projects.branch_ref(state["branch"]), state["tip"]
        try:        # there may be no room to read the objects, either
            projects.when_there_is_room(iter(projects.SHORT_ROOM_WAITS), lambda: projects.git(
                workspace, "update-ref", *((ref, tip) if tip else ("-d", ref)), check=bool(tip)))
        except GitError as e:
            problem = e
    projects.put_state_file(metadata, "HEAD", state["head"])     # refuses links, like the host state copy
    projects.put_state_file(index_dir, "index", state["index"])
    projects.put_state_file(metadata, "ORIG_HEAD", state["orig_head"])      # `git reset` wrote it, as a merge does
    if problem is not None:
        raise problem


def head_and_branch(workspace: Path) -> tuple[str, str]:
    """HEAD's sha and branch name: ("", "") for a scratch workspace or an unborn branch, (sha, "") for a detached
    HEAD. One isolated git call: each sets up a throwaway GIT_DIR, which costs several processes."""
    if not (workspace / ".git").exists():
        return "", ""
    quick = _read_head(workspace)
    if quick is not None:
        return quick
    result = projects.git(workspace, "rev-parse", "HEAD", "--abbrev-ref", "HEAD", check=False, read_only=True)
    lines = result.out.split()
    if result.code != 0 or len(lines) != 2:
        return "", ""
    return lines[0], "" if lines[1] == "HEAD" else lines[1]     # git names a detached HEAD "HEAD", never a branch


def _read_head(workspace: Path) -> tuple[str, str] | None:
    """`head_and_branch` read from the repository's files, with no git process (about 0.4 s saved on this tower).
    None when the layout is anything but a plain branch with a loose or packed ref, or a detached full sha; the
    caller then asks git."""
    try:
        _, metadata, _ = projects._resolve_workspace_git(workspace)
        commit, ref = projects.head_names(projects.read_state_file(metadata, "HEAD") or b"")
        if commit:
            return commit, ""
        value = projects.read_state_file(metadata, ref)
        if value is None:
            value = projects._packed_refs(projects.read_state_file(metadata, "packed-refs") or b"").get(ref, b"")
        sha = value.strip().decode("ascii")
        if len(sha) not in (40, 64) or not all(c in "0123456789abcdef" for c in sha):
            return None                                     # unborn, or a symbolic or unusual ref
        return sha, ref[len("refs/heads/"):]
    except (OSError, UnicodeDecodeError, GitError):
        return None


def remove_store(base: Path) -> None:
    shutil.rmtree(base, ignore_errors=True)
