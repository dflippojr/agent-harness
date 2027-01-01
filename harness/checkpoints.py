"""Per-turn workspace checkpoints (#261): snapshot, rewind and fork.

A checkpoint is a commit in a private bare repository that lives beside the account's workspaces, never inside
the workspace or the sandbox mount, so an agent cannot read, rewrite or delete it. The snapshot is built host-side
with a throwaway `GIT_INDEX_FILE`: the agent's branch, index and staging area are never touched. The same
mechanism serves git projects and scratch workspaces. Commits sit on the hidden ref
`refs/harness/checkpoints/<session>/<turn>` and are never pushed (review pushes only the session branch).

What a rewind restores: every file `git add -A` would see (tracked, untracked, deleted). Git-ignored files
(virtualenvs, build output) are neither snapshotted nor removed; a rewind after which git would no longer ignore one of
them is refused, since the next save would commit it. What only `.git/info/exclude` or `core.excludesFile` names counts as
any other file, here and in a save. A repository nested in the workspace (a clone)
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
import json
import logging
import os
import shutil
import stat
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
    undoes: "Plan | None" = None    # the plan that this one takes back; what is left to do is looked up then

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
             check: bool = True) -> projects.GitResult:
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
                             lossless=True)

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

    def _tree_of(self, workspace: Path, index: Path) -> tuple[str, list[str]]:
        """The workspace's tree and its nested repositories, staged into an `index` of the caller's own."""
        with self._lock():      # a snapshot removes the private copies it finds
            tree, _, _, nested = self._build(workspace, index)
        return tree, nested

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
        """Commit the workspace's current files (ignored ones excluded) to the hidden ref; returns the commit sha.
        With `publish` False no ref is written until `stage` and `Store.publish` name the commit, so a rewound-past
        checkpoint with the same turn number survives a snapshot that is then dropped. Returns "" without committing when the files
        are exactly `unless_tree`: staging them then wrote no object the repository did not already hold."""
        self.init()
        with self._lock():
            tree = self._tree_kept(workspace)
            if unless_tree and tree == unless_tree:
                return ""
            message = f"checkpoint {turn}\n\nHarness-Session: {sid}\nHarness-Turn: {turn}\nHead: {head}\nBranch: {branch}\n"
            sha = self._git(None, None, "commit-tree", tree, input_=message).out.strip()
        if publish:
            self._git(None, None, "update-ref", ref_name(sid, turn), sha)
        return sha

    def _tree_kept(self, workspace: Path) -> str:
        """The workspace's tree, staged into the store's own index, which survives between snapshots so `git add`
        re-hashes only the files whose size or time changed. It is thrown away and rebuilt from nothing when it
        cannot be trusted: a failed or interrupted git call (one may have left a nested repository's entry), or a
        tracked file that is now ignored (a fresh index never holds one)."""
        index = self.base / "index"
        for stale in self.base.glob("index.*"):      # leftovers of a nested build or an interrupted git
            stale.unlink(missing_ok=True)
        for stale in self.base.glob("files.*"):      # private copies that an interrupted snapshot left
            with contextlib.suppress(OSError):
                projects._remove_folder(stale)
        reused = index.is_file()
        try:
            if reused and (projects.holds_submodule(index) or
                           self._git(workspace, index, "ls-files", "-c", "-i", "--exclude-standard", "-z").out):
                index.unlink()
            tree, self.files, self.bytes, _ = self._build(workspace, index)
            return tree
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
    def plan(self, workspace: Path, sha: str, tmp: Path, tracked: set[str] | None = None,
             again: set[str] | None = None) -> Plan:
        """What restoring `sha` (a commit or tree) must change in the workspace, without changing anything. With `tracked`, for
        a rewind, refuses when that would remove a file that git ignores, or take away the rule that names it. `tracked` are the
        files in the workspace's own index that `.gitignore` files name all the same: git doesn't ignore those. `again` are
        the files that the rewind puts back into that index (`tracked_again`): it refuses when git ignores one of them now."""
        current, nested = self._tree_of(workspace, tmp / "now")
        tree = self._git(None, None, "rev-parse", f"{sha}^{{tree}}").out.strip()
        plan = self._plan(tree, current, nested)
        if tracked is None:
            return plan
        try:
            freed = self._refuse_lost_rules(workspace, plan, [path for path in nested if not _inside(f"{path}/", plan.dirs)],
                                            tracked, tmp)
            unseen = [path for path, how in self._differ(tree, current).items() if how == "D" and _is_file(workspace, path)]
            freed = sorted({*freed, *tracked.intersection(unseen)})
            if freed:       # files like any other
                plan = self._plan(tree, self._with(workspace, current, freed, tmp), nested)
                unseen = [path for path in unseen if path not in freed]
            if unseen:
                other = self._differ(tree, self._with(workspace, tree, unseen, tmp))
                plan.changed = [path for path in plan.changed if path not in unseen or path in other]
            at = self._in_the_way(workspace, plan, unseen)
            hidden = (again or set()) - self._listed(plan.current).keys()
            named_again = sorted(path for path in hidden if _is_file(workspace, path))
        except OSError as e:
            raise Refusal(f"nothing was rewound: could not look through the files that git ignores: {_why(e)}", 409) from e
        if at:
            raise Refusal(f"nothing was rewound: {named(at)}, which git ignores, is in the way of a file of the checkpoint. "
                          "Delete it or move it out of the workspace, then rewind again", 409)
        if named_again:     # not "delete it": the next save would commit that
            it = "it" if len(named_again) == 1 else "them"
            raise Refusal(f"nothing was rewound: git ignores {_some(named_again)} now, but the commit of that checkpoint tracks "
                          f"{it}, so a later save would commit what is in {it}. Rewind to another checkpoint", 409)
        return plan

    def _plan(self, tree: str, current: str, nested: list[str]) -> Plan:
        found = self._differ(tree, current)
        return Plan(tree, current, self._absent_dirs(tree, nested), [path for path, how in found.items() if how == "A"],
                    [path for path, how in found.items() if how != "A"])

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

    def _refuse_lost_rules(self, workspace: Path, plan: Plan, nested: list[str], tracked: set[str], tmp: Path) -> list[str]:
        """Refuse when a file that `.gitignore` files ignore now would not be ignored after `plan`: the next save would commit
        it. Returns those that are `tracked`. Each of the repositories `nested`, which stay, goes by the rules in it alone. A
        folder that is ignored as a whole afterwards too isn't looked into. Where the look ends at a limit, that is a refusal."""
        freed: list[str] = []
        if all(path.rpartition("/")[2] != ".gitignore" or _inside(path, plan.dirs) for path in [*plan.extra, *plan.changed]):
            return freed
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
                        (freed if path in tracked else lost).append(path)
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
        return freed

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
            folder = tmp / uuid.uuid4().hex
            folder.mkdir()
            projects.store_files(projects._resolve(workspace), found, folder, store)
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

    def restore(self, workspace: Path, sha: str, plan: Plan | None = None) -> list[str]:
        """Make the workspace's files match the checkpoint (`plan`, when given, is this restore's own `plan`, or the
        `Plan.back` of an earlier one). Returns the paths that could not be fixed (locked files on Windows, for instance),
        in words that can be shown; an empty list means a verified exact restore, but that one by `Plan.back` leaves what
        something else has made meanwhile. With a `plan`, a clone made after the checkpoint is kept aside until `release`."""
        failures: list[str] = []
        with tempfile.TemporaryDirectory(prefix="harness-ckpt-") as tmp:
            own, undoes = plan is None, plan.undoes if plan else None
            if plan is None:
                plan = self.plan(workspace, sha, Path(tmp))
            if undoes:
                plan = self._rest_of(workspace, undoes, Path(tmp))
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
                result = self._git(workspace, want_index, "checkout-index", "-f", "-z", "--stdin",
                                   input_="\0".join(plan.changed) + "\0", check=False)
                if result.code != 0:
                    what = "could not write a checkpoint's files"
                    failures.append(projects.tell(what, git_could_not(what, result)))
            after, _ = self._tree_of(workspace, Path(tmp) / "after")
            if after != plan.tree and not failures:
                # A file that is there and ignored has just been written, or was the same before (`plan`).
                wrong = [path for path, how in self._differ(plan.tree, after).items()
                         if not (how == "D" and _is_file(workspace, path) or how == "A" and undoes is not None)]
                if wrong:
                    failures.append(f"the workspace still differs from the checkpoint after restoring: {_some(wrong)}")
        return failures

    def _rest_of(self, workspace: Path, done: Plan, tmp: Path) -> Plan:
        """What there is to do to take `done` back. Not a `plan` for the workspace of before: in the middle of a rewind other
        rules can be in force than before and after, and an ignored file would count as new. Only what `done` made goes."""
        now, _ = self._tree_of(workspace, tmp / "now")
        found = self._differ(done.tree, done.current)
        made = [path for path in done.changed if found[path] == "D" and _is_file(workspace, path)]
        # One that is hidden by a rule now, but there, is as it was unless `done` wrote it.
        left = [path for path, how in self._differ(done.current, now).items() if how != "A"
                and (how != "D" or path in done.changed or not _is_file(workspace, path))]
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
                        folder.mkdir()          # fails on a link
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


def _is_file(workspace: Path, rel: str) -> bool:
    """Whether `rel` is a file or a link in the workspace itself, not behind a link."""
    *above, _ = accumulate(rel.split("/"), lambda folder, name: f"{folder}/{name}")
    try:
        mode = os.lstat(workspace / rel).st_mode
    except OSError:
        return False
    return (stat.S_ISREG(mode) or stat.S_ISLNK(mode)) and all(projects._is_folder(workspace / folder) for folder in above)


def named_in_index(workspace: Path) -> set[str]:
    """The files in the workspace's index that a `.gitignore` names."""
    if not (workspace / ".git").exists():
        return set()
    return set(Store._names(projects.git(workspace, "ls-files", "-c", "-i", "-z", "--exclude-per-directory=.gitignore",
                                         read_only=True, lossless=True).out))


def tracked_again(workspace: Path, commit: str) -> set[str]:
    """The files that a commit has and the workspace's index hasn't: git ignores none of them after `reset_branch`, whoever's
    rules name them. None when the commit is missing, which that refuses."""
    if not commit or not (workspace / ".git").exists():
        return set()
    has = projects.git(workspace, "ls-tree", "-r", "-z", "--name-only", commit, check=False, read_only=True, lossless=True)
    now = projects.git(workspace, "ls-files", "-c", "-z", read_only=True, lossless=True)
    return {*Store._names(has.out)}.difference(Store._names(now.out))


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
