"""Git-backed projects: each session works on its own branch of a clone, and the user reviews it from the phone.

All git work that touches the source repository runs host-side in the daemon, never in the sandbox, so
credentials (Git Credential Manager for URL repos) and paths outside the workspace stay out of the agent's reach.

- A local source (a path on the tower) gets the session branch fetched into it after every run, so the work is
  visible there as `agent/<session>` and survives workspace cleanup. Merge squashes it into the base branch.
- A URL source is only read (clone and fetch). Publishing the branch is an explicit push the user asks for.
- A login in the project's address (`https://user:token@host/...`) stays with the daemon, which passes the whole
  address to its own clone, fetch and push. The workspace's `origin` is the address without it (`prepare`), and a
  workspace that an earlier version made loses it before its next run (`drop_login`). So the agent's own `git fetch`
  from a private repository fails; `origin/<base>` is as fresh as the start of the run.

Stdlib only and Python 3.9 compatible: the MacBook runner runs these same functions on the Mac.

Trust boundary for host-side Git
--------------------------------
Session workspaces are agent-writable, including `.git/config`, hooks, attributes, and `gitdir:` pointers.
Host operations on those repositories (snapshot/save, refresh, Changes, reviewed push, and the workspace side
of publish/merge) must not execute workspace-controlled commands: fsmonitor, hooks, filters, diff/textconv
helpers, credential helpers, sshCommand, remote helpers, or include-file config.

The owner's source repository and global/system Git config are trusted: merge/push into a local source, and
URL-remote credentials, still use them. Isolation is fail-closed for workspace repos: gitdir/commondir
pointers that escape the workspace are refused rather than followed (checked as strings, never resolved), and so
are links in the ref state the host copies in and out (HEAD, refs, logs and the other state files) and in the HEAD
and index a checkpoint rewind puts back (`put_state_file`). The agent's git may change refs during a host call, and
no harness lock orders it: a read-only host call writes nothing back, and a writing one changes only the refs its own
git command changed, under git's lock files, never one the agent moved meanwhile (`_write_back`).
Platforms without descriptor-relative calls refuse.

Git calls in a workspace leave submodules alone. For some commands git starts a second git inside each checked-out
submodule, and that one reads the submodule's own config, which the isolation here doesn't cover. `workspace_args`
decides for every command that none is started: `_run` and the other places that start git on the host pass their
arguments through it, and it refuses a command it doesn't list. The submodule's pointer is still compared and
committed. `harness.changes` reads a submodule's content with isolated calls of its own (`git(..., within=...)`).

The workspace can change while git works in it: a folder can become a link that leads out. So git stores no file that
it opened there, and opens nothing there to write it. `store_files` walks to each file through held folder handles,
copies it into a private folder and lets git store the copy; the objects, the index and the refs that git writes land
in private folders too, and `isolated_git_dir` moves them into the workspace through held handles. Git still reads by
name to list what changed, and after a store it reads the files once more (`update-index --refresh`) to note in the
index the times of those that hold what was stored. Nothing of what it reads then goes into a commit or a checkpoint.

Git reads the workspace's objects from a private folder too (`_workspace_objects`): it holds the workspace's object
files themselves, taken through held handles, and nothing else of its objects folder. So whatever that folder names
(`info/alternates`, a list of packs, a link) leads git nowhere outside the workspace. A folder inside it that
`info/alternates` names is taken the same way (`_lent_inside`). How much one call takes has limits (`_Taken`).

A clone that the harness made to borrow objects from the project's source goes on borrowing: that path comes from the
project (`borrowed`), never from the workspace, and `session_workspace` or a finder (`find_sessions_with`) says which
project it is. A workspace that nobody knows, and a repository nested in one, borrow nothing from outside.

A host call in a workspace never fetches an object that its repository lacks (`NO_LAZY_FETCH`): it fails.

Windows refuses every host git operation on a workspace for now (`require_host_git`, #973).
"""

from __future__ import annotations

import copy
import errno
import functools
import ipaddress
import itertools
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import unquote
from weakref import WeakMethod, WeakValueDictionary

from .fileops import first_part, last_part, remove_tree

if TYPE_CHECKING:  # the MacBook runner imports this module without the daemon's config (or PyYAML)
    from .config import Project

log = logging.getLogger("harness.projects")

AGENT_NAME = "Agent (agent-harness)"
AGENT_EMAIL = "agent@agent-harness.local"

_SAFE_CONFIG_KEYS = {
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
    "core.ignorecase", "core.precomposeunicode", "core.protectntfs", "core.protecthfs",
    "core.autocrlf", "core.eol", "core.symlinks", "core.quotepath",
    "extensions.objectformat", "extensions.preciousobjects",
    "user.name", "user.email",
}
# No url/pushurl/promisor/partialclonefilter: host fetch and push name the project's repository from the daemon's
# record, so a remote URL written into the workspace config never decides where host-side git connects. With either of
# the last two, git fetches a missing object from that remote, whose name can be an address.
_SAFE_REMOTE_KEYS = {"fetch", "mirror", "prune", "tagopt"}
# A second lock on that, for a git that knows it (2.39.5 does): a missing object is an error, never a fetch.
NO_LAZY_FETCH = {"GIT_NO_LAZY_FETCH": "1"}
_SAFE_BRANCH_KEYS = {"remote", "merge", "pushremote", "rebase", "description"}
_STATE_FILES = ("HEAD", "packed-refs", "FETCH_HEAD", "ORIG_HEAD", "shallow")
_STATE_DIRS = ("refs", "logs")
# What git notes of a merge, cherry-pick or revert that has no commit yet, and forgets with `git reset`. MERGE_HEAD comes
# first: the next commit takes its second parent from it, whatever the files hold. A cherry-pick or revert of several
# commits and a rebase keep the rest of their list in folders, which `git reset` leaves there as well.
# MERGE_AUTOSTASH names work that a merge put aside: `git reset` makes a stash of it, `put_open_state` drops it.
_OPEN_MERGE = ("MERGE_HEAD", "MERGE_MODE", "MERGE_MSG", "MERGE_RR", "AUTO_MERGE")
_OPEN_STATE = (*_OPEN_MERGE, "MERGE_AUTOSTASH", "SQUASH_MSG", "CHERRY_PICK_HEAD", "REVERT_HEAD")
_COPY_TRIES = 3  # copies of that state in one host call, while the container keeps changing HEAD
# How long one host call waits, in all, for refs another git process holds locked (git itself waits 0.1 s for a ref and
# 1 s for packed-refs).
_REF_LOCK_WAIT = 2.0
# Git's own wait for one ref's lock and for packed-refs.lock: while the write-back holds the locks of refs it deletes,
# it waits for another of them, or for packed-refs, no longer than git would, within that one wait.
_ONE_REF_LOCK_WAIT, _PACKED_REFS_LOCK_WAIT = 0.1, 1.0
_sleep = time.sleep  # its own name: subprocess calls time.sleep too, so a test could not replace that one alone
# threading.Lock supports weak references since Python 3.2; idle workspace locks can be reclaimed.
# https://docs.python.org/3.12/library/weakref.html
_GIT_STATE_LOCKS: WeakValueDictionary = WeakValueDictionary()
_GIT_STATE_LOCKS_GUARD = threading.Lock()
# Where host-side git keeps its throwaway git dirs, hooks dirs and merge worktrees. None means the system temp
# directory (the daemon). The Mac runner sets a private directory that its shell sandbox can't read or write.
TEMP_ROOT: Path | None = None
# The state copy's Windows path holds checked directories open but does not yet make each access relative to a held
# handle (#973 step 3). Until it does, host git operations on workspaces refuse on Windows (`require_host_git`).
_REFUSE_HOST_GIT = sys.platform == "win32"


def _temp_dir() -> str | None:
    if TEMP_ROOT is None:
        return None
    TEMP_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if TEMP_ROOT.is_symlink() or not TEMP_ROOT.is_dir():
        raise GitError(f"{TEMP_ROOT} isn't a plain directory",
                       shown="the server's folder for temporary files isn't a plain directory. Ask the person who runs "
                             "the server")
    return str(TEMP_ROOT)


def _git_state_lock(metadata: Path):
    """Share a lock for aliases of a metadata directory, without retaining idle workspaces."""
    key = os.path.normcase(os.path.normpath(str(metadata)))  # lexical: `metadata` is canonical and link-free
    with _GIT_STATE_LOCKS_GUARD:
        lock = _GIT_STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _GIT_STATE_LOCKS[key] = lock
        return lock


# One lock for each project's own repository. It is taken before any lock of a workspace (`_git_state_lock`), never inside.
REPOSITORY_WAIT = 60.0      # seconds that a merge or a save waits for it; the Server waits 300 for a runner's save
_REPOSITORY_LOCKS: WeakValueDictionary = WeakValueDictionary()
_REPOSITORY_LOCKS_GUARD = threading.Lock()
_WAITS_FOR_REPOSITORY: ContextVar[bool] = ContextVar("harness_waits_for_repository", default=True)


@contextmanager
def hold_repository(repo: Path, wait: float | None = None) -> Iterator[None]:
    """Let nothing else that this process does with a project's own repository change it meanwhile. The lock belongs to
    the git folder, so every path to it and every linked worktree shares it, and a thread can take it again. Refusal
    after `wait` seconds (at once inside `without_waiting`); None waits until it is free. Other programs, a person's git
    too, know nothing of it."""
    found = git(repo, "rev-parse", "--git-common-dir", check=False, trusted=True) if repo.is_dir() else None
    try:
        at = os.stat(repo / found.out.removesuffix("\n")) if found and found.code == 0 else None
    except OSError:
        at = None
    if at is None:          # no repository: git says so itself
        yield
        return
    with _REPOSITORY_LOCKS_GUARD:
        lock = _REPOSITORY_LOCKS.get((at.st_dev, at.st_ino))
        if lock is None:
            lock = _REPOSITORY_LOCKS[at.st_dev, at.st_ino] = threading.RLock()
    if not _WAITS_FOR_REPOSITORY.get():
        wait = 0
    if not lock.acquire(timeout=-1 if wait is None else wait):
        raise RepositoryBusy("another call is working in the project's repository. Try again in a minute")
    try:
        yield
    finally:
        lock.release()


def without_waiting(step, /, *args, **kwargs):
    """`step`, but with `RepositoryBusy` where it would wait for a repository. The Server waits outside its threads
    (`runner.when_repository_is_free`), since all that it does needs them."""
    before = _WAITS_FOR_REPOSITORY.set(False)
    try:
        return step(*args, **kwargs)
    finally:
        _WAITS_FOR_REPOSITORY.reset(before)


class GitError(Exception):
    """`shown` is what a session, an answer of the API or a tool result may say of it: the harness's own words, which
    name no folder of the host. An error that is given none counts as git's: its text is for the log, and `shown` is a
    fixed sentence (`git_could_not` chooses one by what git said). Pass it on with `tell`, never as `str(e)`."""

    def __init__(self, message: str, status: int = 409, shown: str = ""):
        super().__init__(message)
        self.status = status
        self.shown = clean(shown or _UNKNOWN_FAILURE)
        self.saved = ""     # the commit that the session branch was saved at before this went wrong (`publish_local`)


class Refusal(GitError):
    """An error whose whole text is the harness's own and can be shown: put no text of git and no path of the host into
    it. A path in the workspace, below its root, and any other value from there go through `named`."""

    def __init__(self, message: str, status: int = 409):
        message = clean(message)
        super().__init__(message, status, message)


class RepositoryBusy(Refusal):
    """Something else in this process holds the project's repository (`hold_repository`)."""


_SHOWN_MOST = 2500      # characters of an error's text
_NAME_MOST = 100        # of a name in it
_LOGGED_MOST = 1500     # of what a command said, in an error's text for the log
_CUT_MOST = 20_000      # of it that is looked at for logins
_LISTED = 10            # names in it
# What the harness itself calls by name in a git dir. Any other name is a workspace's.
_OWN_NAMES = frozenset(("HEAD", "FETCH_HEAD", "ORIG_HEAD", "commondir", "config", "gitdir", "index", "logs", "modules",
                        "objects", "packed-refs", "refs", "shallow", "worktrees", ".git"))


def _visible(text: str) -> Iterator[str]:
    """Each character of `text`, or how it is written when it can't be seen or changes how the others are seen."""
    for c in text:
        yield c if c.isprintable() else "\ufffd" if "\ud800" <= c <= "\udfff" else c.encode("unicode_escape").decode()


def clean(text: str) -> str:
    """`text` as one line for a person, without a login of an address, no longer than a message may be."""
    whole = without_login(text[:_CUT_MOST], "")
    start = first_part(whole, _SHOWN_MOST + 1)
    line = "".join(_visible(" ".join(part.strip() for part in start.splitlines() if part.strip())))
    return line if len(line) <= _SHOWN_MOST and len(whole) <= _SHOWN_MOST else first_part(line, _SHOWN_MOST - 1) + "\u2026"


def named(name: str) -> str:
    """A name or path from a workspace for an error's text: in quotes and cut, so that a person sees where it ends."""
    if name in _OWN_NAMES:
        return name
    text, kept, size = without_login(_readable(name[:4 * _NAME_MOST]), ""), "", 0
    for c in text:
        size += len(repr(c)) - 2
        if size > _NAME_MOST:
            break
        kept += c
    return repr(kept if kept == text and len(name) <= 4 * _NAME_MOST else f"{kept}\u2026")


def several(said: Sequence[str], between: str = ", ") -> str:
    """The first ones of a list, and how many more there are."""
    more = len(said) - _LISTED
    return between.join(said[:_LISTED]) + (f"{'' if between == ', ' else between.strip()} and {more} more" if more > 0 else "")


def ending(text: str, repo: str = "", most: int = _LOGGED_MOST) -> str:
    """The end of what a command said, for the log: any login is out before the cut, which could split an address.
    `repo`: the project's address, when it is known."""
    if len(text) > _CUT_MOST:       # begin after what this cut may have split
        text = re.sub(r"^\S*", "", text[-_CUT_MOST:]) or "(a long line)"
    return last_part(without_login(text, repo).strip(), most)


_NO_SUCH_BRANCH = "there is no such branch in the repository. Check the name of the branch"
# What to say of a failure of git, by the end of what it wrote on stderr (`_known_failure`). The first that fits counts.
# No pattern may look for an end without a limit: that takes time with the square of a line's length.
_KNOWN_FAILURES = [(re.compile(pattern, re.IGNORECASE), said) for pattern, said in (
    (r"no space left on device|disk quota exceeded",
     "the disk is full. Ask the person who runs the server to make room, then try again"),
    (r"authentication failed|could not read (username|password)|terminal prompts disabled|permission denied \(publickey"
     r"|returned error: 40[13]|host key verification failed",
     "the remote asks for a login that git doesn't have there, or refuses it. Ask the person who runs the server to "
     "check git's login for this address"),
    (r"\[remote rejected\]|hook declined|protected branch",
     "the remote doesn't take the branch: a rule or a hook there refuses it. Ask the person who looks after that "
     "repository"),
    (r"\[rejected\]|non-fast-forward",
     "the branch there has commits that this one doesn't have. Ask the agent to fetch and merge them, then try again"),
    (r"remote branch .{0,300} not found|couldn't find remote ref", _NO_SUCH_BRANCH),
    (r"repository .{0,300}not found|does not appear to be a git repository|repository .{0,300}does not exist",
     "the repository was not found at its address, or it can't be read from there. Check the address"),
    (r"could not resolve host|failed to connect|couldn't connect|connection (refused|reset|timed out)"
     r"|could not read from remote repository",
     "the remote could not be reached. Try again later"),
    (r"unable to create '.{0,300}\.lock'|cannot lock ref",
     "another git is at work in the repository, or one was stopped halfway. Try again in a minute. If it stays so, a "
     "lock file (.lock) that git left behind has to be removed there"),
    (r"would be overwritten by",
     "changes in the repository that are not committed are in the way. Commit them there or put them aside, then try "
     "again"),
    (r"object file .{0,300} is empty|is corrupt|bad object|unable to read|missing (blob|tree|commit)|invalid object"
     r"|bad (tree|config|signature|index)|not a valid object|bad sha1|unable to resolve reference|broken ref"
     r"|index file (corrupt|smaller)",
     "the repository is damaged: git can't read something that it needs there. Ask the agent to run `git fsck` and to "
     "repair it, then try again"),
)]
_UNKNOWN_FAILURE = ("git failed. What it said is in the log, not here, since it can name folders of the host. Ask the agent "
                    "to check the repository (`git status`, `git fsck`), then try again, or ask the person who runs the "
                    "server to read the log")
_OUT_OF_TIME = "a command ran into its time limit. Try again; if it stays so, ask the person who runs the server"
_COMMAND_FAILED = "a command failed, and the log has the details. Ask the person who runs the server"
_FAILED = "something went wrong on the server, and the log has the details. Ask the person who runs the server"
_SAID_LAST = 2000       # characters at the end of stderr that a sentence is chosen by


def _known_failure(result: GitResult) -> str:
    """What to say of git's failure. Not by its stdout: that can be the content of the agent's files."""
    if result.refused is not None:
        return result.refused.shown
    said = result.err[-_SAID_LAST:]
    return next((known for pattern, known in _KNOWN_FAILURES if pattern.search(said)), _UNKNOWN_FAILURE)


def shown(error: BaseException) -> str:
    """What may be said outside the log of `error`. An error whose text is the harness's own has it as `shown`."""
    if isinstance(own := getattr(error, "shown", None), str) and own:
        return own
    if isinstance(error, subprocess.SubprocessError):       # its text is the whole command
        return _OUT_OF_TIME if isinstance(error, subprocess.TimeoutExpired) else _COMMAND_FAILED
    if isinstance(error, OSError):
        name = f" ({named(os.path.basename(os.fsdecode(error.filename)))})" if isinstance(error.filename, (str, bytes)) else ""
        return f"{error.strerror}{name}" if error.strerror else "a file could not be read or written"
    return _FAILED


def tell(what: str, error: BaseException, repo: str = "") -> str:
    """`shown(error)`, for a person to read, once the text of `error` is in the log as the reason for `what`. `repo`:
    the project's address, whose login stays out of both."""
    said = without_login(shown(error), repo)
    log.warning("%s: %r; shown as: %r", what, ending(str(error), repo, 2 * _SHOWN_MOST), said)
    return said


def _no_repository(repo: Path) -> Refusal:
    """With the folder's own name only: what is above it is the host's."""
    return Refusal(f"{named(repo.name)} is not a git repository. Ask the agent to restore its .git folder")


def cannot_read(path: str, why: str) -> Refusal:
    """For a file, or a repository, at `path` in the workspace, `.` for the workspace itself."""
    return Refusal(f"could not read {'the workspace' if path == '.' else named(path)}: {why}. Ask the agent to make it readable or to remove it, "
                   "then try again")


def git_could_not(what: str, result: GitResult, repo: str = "", ours: str = "") -> GitError:
    """`what`, or `ours` in its place, is the harness's own and is shown, with the fixed sentence for what git said in
    `result`. `repo`: the project's address."""
    return GitError(f"{what}: {ending(result.text, repo)}", shown=f"{ours or what}: {_known_failure(result)}")


def _failed(args: Sequence[str], result: GitResult) -> GitError:
    """For a git command that nobody has words for: only the fixed sentence is shown."""
    return GitError(f"git {' '.join(without_login(arg, arg) for arg in args)} failed: {ending(result.text)}",
                    shown=_known_failure(result))


def _why(e: OSError) -> str:
    """The reason alone: the text of the error has the whole path, too."""
    return e.strerror or type(e).__name__


def _os_error(what: str, e: OSError) -> GitError:
    return GitError(f"{what}: {e.strerror or e}", shown=f"{what}: {shown(e)}")


def _readable(path: str) -> str:
    """`path` from a lossless git call (`_run`) as a text that can be shown and stored."""
    path = re.sub("[\ud800-\udc7f\udd00-\udfff]", "\ufffd", path)     # which Windows can have in a name
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class NotSaved(Refusal):
    """A snapshot left out files whose names git takes into no commit (`git~1`, or a link named `.gitmodules`), or
    nested repositories whose commit can't be told; these stay as they were in the last commit. All the rest is
    committed; `committed` is what the snapshot would have returned."""

    def __init__(self, paths: list[str], unread: list[str], committed: bool):
        def shown(paths: list[str]) -> str:
            return several([named(path) for path in paths])
        said = []
        if paths:
            said.append(f"git can't store files of these names, so they were left out: {shown(paths)}. "
                        "Rename or remove them")
        if unread:
            said.append("the commit of these repositories in the workspace can't be read, so they were left as they "
                        f"were: {shown(unread)}. Their refs may be damaged, or in another format than `files`")
        super().__init__(". ".join(said))
        self.committed = committed


def require_host_git() -> None:
    """Refuse a host git operation on a workspace on Windows (`_REFUSE_HOST_GIT`), before it touches anything.

    Called where the workspace git state copy starts (`_resolve_workspace_git`, `_StateDir.open`), by entries that
    would write to a workspace before reaching it (`prepare`, the member and fork clones, a checkpoint rewind or fork
    of a git session, the `git_clone` tool's host clones), by the repo map's file listing, and by `git` itself before
    its `check=False` handling, so no caller reads a refusal as a failed git command ("no commits ahead", say). The
    manager answers the Changes view's refusal as an error (`HarnessError`), never as an empty diff.
    """
    if _REFUSE_HOST_GIT:
        raise Refusal("git operations on session workspaces aren't supported on Windows yet; "
                       "run git projects on a Linux or macOS host (#973)")


@dataclass
class GitResult:
    code: int
    out: str
    err: str
    refused: GitError | None = None     # git didn't run at all

    @property
    def text(self) -> str:
        return (self.out + self.err).strip()


def _resolve(path: Path) -> Path:
    r"""Path.resolve() without Windows' `\\?\` prefix, which breaks containment checks."""
    text = str(path.resolve())
    return Path(text[4:]) if text.startswith("\\\\?\\") else Path(text)


def _lexically_within(path: Path, root: Path) -> bool:
    """Whether normalised `path` lies in `root`, by string comparison only (no filesystem access)."""
    path_s, root_s = os.path.normcase(os.path.normpath(str(path))), os.path.normcase(os.path.normpath(str(root)))
    try:
        return os.path.commonpath([path_s, root_s]) == root_s
    except ValueError:
        return False


def _safe_config_key(key: str) -> bool:
    k = key.lower()
    if k in _SAFE_CONFIG_KEYS:
        return True
    parts = k.split(".")
    if len(parts) >= 3 and parts[0] == "remote" and parts[-1] in _SAFE_REMOTE_KEYS:
        return True
    if len(parts) >= 3 and parts[0] == "branch" and parts[-1] in _SAFE_BRANCH_KEYS:
        return True
    return False


GITLINK = 0o160000           # index mode of a submodule or another nested repository


def index_entries(raw: bytes):
    """(mode, file bytes, path) of each entry of a git index, read from the file itself rather than another git
    process. Only the version 2/3 layout git writes by default is parsed; another version yields nothing."""
    if len(raw) < 12 or raw[:4] != b"DIRC" or int.from_bytes(raw[4:8], "big") not in (2, 3):
        return
    version, count, pos = int.from_bytes(raw[4:8], "big"), int.from_bytes(raw[8:12], "big"), 12
    for _ in range(count):       # fixed 62-byte header (+2 extended flags), the path, NUL padding to 8 bytes
        if pos + 62 > len(raw):
            return
        mode, size = int.from_bytes(raw[pos + 24:pos + 28], "big"), int.from_bytes(raw[pos + 36:pos + 40], "big")
        flags = int.from_bytes(raw[pos + 60:pos + 62], "big")
        start = pos + 62 + (2 if version == 3 and flags & 0x4000 else 0)
        end = raw.find(b"\0", start)
        if end < 0:
            return
        yield mode, size, raw[start:end].decode("utf-8", "surrogateescape")
        pos += ((end - pos) // 8 + 1) * 8


# Settings that keep git out of submodules, for every host command in a workspace. They stand after the caller's own
# `-c` options and beat every config file. The last one is for another repository the workspace borrows objects from:
# git would start `git for-each-ref` there, and `true` lists nothing instead.
_NO_SUBMODULES = (
    "-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false", "-c", "push.recurseSubmodules=no",
    "-c", "diff.ignoreSubmodules=dirty", "-c", "diff.submodule=short", "-c", "status.submoduleSummary=false",
    "-c", "core.alternateRefsCommand=true",
)
_POINTER_ONLY = ("--ignore-submodules=dirty",)   # compares a submodule's pointer, not the files in it
# Every git command the host may run in a workspace, with the options it needs beside `_NO_SUBMODULES` because
# `.gitmodules` or the command's default beats the setting. Before adding one, check that it starts no git inside a
# submodule, also when it has nothing to do, fails or prints advice (tests/test_workspace_submodules.py). `add` is a
# case of its own: see `workspace_args`. `commit` isn't here: with nothing to commit it prints a status that looks into
# submodules whatever the settings and options say (`_commit_index`).
_WORKSPACE_COMMANDS: dict[str, tuple[str, ...]] = {
    "status": (*_POINTER_ONLY, "--no-show-stash"),      # a stash adds a line of its own
    "diff": _POINTER_ONLY, "log": _POINTER_ONLY, "show": _POINTER_ONLY,
    # On these two the setting is enough by itself: the option is a second lock.
    "fetch": ("--recurse-submodules=no",), "push": ("--recurse-submodules=no",),
    # Without -q a checkout ends with a list of the changed files, for which git looks into submodules.
    "clone": ("--no-recurse-submodules",), "checkout": ("--no-recurse-submodules", "-q"),
    "reset": ("--no-recurse-submodules",), "read-tree": ("--no-recurse-submodules",),
    "merge": ("--ff-only",),    # a merge of two lines of work looks into submodules when it can't be done
    **dict.fromkeys((
        "add", "cat-file", "checkout-index", "commit-tree", "config", "diff-tree", "for-each-ref", "gc",
        "hash-object", "init", "ls-files", "ls-remote", "ls-tree", "merge-base", "merge-tree", "mktree",
        "pack-objects",
        "pack-refs", "reflog", "remote", "rev-list", "rev-parse", "symbolic-ref", "update-index", "update-ref",
        "write-tree"), ()),
}
_VALUE_OPTIONS = ("-c", "-C", "--git-dir", "--work-tree")   # git's own options whose value is the next argument
# Options that would undo the above again, whatever stands before them.
_INTO_SUBMODULES = re.compile(r"--(recurse-submodules(?!=no$)|ignore-submodules(?!=dirty$)|submodule(?!=short$)|"
                              r"ff|no-ff|no-quiet)(=|$)")
# `checkout -m` merges the uncommitted work, and looks into submodules for it.
_CHECKOUT_MERGE = re.compile(r"-[^-]*m|--m|--conflict")


def holds_submodule(index: Path) -> bool:
    """Whether index file `index` has an entry for a nested repository. One in a layout `index_entries` can't read
    counts as having one; a missing one has none."""
    try:
        raw = index.read_bytes()
    except FileNotFoundError:
        return False
    if raw[:4] != b"DIRC" or int.from_bytes(raw[4:8], "big") not in (2, 3):
        return True
    # The bytes of the mode first: few indexes hold them, and reading the entries takes longer.
    return GITLINK.to_bytes(4, "big") in raw and any(mode == GITLINK for mode, _, _ in index_entries(raw))


def workspace_args(git_args: Sequence[str], own_index: Path | None = None) -> list[str]:
    """`git_args` (all that follows `git`) for a host command in a workspace, or in a clone made from one, so that
    it starts no git inside a submodule. The one place that decides this: whatever starts git there passes its
    arguments through here, and a command that isn't in `_WORKSPACE_COMMANDS` is refused (ValueError).

    `git add` starts `git status` inside each submodule its index lists, and has no option against it. It is allowed
    only on `own_index`, an index file that is the caller's alone and lists none; `git` replaces an `add -A` on a
    workspace's own index (`_add_all`).
    """
    args = list(git_args)
    at = 0
    while at < len(args) and args[at].startswith("-"):
        at += 2 if args[at] in _VALUE_OPTIONS else 1
    command = args[at] if at < len(args) else ""
    if command not in _WORKSPACE_COMMANDS:
        raise ValueError(f"git {command or '(no command)'} isn't one of the host's git commands in a workspace")
    rest = args[at + 1:]
    options = rest[:rest.index("--")] if "--" in rest else rest
    for option in options:
        if _INTO_SUBMODULES.match(option) or command == "checkout" and _CHECKOUT_MERGE.match(option):
            raise ValueError(f"git {command} {option} would go into submodules")
    if command == "add" and (own_index is None or holds_submodule(own_index)):
        raise ValueError("git add needs an index of the caller's own that lists no submodule")
    return [*args[:at], *_NO_SUBMODULES, command, *_WORKSPACE_COMMANDS[command], *rest]


def _run(git_args: list[str], timeout: float = 600, check: bool = True, input_: str | None = None,
         env: dict | None = None, cwd: str | None = None, lossless: bool = False, trusted: bool = False,
         own_index: Path | None = None) -> GitResult:
    """`lossless`: stdout is decoded with surrogate escapes and no newline translation, so
    `out.encode("utf-8", "surrogateescape")` gives git's exact bytes back, and `input_` is encoded the same way.
    `trusted`: the command is for the owner's source repository, so it runs as given; any other goes through
    `workspace_args`, which `own_index` is for, and fetches no missing object."""
    command = list(git_args) if trusted else workspace_args(git_args, own_index)
    if not trusted:
        env = {**(os.environ if env is None else env), **NO_LAZY_FETCH}
    try:
        proc = subprocess.run(
            ["git", *command],
            input=input_.encode("utf-8", "surrogateescape") if lossless and input_ is not None else input_,
            capture_output=True, text=not lossless, encoding=None if lossless else "utf-8",
            errors=None if lossless else "replace",
            timeout=timeout, stdin=None if input_ is not None else subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env, cwd=cwd,
        )
    except subprocess.TimeoutExpired as e:  # its text is the whole command
        raise subprocess.TimeoutExpired([without_login(arg, arg) for arg in ("git", *git_args)], e.timeout) from None
    out, err = proc.stdout, proc.stderr
    if lossless:
        out, err = out.decode("utf-8", "surrogateescape"), err.decode("utf-8", "replace")
    result = GitResult(proc.returncode, out, err)
    if check and proc.returncode != 0:
        raise _failed(git_args[:6], result)
    return result


def _isolate_env() -> dict:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_EDITOR"] = "true"
    env["GIT_PAGER"] = "cat"
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_ASKPASS"] = env.get("GIT_ASKPASS") or ""
    # Host-side git reads the repository's own objects, the ones a push sends.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _pointer_parts(text: str, base: tuple[str, ...], work_tree: Path, what: str) -> tuple[str, ...]:
    """The path, as components below `work_tree`, that a `gitdir:` or `commondir` pointer names; `base` is the
    directory holding the pointer, also as components.

    The pointer is workspace content, so it is checked as a string, before any filesystem call: a target outside the
    workspace (an absolute or `..` path, a UNC, device or drive-relative path, NUL) is refused. The caller then walks
    the components through held directory handles that refuse links (`_open_parts`); nothing is ever resolved.
    """
    refused = Refusal(f"refusing git {what} outside the workspace")
    if not text or "\0" in text or text.startswith(("\\\\", "//")):
        raise refused
    pure = PureWindowsPath(text) if os.name == "nt" else PurePosixPath(text)
    if pure.drive and not pure.root:  # drive-relative (C:dir) or a bare UNC drive
        raise refused
    candidate = Path(os.path.normpath(str(pure if pure.is_absolute() else work_tree.joinpath(*base) / pure)))
    if not _lexically_within(candidate, work_tree):
        raise refused
    parts = candidate.relative_to(work_tree).parts
    # Windows reads `name.` and `name ` as `name` (so `.. ` as `..`) and `a:b` as a stream: refuse such components.
    if any(part != part.rstrip(". ") or ":" in part for part in parts):
        raise refused
    return parts


@contextmanager
def _open_parts(root: _StateDir, parts: tuple[str, ...], what: str):
    """Yield the directory `parts` below `root`, opened one component at a time through the held parent, so no
    component can be a link (or become one) on the way."""
    opened: list[_StateDir] = []
    current = root
    try:
        for part in parts:
            try:
                kind = current.kind(part)
            except OSError as e:
                if e.errno != errno.ENAMETOOLONG:
                    raise
                kind = _MISSING
            if kind == _MISSING:
                raise Refusal(f"git {what} {named('/'.join(parts))} does not exist")
            if kind != _DIR:
                raise Refusal(f"refusing git {what} through a link")
            try:
                current = current.subdir(part)
            except PermissionError as e:  # the sandbox's user owns it, say
                raise Refusal(f"permission denied for git {what} {named('/'.join(parts))}") from e
            except (OSError, GitError) as e:  # a link swapped in after the check
                raise Refusal(f"refusing git {what} through a link") from e
            opened.append(current)
            if current.fd is not None and len(opened) > 1:      # Windows holds the folders above as well
                opened.pop(0).close()
        yield current
    finally:
        for state in reversed(opened):
            state.close()


def _read_pointer(state: _StateDir, name: str) -> str:
    """The text of pointer file `name`, opened as a regular file without following links."""
    try:
        fd = state.open_read(name)
    except (OSError, GitError) as e:
        raise Refusal(f"refusing git pointer {named(name)}: not a regular file") from e
    with os.fdopen(fd, "rb") as handle:
        text = handle.read(_REF_BYTES + 1)
    if len(text) > _REF_BYTES:
        raise _too_large(name, _REF_BYTES)
    return text.decode("utf-8", errors="replace")


def _gitdir_line(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line.lower().startswith("gitdir:"):
            return line.split(":", 1)[1].strip().strip('"')
    raise Refusal("invalid gitdir pointer")


def _resolve_workspace_git(repo: Path, within: Path | None = None) -> tuple[Path, Path, Path]:
    """Return (git dir for index, metadata dir for objects/refs/config, work tree).

    Follows `.git` files and `commondir` only when the target stays inside `within` (default `repo`), through no
    link. Linked worktrees store the index in the worktree git dir and objects/refs/config in the common dir; a
    submodule (`repo` below an outer repository `within`) keeps its git dir under the outer `.git/modules`. Pointer
    files are read, and their targets walked, through held directory handles that never follow a link; pointer
    contents are never resolved (see `_pointer_parts`). With `within`, `repo` is workspace content too: it must lie
    lexically inside `within` and is walked the same way.
    """
    require_host_git()
    if within is None:
        work_tree = bound = _resolve(repo)  # the daemon's own workspace path, not workspace content
        top: tuple[str, ...] = ()
    else:
        bound = _resolve(within)
        lexical = Path(os.path.normpath(str(bound / repo)))
        if not _lexically_within(lexical, bound):
            raise Refusal("refusing git work tree outside the workspace")
        top = lexical.relative_to(bound).parts
        work_tree = bound.joinpath(*top)
    try:
        root = _StateDir.open(bound)
    except OSError as e:
        raise _no_repository(repo) from e
    with root, _open_parts(root, top, "work tree") as tree:
        kind = tree.kind(".git")
        if kind == _MISSING:
            raise _no_repository(repo)
        if kind == _FILE:
            git_parts = _pointer_parts(_gitdir_line(_read_pointer(tree, ".git")), top, bound, "directory")
        elif kind == _DIR:
            git_parts = (*top, ".git")
        else:
            raise Refusal("refusing git directory outside the workspace")
        meta_parts = git_parts
        with _open_parts(root, git_parts, "directory") as git_dir:
            common = git_dir.kind("commondir")
            if common == _FILE:
                target = _read_pointer(git_dir, "commondir").strip()
                meta_parts = _pointer_parts(target, git_parts, bound, "commondir")
            elif common != _MISSING:
                raise Refusal("refusing git commondir outside the workspace")
        if meta_parts != git_parts:
            with _open_parts(root, meta_parts, "commondir"):
                pass
    return bound.joinpath(*git_parts), bound.joinpath(*meta_parts), work_tree


_isjunction = getattr(os.path, "isjunction", lambda _path: False)  # Python 3.12+; Windows junctions are links too
_O_BINARY = getattr(os, "O_BINARY", 0)
# Read state files without following a final-component link and without blocking on a FIFO (POSIX only).
_NOFOLLOW_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | _O_BINARY
# How the state copy keeps a path component the workspace swaps for a link mid-copy from redirecting a read or write:
# - POSIX: directory descriptors opened without following links, and *at calls relative to them.
# - Windows (no *at calls): every directory on the path is opened as itself (never through a reparse point) and held
#   open without FILE_SHARE_DELETE for the whole copy, so it can be neither renamed nor deleted, and the checked path
#   through it cannot change. Files are opened as themselves and verified regular.
# Elsewhere the copy refuses to run (fail closed).
_FD_OPS = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd
           and os.stat in os.supports_dir_fd and os.mkdir in os.supports_dir_fd and os.rename in os.supports_dir_fd
           and os.unlink in os.supports_dir_fd and os.rmdir in os.supports_dir_fd and os.scandir in os.supports_fd
           and os.chmod in os.supports_fd and os.utime in os.supports_fd)
_WIN_HANDLES = sys.platform == "win32"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_MISSING, _FILE, _DIR, _OTHER = "missing", "file", "dir", "other"
# Win32 constants (winnt.h, fileapi.h) that _winapi does not export.
_SHARE_READ_WRITE, _SHARE_DELETE = 0x1 | 0x2, 0x4
_GENERIC_READ, _FILE_LIST_DIRECTORY, _FILE_READ_ATTRIBUTES, _OPEN_EXISTING = 0x80000000, 0x1, 0x80, 3
_FLAG_BACKUP_SEMANTICS, _FLAG_OPEN_REPARSE_POINT = 0x02000000, 0x00200000
_ATTRIBUTE_DIRECTORY, _ATTRIBUTE_REPARSE_POINT = 0x10, 0x400


if sys.platform == "win32":
    import _winapi
    import msvcrt

    def _win_open(path: Path, directory: bool) -> int:
        """A descriptor on `path` itself, never on what a reparse point (symlink, junction) names (Windows only).

        A directory is opened without FILE_SHARE_DELETE: while the descriptor is open, the directory cannot be renamed or
        deleted. A file is opened for reading. Either is refused unless it is a plain directory or regular file.
        """
        # FILE_LIST_DIRECTORY is a data right: a handle with attribute rights alone takes no part in share-mode
        # checks, so it would not stop a rename.
        access = _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES if directory else _GENERIC_READ
        share = _SHARE_READ_WRITE if directory else _SHARE_READ_WRITE | _SHARE_DELETE
        flags = _FLAG_OPEN_REPARSE_POINT | (_FLAG_BACKUP_SEMANTICS if directory else 0)
        handle = _winapi.CreateFile(str(path), access, share, _winapi.NULL, _OPEN_EXISTING, flags, _winapi.NULL)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | _O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        attributes = os.fstat(fd).st_file_attributes
        if attributes & _ATTRIBUTE_REPARSE_POINT or bool(attributes & _ATTRIBUTE_DIRECTORY) != directory:
            os.close(fd)
            raise Refusal(f"refusing symlinked or special git state {named(path.name)}")
        return fd
else:
    def _win_open(path: Path, directory: bool) -> int:
        raise Refusal("Windows handles are unavailable on this platform")


class _StateDir:
    """A directory of git state, addressed by entry name, that never follows a link (see `_FD_OPS`, `_WIN_HANDLES`).

    POSIX: `fd` is the directory's descriptor and every call passes the bare name with `dir_fd=fd`. Windows: `pins`
    hold this directory (and, for the opened root, each directory above it) open, and calls take the full path.
    """

    def __init__(self, path: Path, fd: int | None = None, pins: list[int] | None = None):
        self.path, self.fd, self.pins = path, fd, pins or []
        # For a folder that copies of a workspace's git state go into: what counts them (`count_state`), and the folder
        # of the git dir that it is or lies in (`refs` or `logs`).
        self.taken: _Taken | None = None
        self.part = ""

    @classmethod
    def open(cls, path: Path) -> _StateDir:
        """Open an existing canonical directory, refusing a link anywhere on its path (one swapped in after the path
        was resolved, say)."""
        require_host_git()  # so the Windows handle path below is unreachable until #973 step 3
        if _FD_OPS:
            fd = os.open(path.anchor, _DIR_FLAGS)
            try:
                for part in path.parts[1:]:
                    child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                    os.close(fd)
                    fd = child
            except BaseException:
                os.close(fd)
                raise
            return cls(path, fd)
        if not _WIN_HANDLES:
            raise Refusal("host git isolation needs descriptor-relative or handle-held file access, "
                           "which this platform lacks")
        state = cls(path)
        try:
            current = Path(path.anchor)
            state.pins.append(_win_open(current, True))
            for part in path.parts[1:]:
                current = current / part
                state.pins.append(_win_open(current, True))
        except BaseException:
            state.close()
            raise
        return state

    def __enter__(self) -> _StateDir:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        while self.pins:
            os.close(self.pins.pop())

    def _at(self, name: str) -> str:
        return name if self.fd is not None else str(self.path / name)

    def kind(self, name: str) -> str:
        where = self._at(name)
        if self.fd is None and _isjunction(where):
            return _OTHER
        try:
            mode = os.stat(where, dir_fd=self.fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return _MISSING
        return _FILE if stat.S_ISREG(mode) else _DIR if stat.S_ISDIR(mode) else _OTHER

    def names(self) -> list[str]:
        with os.scandir(self.fd if self.fd is not None else self.path) as entries:
            names = [entry.name for entry in itertools.islice(entries, _FOLDER_ENTRIES + 1)]
        if len(names) > _FOLDER_ENTRIES:
            raise StateLimit(f"the workspace's git folder has more than {_FOLDER_ENTRIES} entries in "
                             f"{named(self.path.name)}; remove those that it doesn't need")
        if _WINDOWS_NAMES:
            for name in names:
                if _ambiguous_windows_name(name):
                    raise Refusal(f"refusing git state entry {named(name)}: an ambiguous Windows name")
        return names

    def subdir(self, name: str) -> _StateDir:
        if self.fd is not None:
            return _StateDir(self.path / name, os.open(name, _DIR_FLAGS, dir_fd=self.fd))
        return _StateDir(self.path / name, pins=[_win_open(self.path / name, True)])

    def open_or_create_subdir(self, name: str) -> _StateDir:
        """The subdirectory `name`, created if missing; anything else in its place is refused, not replaced."""
        kind = self.kind(name)
        if kind == _MISSING:
            os.mkdir(self._at(name), dir_fd=self.fd)
        elif kind != _DIR:
            raise Refusal(f"refusing git state directory {named(name)}: not a plain directory")
        return self.subdir(name)

    def ensure_subdir(self, name: str) -> _StateDir:
        """The subdirectory `name`, created first; anything else in its place (a link, a file) is removed."""
        kind = self.kind(name)
        if kind not in (_DIR, _MISSING):
            self.remove(name)
        if kind != _DIR:
            os.mkdir(self._at(name), dir_fd=self.fd)
        return self.subdir(name)

    def remove(self, name: str) -> None:
        """Remove a file or link entry itself (never what a link points to) with one call that never recurses; a
        missing entry is fine. A directory is refused, and one raced in after the check fails the call: a caller
        that means to delete a directory uses `remove_tree`."""
        kind = self.kind(name)
        if kind == _MISSING:
            return
        if kind == _DIR:
            raise Refusal(f"refusing to remove git state directory {named(name)}")
        where = self._at(name)
        if self.fd is None and _isjunction(where):
            os.rmdir(where)  # the junction itself, not its target; rmdir never removes a non-empty directory
        else:
            os.unlink(where, dir_fd=self.fd)

    def remove_tree(self, name: str) -> None:
        """Remove directory `name` and its contents, for a caller that decided to delete that directory. The walk
        goes through the opened directory (`subdir`, which never follows a link), and each entry is removed by its
        own type: files and links with `remove`, directories with `remove_tree`."""
        with self.subdir(name) as sub:
            for child in sub.names():
                if sub.kind(child) == _DIR:
                    sub.remove_tree(child)
                else:
                    sub.remove(child)
        os.rmdir(self._at(name), dir_fd=self.fd)  # never removes a non-empty directory

    def _discard(self, temp: str) -> None:
        """Best-effort cleanup of this object's own temp file after a failure: non-recursive, so anything but a
        file or link at that name is left alone, and a cleanup error never replaces the original one."""
        with suppress(OSError, GitError):
            self.remove(temp)

    def open_read(self, name: str) -> int:
        """A descriptor on regular file `name`, never through a link."""
        if self.fd is None:
            return _win_open(self.path / name, False)
        fd = os.open(name, _NOFOLLOW_READ, dir_fd=self.fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise Refusal(f"refusing git state {named(name)}: not a regular file")
        return fd

    def read_bytes(self, name: str, offset: int = 0, most: int = -1) -> bytes:
        """The content of regular file `name` from `offset` on (`most` bytes of it, if given), never through a link."""
        with os.fdopen(self.open_read(name), "rb") as handle:
            handle.seek(offset)
            if most >= 0:       # Python sets aside what is asked for
                most = min(most, max(0, os.fstat(handle.fileno()).st_size - offset) + 1)
            return handle.read(most)

    def read_whole(self, name: str, most: int) -> bytes:
        """The content of regular file `name`, never through a link, unless it is larger than `most` bytes
        (`StateLimit`)."""
        data = self.read_bytes(name, most=most + 1)
        if len(data) > most:
            raise _too_large(name, most)
        return data

    def append(self, name: str, data: bytes) -> None:
        """Append `data` to regular file `name`, created if missing. One write in append mode, so a line another
        process appends at the same time is kept. A file this user may not write, or one with another hard link
        (which may lie outside the workspace), is replaced by a longer copy instead of written in place."""
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | \
            getattr(os, "O_NONBLOCK", 0) | _O_BINARY
        try:
            fd = os.open(self._at(name), flags, 0o666, dir_fd=self.fd)
        except PermissionError:
            fd = None
        if fd is not None:
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise Refusal(f"refusing git state {named(name)}: not a regular file")
                if st.st_nlink == 1:
                    _write_all(fd, data)
                    return
            finally:
                os.close(fd)

        def fill(out: int) -> None:
            source = self.open_read(name)
            try:
                st = os.fstat(source)
                os.lseek(out, _copy_data(source, out, st), os.SEEK_SET)
            finally:
                os.close(source)
            _write_all(out, data)
            if self.fd is not None:
                os.chmod(out, stat.S_IMODE(st.st_mode) & 0o777)

        self._replace(name, fill, 0o600)

    def write(self, name: str, source_fd: int) -> None:
        """Copy `source_fd` to `name` through a new temp file renamed over it, so a link at `name` is replaced rather
        than written through. The short temp name starts with a dot and ends in `.lock`: git never reads it as a ref,
        and its length doesn't depend on `name`. The copy goes no further than the size now, since the file may be
        growing, and counts in a folder for copies (`count_state`)."""
        st = os.fstat(source_fd)
        if self.taken is not None:
            assert self.fd is not None
            self.taken.count_file(self.part, name, st.st_size, self.fd)

        def fill(out: int) -> None:
            _copy_data(source_fd, out, st)
            if self.fd is not None:  # Windows keeps the new file's defaults: no mode bits, times unused by git
                os.chmod(out, stat.S_IMODE(st.st_mode))
                os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))

        self._replace(name, fill, 0o600)

    def write_bytes(self, name: str, data: bytes, mode: int = 0o600) -> None:
        """Write `data` to `name` the same way as `write`. The temp file is owner-only while the content goes in;
        then it takes the permission bits of the regular file it replaces, so a mode is kept and never widened. A
        new file gets `mode`."""
        try:
            existing = os.stat(self._at(name), dir_fd=self.fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            existing = stat.S_IFREG | mode

        def fill(out: int) -> None:
            _write_all(out, data)
            if self.fd is not None and stat.S_ISREG(existing):  # Windows has no mode bits to keep
                os.chmod(out, stat.S_IMODE(existing) & 0o777)

        self._replace(name, fill, 0o600)

    def unlink_file(self, name: str) -> None:
        """Remove regular file `name`; a missing one is fine, anything else is refused. The removal is one unlink
        call (relative to the held directory on POSIX), which never removes a directory, let alone its contents, so
        a directory raced in after the check fails the call. A link raced in is itself removed, never its target."""
        kind = self.kind(name)
        if kind == _MISSING:
            return
        if kind != _FILE:
            raise Refusal(f"refusing symlinked or special git state {named(name)}")
        os.unlink(self._at(name), dir_fd=self.fd)

    def _replace(self, name: str, fill, mode: int) -> None:
        temp = _temp_name()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | _O_BINARY
        out = os.open(self._at(temp), flags, mode, dir_fd=self.fd)
        try:
            try:
                fill(out)
            finally:
                os.close(out)
            os.replace(self._at(temp), self._at(name), src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except BaseException:
            self._discard(temp)
            raise


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:  # os.write may write less than asked
        view = view[os.write(fd, view):]


# Windows rewrites some names on the way from a full path to a file (trailing dots and spaces dropped, device names
# such as CON or COM1 mapped to devices), so a name read from a directory listing may not reach the same entry when
# used again. Git never writes such names into its ref state; refuse them there.
_WINDOWS_NAMES = sys.platform == "win32"
_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{port}{digit}" for port in ("COM", "LPT") for digit in "123456789\u00b9\u00b2\u00b3"}


def _ambiguous_windows_name(name: str) -> bool:
    return (name != name.rstrip(". ") or any(c in name for c in '<>:"/\\|?*') or any(ord(c) < 32 for c in name)
            or name.split(".")[0].rstrip(" ").upper() in _WINDOWS_DEVICES)


def _temp_name() -> str:
    return f".tmp-{secrets.token_hex(8)}.lock"


def _is_link(path: Path) -> bool:
    return path.is_symlink() or _isjunction(path)


def _copy_state_file(src: _StateDir, dst: _StateDir, name: str, in_ref_tree: bool) -> None:
    """Copy file `name`. A directory at `name` in `dst` is removed only `in_ref_tree` (refs, logs), where git
    switches a ref between directory and file; at the top level (HEAD, FETCH_HEAD, ...) it is refused and kept.
    A file another git process removed since it was listed is skipped."""
    try:
        source_fd = src.open_read(name)
    except FileNotFoundError:
        return
    try:
        kind = dst.kind(name)
        if kind == _DIR:  # Windows renames over neither a directory nor a directory link
            if not in_ref_tree:
                raise Refusal(f"refusing git state {named(name)}: a directory where a file belongs")
            dst.remove_tree(name)
        elif kind != _FILE:  # a link of any kind, removed itself
            dst.remove(name)
        dst.write(name, source_fd)
    finally:
        os.close(source_fd)


def _mirror_tree(src: _StateDir, dst: _StateDir, depth: int = 0) -> None:
    """Copy `src` onto `dst`, then remove dest entries that `src` no longer has.

    `shutil.copytree(..., dirs_exist_ok=True)` only adds/overwrites, so a fetch
    `--prune` in the isolated git-dir would otherwise leave stale loose refs in
    the real repository. Links and special files are refused in `src`; in `dst` they are replaced, never followed.
    Git in the container may be working in `src`: its lock files are not refs (no ref name ends in `.lock`) and are
    not copied, and an entry it removed since the listing is skipped.
    """
    if depth > _STATE_DEPTH:
        raise _too_deep()
    seen, names = set(), src.names()
    if dst.taken is not None:
        assert dst.fd is not None
        dst.taken.count_state("names", len(names), dst.fd)
        dst.taken.count_state("bytes", len(names) * _BLOCK, dst.fd)
    for name in names:
        kind = src.kind(name)
        if kind == _MISSING or kind == _FILE and name.endswith(".lock"):
            continue
        seen.add(name)
        if kind == _DIR:
            try:
                sub = src.subdir(name)
            except FileNotFoundError:  # git removes a ref directory its last ref left
                seen.discard(name)
                continue
            with sub as sub_src, dst.ensure_subdir(name) as sub_dst:
                sub_dst.taken, sub_dst.part = dst.taken, dst.part
                _mirror_tree(sub_src, sub_dst, depth + 1)
        elif kind == _FILE:
            _copy_state_file(src, dst, name, in_ref_tree=True)
        else:
            raise Refusal(f"refusing symlinked or special git state {named(name)}")
    for name in sorted(dst.names()):
        if name not in seen:  # a ref (or a ref namespace directory) the source no longer has
            if dst.kind(name) == _DIR:
                dst.remove_tree(name)
            else:
                dst.remove(name)


def _copy_top_file(src: _StateDir, dst: _StateDir, name: str) -> None:
    """Copy top-level state file `name` if there is one; a link or anything but a regular file is refused."""
    kind = src.kind(name)
    if kind == _FILE:
        _copy_state_file(src, dst, name, in_ref_tree=False)
    elif kind != _MISSING:
        raise Refusal(f"refusing symlinked or special git state {named(name)}")


def _copy_state_once(src: _StateDir, dst: _StateDir) -> None:
    """Copy the ref state from `src` to `dst`, in the order git reads it.

    HEAD before the refs: a branch the container creates and checks out in between is then not yet HEAD's, rather than
    missing. Loose refs before packed-refs: a ref it packs in between is then found in one or the other.
    """
    _copy_top_file(src, dst, "HEAD")
    for name in _STATE_DIRS:
        kind = src.kind(name)
        if kind == _DIR:
            with src.subdir(name) as sub_src, dst.ensure_subdir(name) as sub_dst:
                sub_dst.taken, sub_dst.part = dst.taken, name
                _mirror_tree(sub_src, sub_dst)
        elif kind != _MISSING:
            raise Refusal(f"refusing symlinked or special git state {named(name)}")
    for name in _STATE_FILES:
        if name != "HEAD":
            if src.kind(name) == _MISSING and dst.kind(name) == _FILE:  # left by an earlier try
                dst.remove(name)
            _copy_top_file(src, dst, name)


def _head_resolves(git_dir: _StateDir) -> bool:
    """Whether HEAD in `git_dir` is a commit id or names a branch that is there."""
    head = (_read_if_file(git_dir, "HEAD") or b"").strip()
    if not head.startswith(b"ref:"):
        return bool(head)
    ref = os.fsdecode(head.removeprefix(b"ref:").strip())
    return _under_refs(ref) and (_read_if_file(git_dir, ref) is not None
                                 or ref in _packed_refs(_read_if_file(git_dir, "packed-refs") or b""))


def _copy_git_state(src: Path | _HostCall, dst: Path, taken: _Taken | None = None) -> None:
    """Copy the ref state (`_STATE_FILES`, `_STATE_DIRS`) from git dir `src` to git dir `dst`, both canonical paths.
    `taken` counts it. For a finished host call (`_HostCall`), only what its git changed is written to `dst`
    (`_write_back`).

    If HEAD in `src` changed during the copy, the copy is made again, `_COPY_TRIES` times in all. If it changed during
    the last one too, that copy is kept when its HEAD resolves in it, and is a GitError otherwise.

    Fails closed with GitError on a link or special file in `src`, or a state entry of the wrong type.
    """
    try:
        if isinstance(src, _HostCall):  # here, so that both directions of the copy go through one function (#426)
            with _StateDir.open(dst) as d:
                _write_back(src, d)
            return
        # `dst` is created, if missing, under its checked parent, so a link swapped onto its path creates nothing.
        with _StateDir.open(src) as s, _StateDir.open(dst.parent) as parent, \
                parent.open_or_create_subdir(dst.name) as d:
            d.taken = taken
            before = dict(taken.state) if taken is not None else {}
            for number in range(_COPY_TRIES):
                if number and taken is not None:        # the copy is made anew, and so is the count
                    _clear_state(d)
                    taken.give_state_back(before)
                _copy_state_once(s, d)
                if _read_if_file(s, "HEAD") == _read_if_file(d, "HEAD"):
                    return
                # The container switched, deleted or renamed the branch meanwhile: the copied HEAD's may be missing.
            if not _head_resolves(d):
                raise Refusal("could not copy git state: the workspace's HEAD kept changing")
    except GitError:
        raise
    except OSError as e:  # a link or a type change raced in after a check (ELOOP, ENOTDIR, ...): fail closed
        if e.errno in (errno.ENOSPC, errno.EDQUOT) and not isinstance(src, _HostCall):
            raise _no_room(_why(e), StateLimit) from e
        raise _os_error("could not copy git state", e) from e


def _clear_state(copy: _StateDir) -> None:
    """Remove the ref state from a git dir of the host's own."""
    for name in (*_STATE_DIRS, *_STATE_FILES):
        if copy.kind(name) == _DIR:
            copy.remove_tree(name)
        else:
            copy.remove(name)


# ---------------------------------------------------------------- writing a host call's ref changes back (#1164)

@dataclass(frozen=True)
class _RefState:
    """The ref state of a throwaway git dir at one moment."""
    refs: dict[str, bytes]             # full ref name to value (a commit id or `ref: <target>`), loose over packed
    files: dict[str, bytes]            # `_STATE_FILES` that exist, with their content
    logs: dict[str, tuple[int, int]]   # reflog (`HEAD`, `refs/heads/main`) to its inode and size

    @classmethod
    def read(cls, git_dir: Path, count: Callable[[int, int], None] | None = None) -> _RefState:
        """`count` is told how many names each folder has, and bytes each ref."""
        refs: dict[str, bytes] = {}
        logs: dict[str, tuple[int, int]] = {}

        def walk(directory: _StateDir, prefix: str, visit) -> None:
            if prefix.count("/") > _STATE_DEPTH + 2:        # `refs/` is a part of it
                raise _too_deep()
            names = directory.names()
            if count is not None:
                count(len(names), 0)
            for name in names:
                if directory.kind(name) == _DIR:
                    with directory.subdir(name) as sub:
                        walk(sub, f"{prefix}{name}/", visit)
                elif not name.endswith(".lock"):
                    visit(directory, name, prefix + name)

        def ref(directory: _StateDir, name: str, full: str) -> None:
            refs[full] = directory.read_whole(name, _REF_BYTES).strip()
            if count is not None:
                count(0, len(refs[full]))

        def log(directory: _StateDir, name: str, full: str) -> None:
            st = os.stat(directory._at(name), dir_fd=directory.fd, follow_symlinks=False)
            logs[full] = (st.st_ino, st.st_size)

        with _StateDir.open(git_dir) as d:
            files = {name: d.read_whole(name, _most_of(name)) for name in _STATE_FILES if d.kind(name) != _MISSING}
            refs.update(_packed_refs(files.get("packed-refs", b"")))
            if d.kind("refs") != _MISSING:      # a link is refused
                with d.subdir("refs") as sub:
                    walk(sub, "refs/", ref)
            if d.kind("logs") == _DIR:
                with d.subdir("logs") as sub:
                    walk(sub, "", log)
        return cls(refs, files, logs)


@dataclass(frozen=True)
class _HostCall:
    """A host git call's throwaway git dir, with its ref state as copied in, before its git ran."""
    git_dir: Path
    before: _RefState


class _RefConflict(Refusal):
    """A ref (or state file) the host changed is no longer what the host read: the container's value stays."""


class _EntryLock:
    """Git's own lock on entry `name` of `directory`: the file `<name>.lock`, created exclusively. While it is held no
    other git process changes the entry, so the entry can be compared and then replaced."""

    def __init__(self, directory: _StateDir, name: str, fd: int, most: int):
        self.directory, self.name, self.fd, self.held = directory, name, fd, True
        self.most = most        # bytes that the entry may have

    def current(self) -> bytes | None:
        """The entry's content, or None when there is no file (git may leave an empty directory at a ref's name)."""
        kind = self.directory.kind(self.name)
        if kind not in (_FILE, _DIR, _MISSING):
            raise Refusal(f"refusing symlinked or special git state {named(self.name)}")
        return self.directory.read_whole(self.name, self.most) if kind == _FILE else None

    def commit(self, data: bytes, times: tuple[int, int] | None = None) -> None:
        """Make `data` the entry's content: written to the lock file, which is renamed over the entry. `times`: its
        access and modification time, in nanoseconds."""
        _write_all(self.fd, data)
        if times is not None:
            os.utime(self.fd, ns=times)
        at = self.directory
        os.replace(at._at(f"{self.name}.lock"), at._at(self.name), src_dir_fd=at.fd, dst_dir_fd=at.fd)
        self.held = False

    def release(self) -> None:
        os.close(self.fd)
        if self.held:  # after a commit the name may already be another process's lock
            self.directory._discard(f"{self.name}.lock")


@contextmanager
def _entry_lock(root: _StateDir, path: str, deadline: float):
    """Hold the `_EntryLock` on `path` below `root`, creating its directories through held handles that refuse links.
    Raises `_RefConflict` when another process keeps it locked until `deadline` (tried once if that has passed), or
    when a ref sits where a directory must be."""
    *parents, name = path.split("/")
    while True:
        opened: list[_StateDir] = []
        try:
            at = root
            try:
                for part in parents:
                    if at.kind(part) == _FILE:
                        raise _RefConflict(f"{named(path)}: {named(part)} is a ref there")
                    at = at.open_or_create_subdir(part)
                    opened.append(at)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | _O_BINARY
                fd = os.open(at._at(f"{name}.lock"), flags, 0o666, dir_fd=at.fd)
            except (FileExistsError, FileNotFoundError) as e:  # locked, or git removed an empty directory under us
                if time.monotonic() >= deadline:
                    raise _RefConflict(f"{named(path)} is locked by another git process") from e
                _sleep(0.02)
                continue
            lock = _EntryLock(at, name, fd, _most_of(path))
            try:
                yield lock
            finally:
                lock.release()
            return
        finally:
            for state in reversed(opened):
                state.close()


def _packed_refs(data: bytes) -> dict[str, bytes]:
    """The refs in a packed-refs file; comment lines and peeled tags (`^<id>`) are not refs. Every line that git writes
    but the first has a commit id, so a file of a size has no more than so many of them."""
    refs = {}
    if data.count(b"\n") > len(data) // 40 + 1:
        raise StateLimit("the workspace's packed-refs has lines that git doesn't write; remove them")
    for line in data.split(b"\n"):
        value, _, name = line.partition(b" ")
        if name and not line.startswith((b"#", b"^")):
            refs[os.fsdecode(name)] = value
    return refs


# What `git check-ref-format` refuses anywhere in a ref name: control characters, space and ~^:?*[\, `..`, `@{`, an empty
# component, one that starts with `.` or ends in `.lock`, and a `.` at the end.
_NO_REF_NAME = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(/|\Z)|(?:[/.]\Z)")


def _under_refs(name: str) -> bool:
    """Whether `name` is a ref name under refs/ that git itself would take. Anything else is no name to follow, write
    or write back: git makes the path of a ref's file from its name, so `..` in it would lead out of the git dir."""
    return name.startswith("refs/") and not _NO_REF_NAME.search(name)


def _shown_name(name: str) -> str:
    """A refused ref name for an error: its start, and an address in it without the login, which the cut could split
    so that `without_login` no longer sees it."""
    before, at, after = name.rpartition("@")
    if ":" in before:
        before = "/".join([*before.partition(":")[0].split("/")[:-1], "..."])
    return named(f"{before}{at}{after}")


def branch_ref(branch: str) -> str:
    """`refs/heads/<branch>`; GitError when that is no ref name."""
    ref = f"refs/heads/{branch}"
    if not _under_refs(ref):
        raise Refusal(f"refusing git branch name {_shown_name(branch)}")
    return ref


def _symbolic(value: bytes) -> str | None:
    """The name a symbolic ref leads to, read as git reads it, or None for any other value."""
    return os.fsdecode(value[4:].strip()) if value.startswith(b"ref:") else None


def head_names(head: bytes) -> tuple[str, str]:
    """What the content of a HEAD file says: ("", ref) for a branch, (commit id, "") for a detached HEAD. GitError for
    anything else."""
    ref = _symbolic(head)
    if ref is None:
        commit = (head.split() or [b""])[0].decode("ascii", "replace")
        if _COMMIT_ID.fullmatch(commit) and head.startswith(commit.encode()):
            return commit, ""
    elif ref.startswith("refs/heads/") and _under_refs(ref):
        return "", ref
    raise Refusal("refusing git HEAD: it holds neither a commit id nor the name of a branch")


_COMMIT_ID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def _check_ref_state(state: _RefState) -> None:
    """Refuse (GitError) a workspace's ref state that names a ref git would not take, before git runs on the copy: a
    symbolic ref leads git to the file of that name, and it writes there. The target of each symbolic ref is checked,
    so a chain of them is too."""
    if "HEAD" in state.files:
        head_names(state.files["HEAD"])
    for name in ("ORIG_HEAD", "FETCH_HEAD"):    # git writes a commit id over the first, or where it leads
        if _symbolic(state.files.get(name, b"")) is not None:
            raise Refusal(f"refusing git state {named(name)}: a symbolic ref")
    for name in _packed_refs(state.files.get("packed-refs", b"")):
        if name.count("/") > _STATE_DEPTH:
            raise _too_deep()
        if not _under_refs(name):
            raise Refusal(f"refusing git ref name {_shown_name(name)} in packed-refs")
    for name, value in state.refs.items():
        target = _symbolic(value)
        if target is not None and not _under_refs(target):
            raise Refusal(f"refusing git ref {_shown_name(name)}: it leads to {_shown_name(target)}, which is no ref name")


def _check_git_folder(index_dir: Path, metadata: Path, taken: _Taken) -> None:
    """Refuse (GitError) a link in the workspace's git dir at a place git writes to directly: the index, the objects
    folder and what is in it. Makes the objects folder if there is none."""
    try:
        with _StateDir.open(index_dir) as folder:
            if folder.kind("index") not in (_FILE, _MISSING):
                raise Refusal("refusing symlinked or special git state index")
        with _StateDir.open(metadata) as folder, folder.open_or_create_subdir("objects") as objects:
            for entry in taken.entries(objects):
                if objects.kind(entry.name) == _OTHER:
                    raise Refusal(f"refusing symlinked or special git state {named(f'objects/{entry.name}')}")
    except OSError as e:
        raise _os_error("could not read the git folder", e) from e


def _without_packed(data: bytes, drop: set[str]) -> bytes:
    """`data` (a packed-refs file) without the refs in `drop` and their peeled lines."""
    kept, dropping = [], False
    for line in data.splitlines(keepends=True):
        if not line.startswith(b"^"):  # a peeled line belongs to the ref above it
            dropping = not line.startswith(b"#") and os.fsdecode(line.rstrip(b"\n").partition(b" ")[2]) in drop
        if not dropping:
            kept.append(line)
    return b"".join(kept)


def _read_if_file(root: _StateDir, path: str) -> bytes | None:
    """The content of `path` below `root`, or None when no file is there. A link on the way or at it is refused."""
    *parents, name = path.split("/")
    opened: list[_StateDir] = []
    try:
        at = root
        for part in [*parents, name]:
            kind = at.kind(part)
            if kind == _OTHER:
                raise Refusal(f"refusing symlinked or special git state {named(path)}")
            if kind != (_FILE if len(opened) == len(parents) else _DIR):
                return None
            if kind == _FILE:
                return at.read_whole(name, _most_of(path))
            at = at.subdir(part)
            opened.append(at)
        return None
    except FileNotFoundError:
        return None
    finally:
        for state in reversed(opened):
            state.close()


class _Packed:
    """The workspace's packed-refs, parsed again only when the file changed (git replaces it whole)."""

    def __init__(self, root: _StateDir):
        self.root, self.seen = root, None
        self.refs: dict[str, bytes] = {}
        self.dirs: set[str] = set()  # every `a` and `a/b` above a packed `a/b/c`

    def read(self) -> dict[str, bytes]:
        if self.root.kind("packed-refs") == _MISSING:
            self.seen, self.refs, self.dirs = None, {}, set()
            return self.refs
        st = os.stat(self.root._at("packed-refs"), dir_fd=self.root.fd, follow_symlinks=False)
        seen = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if seen != self.seen:
            self.refs = _packed_refs(_read_if_file(self.root, "packed-refs") or b"")
            self.dirs = {above for ref in self.refs for above in _above(ref)}
            self.seen = seen
        return self.refs


def _above(ref: str) -> list[str]:
    parts = ref.split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts))]


def _remove_empty_parents(root: _StateDir, path: str) -> None:
    """Remove the directories above `path` that its removal left empty, keeping `refs/<kind>` as git does."""
    parts = path.split("/")[:-1]
    keep = 3 if parts[0] == "logs" else 2
    with suppress(OSError, GitError):  # not empty, or gone: nothing to do
        while len(parts) > keep:
            with _open_parts(root, tuple(parts[:-1]), "refs") as parent:
                os.rmdir(parent._at(parts[-1]), dir_fd=parent.fd)
            parts.pop()


def _remove_empty_dirs(parent: _StateDir, name: str, depth: int = 0) -> None:
    """Remove directory `name` and the directories in it; fails (OSError) as soon as one holds anything else, or when
    they are nested deeper than refs are."""
    if depth > _STATE_DEPTH:
        raise OSError(f"{name} is nested too deep")
    with parent.subdir(name) as sub:
        for child in sub.names():
            if sub.kind(child) != _DIR:
                raise OSError(f"{name} is not empty")
            _remove_empty_dirs(sub, child, depth + 1)
    os.rmdir(parent._at(name), dir_fd=parent.fd)


def _clear_empty_dir(directory: _StateDir, name: str, what: str) -> None:
    """Make way for file `name` where git left an empty directory; a directory in use stays (`_RefConflict`)."""
    if directory.kind(name) == _DIR:
        try:
            _remove_empty_dirs(directory, name)
        except OSError as e:
            raise _RefConflict(f"{named(what)} is a directory of other refs there") from e


def _write_back(call: _HostCall, root: _StateDir) -> None:
    """Apply to workspace git dir `root` what a host call's git changed in its copy, and nothing else.

    Git in the container takes no harness lock, so each entry is written the way git writes it: take its `.lock`,
    check that it still holds what the host read, then rename. An entry that changed meanwhile keeps the container's
    value, and the call ends with GitError once the rest is written, like git's own "cannot lock ref". Refs are
    compared by value, so a host git that only packed its copy changes nothing. Links and special files are refused.
    """
    before, after = call.before, _RefState.read(call.git_dir)
    packed = _Packed(root)
    deadline = time.monotonic() + _REF_LOCK_WAIT  # one for all locks: many left by a killed git must not add up
    conflicts: list[str] = []
    changed = {ref for ref in before.refs.keys() | after.refs.keys() if before.refs.get(ref) != after.refs.get(ref)}
    if bad := sorted(ref for ref in changed if "\0" in ref):
        raise Refusal(f"refusing ref name {named(bad[0])}")
    changed = {ref for ref in changed if _under_refs(ref)}

    def attempt(write, *args) -> None:
        try:
            write(*args)
        except _RefConflict as e:
            conflicts.append(str(e))

    for ref in sorted(_moved_under_another_head(call, after, root) & changed):
        conflicts.append(f"{named(ref)}: HEAD changed")
        changed.remove(ref)
    _write_state_file(call, after, root, "shallow", deadline)  # first: refs may name commits whose parents it cuts off
    gone = sorted(ref for ref in changed if ref not in after.refs)
    done = _delete_packed(root, packed, {ref: before.refs[ref] for ref in gone}, deadline)
    conflicts.extend(dict.fromkeys(reason for reason in done.values() if reason))  # one message per reason
    for ref in gone:  # deletions first: `a/b` must go before `a` can be a ref
        if ref not in done:  # a ref packed-refs held is deleted already, or stays for the reason given
            attempt(_delete_ref, root, packed, ref, before.refs[ref], deadline)
    for ref in sorted(changed - set(gone)):
        attempt(_update_ref, root, packed, ref, before.refs.get(ref), after.refs[ref], _new_log(call, after, ref),
                deadline)
    if not conflicts:  # HEAD follows the refs it names, and its log records their changes
        attempt(_write_state_file, call, after, root, "HEAD", deadline)
    if not conflicts and _read_if_file(root, "HEAD") == after.files.get("HEAD"):  # not switched in the container
        _append_log(root, "HEAD", _new_log(call, after, "HEAD"))
    for name in ("FETCH_HEAD", "ORIG_HEAD"):
        with suppress(_RefConflict):  # scratch notes of the last command: the container's newer one stays
            _write_state_file(call, after, root, name, deadline)
    if conflicts:
        raise _RefConflict("the workspace's refs changed during this operation; its own changes to them were not "
                           "saved: " + several(conflicts, "; "))


def _moved_under_another_head(call: _HostCall, after: _RefState, root: _StateDir) -> set[str]:
    """The branches the host's git reached through HEAD (its HEAD reflog grew, or the workspace keeps none), if the
    workspace's HEAD is another by now. The index is the workspace's own, so after a checkout there a host commit may
    hold the other branch's files; git itself refuses to finish a commit whose HEAD changed."""
    if _read_if_file(root, "HEAD") == call.before.files.get("HEAD"):
        return set()
    if "HEAD" in after.logs and not _new_log(call, after, "HEAD"):
        return set()
    heads = (state.files.get("HEAD", b"") for state in (call.before, after))
    return {os.fsdecode(head.removeprefix(b"ref:").strip()) for head in heads if head.startswith(b"ref:")}


def _new_log(call: _HostCall, after: _RefState, ref: str) -> bytes:
    """What the host's git appended to the reflog of `ref`; nothing when it rewrote the log (an expiry)."""
    now, old = after.logs.get(ref), call.before.logs.get(ref)
    if now is None or old is not None and (now[0] != old[0] or now[1] <= old[1]):
        return b""
    with _StateDir.open(call.git_dir) as d, _open_parts(d, ("logs", *ref.split("/")[:-1]), "logs") as at:
        return at.read_bytes(ref.rsplit("/", 1)[-1], old[1] if old else 0)


def _append_log(root: _StateDir, ref: str, lines: bytes) -> None:
    """Append `lines` to the reflog of `ref`. A log that can't exist there (another ref's log or log directory is in
    the way) is skipped: the ref itself is what counts. A link is refused."""
    if not lines:
        return
    opened: list[_StateDir] = []
    at = root
    *parents, name = ("logs", *ref.split("/"))
    try:
        for part in parents:
            if at.kind(part) == _FILE:
                return
            at = at.open_or_create_subdir(part)
            opened.append(at)
        _clear_empty_dir(at, name, ref)
        if at.kind(name) == _OTHER:
            raise Refusal(f"refusing symlinked or special git state {named(f'logs/{ref}')}")
        at.append(name, lines)
    except (_RefConflict, FileExistsError, FileNotFoundError):
        return
    finally:
        for state in reversed(opened):
            state.close()


def _write_state_file(call: _HostCall, after: _RefState, root: _StateDir, name: str, deadline: float) -> None:
    """Write top-level state file `name` if the host's git changed it and the workspace's is still the one it read."""
    old, new = call.before.files.get(name), after.files.get(name)
    if new is None or new == old:
        return
    with _entry_lock(root, name, deadline) as lock:
        if root.kind(name) == _DIR:
            raise Refusal(f"refusing git state {named(name)}: a directory where a file belongs")
        current = lock.current()
        if current == new:
            return
        if current != old:
            raise _RefConflict(f"{named(name)} changed")
        lock.commit(new)


def _hold_lock_file(root: _StateDir, path: str, deadline: float, locked: list[str]) -> None:
    """Create `<path>.lock`, git's lock on that ref, and keep only the file: its existence is the lock. No descriptor
    stays open, so many refs can be locked at once. `path` joins `locked`, whose holder removes the file
    (`_drop_lock_files`), only once the lock no longer removes it itself, so the file is never removed twice: the
    second time by name, it could be another git process's new lock."""
    with _entry_lock(root, path, deadline) as lock:
        lock.held = False  # the file stays; only the descriptor closes when this block ends
        locked.append(path)


def _drop_lock_file(root: _StateDir, path: str) -> None:
    *parents, name = path.split("/")
    with _open_parts(root, tuple(parents), "refs") as directory:
        directory.unlink_file(f"{name}.lock")


def _drop_lock_files(root: _StateDir, locked: list[str]) -> Exception | None:
    """Remove the lock file of each ref in `locked`, going on past a failure, so one failure leaves no other lock
    behind. Returns the first failure."""
    first: Exception | None = None
    for path in locked:
        try:
            _drop_lock_file(root, path)
        except (OSError, GitError) as e:
            first = first or e
    return first


def _delete_packed(root: _StateDir, packed: _Packed, gone: dict[str, bytes], deadline: float) -> dict[str, str | None]:
    """Delete the refs in `gone` (with the value the host read) that packed-refs holds, the way git deletes them: take
    each ref's own lock, drop their entries from packed-refs in one rewrite, remove each ref's loose file and reflog,
    and only then free its lock. No other git process can change a ref between those steps.

    The ref locks share one wait as long as git's own for one ref (`_ONE_REF_LOCK_WAIT`): once it has passed, each
    further ref is tried once, so however many refs have a leftover lock, the free refs stay locked about as long as
    git would hold them. packed-refs gets git's wait for it (`_PACKED_REFS_LOCK_WAIT`). No wait goes past `deadline`.

    Returns each of those refs with None once it is deleted, or with the reason it stays: its value is another by now,
    another git process holds its lock, or packed-refs is locked. A loose file that holds the host's value hides the
    packed entry, so both go."""
    result: dict[str, str | None] = {}
    candidates = sorted(packed.read().keys() & gone.keys())
    if not candidates:
        return result
    locked: list[str] = []
    try:
        refs_deadline = min(deadline, time.monotonic() + _ONE_REF_LOCK_WAIT)
        for ref in candidates:
            try:
                _hold_lock_file(root, ref, refs_deadline, locked)
            except _RefConflict as e:
                result[ref] = str(e)
        try:
            with _entry_lock(root, "packed-refs", min(deadline, time.monotonic() + _PACKED_REFS_LOCK_WAIT)) as lock:
                data = lock.current() or b""
                values, drop = _packed_refs(data), set()
                for ref in values.keys() & set(locked):
                    loose = _read_if_file(root, ref)
                    if (values[ref] if loose is None else loose.strip()) == gone[ref]:
                        drop.add(ref)
                if drop:
                    lock.commit(_without_packed(data, drop))
        except _RefConflict as e:
            result.update(dict.fromkeys(locked, str(e)))
        else:
            for ref in locked:  # still under the ref's lock
                try:
                    _delete_loose(root, packed, ref, gone[ref])
                    result[ref] = None
                except _RefConflict as e:
                    result[ref] = str(e)
    except BaseException:
        _drop_lock_files(root, locked)  # the error already on its way out is the one to report
        raise
    if error := _drop_lock_files(root, locked):
        raise error
    for ref in locked:  # the directories the ref's lock and log needed, if they are empty now
        _remove_empty_parents(root, ref)
        _remove_empty_parents(root, f"logs/{ref}")
    return result


def _delete_loose(root: _StateDir, packed: _Packed, ref: str, old: bytes) -> None:
    """Remove the loose file of `ref`, if it still holds `old`, and its reflog. The caller holds the ref's lock."""
    loose = _read_if_file(root, ref)
    # Still packed (changed, packed again since, or packed-refs was locked): without the loose file, git would read
    # the packed value.
    if ref in packed.read() or loose is not None and loose.strip() != old:
        raise _RefConflict(f"{named(ref)} changed")
    if loose is not None:
        *parents, name = ref.split("/")
        with _open_parts(root, tuple(parents), "refs") as directory:
            directory.unlink_file(name)
    *parents, name = ("logs", *ref.split("/"))
    with suppress(OSError, GitError), _open_parts(root, tuple(parents), "logs") as logs:
        logs.unlink_file(name)


def _delete_ref(root: _StateDir, packed: _Packed, ref: str, old: bytes, deadline: float) -> None:
    with _entry_lock(root, ref, deadline):
        _delete_loose(root, packed, ref, old)
    _remove_empty_parents(root, ref)
    _remove_empty_parents(root, f"logs/{ref}")


def _update_ref(root: _StateDir, packed: _Packed, ref: str, old: bytes | None, new: bytes, log: bytes,
                deadline: float) -> None:
    with _entry_lock(root, ref, deadline) as lock:
        loose = lock.current()
        value = packed.read().get(ref) if loose is None else loose.strip()
        if value == new:
            return
        if value != old:
            raise _RefConflict(f"{named(ref)} changed")
        # A packed `a` or `a/b/c` rules out a new `a/b`, as a loose one does.
        if value is None and (ref in packed.dirs or packed.refs.keys() & set(_above(ref))):
            raise _RefConflict(f"{named(ref)} clashes with another ref there")
        _clear_empty_dir(lock.directory, lock.name, ref)
        _append_log(root, ref, log)
        lock.commit(new + b"\n")


def _which_file(folder: _StateDir, name: str) -> tuple[int, ...] | None:
    """What tells one state of file `name` from another: git replaces a file, it doesn't write into it."""
    if folder.kind(name) == _MISSING:
        return None
    st = os.stat(folder._at(name), dir_fd=folder.fd, follow_symlinks=False)
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass(frozen=True)
class _IndexCopy:
    """A host call's own copy of the workspace's index, in folder `at`; `there` and `here` are the two files as they
    were once it was made."""
    at: Path
    there: tuple[int, ...] | None
    here: tuple[int, ...] | None


def _copy_index(src: Path, dst: Path, taken: _Taken) -> _IndexCopy:
    """Copy the index from git dir `src` to directory `dst`, if there is one, counted by `taken`. The copy keeps the
    modification time, which git compares with the files' to find those that changed in the same instant. A link is
    refused."""
    try:
        with _StateDir.open(src) as s, _StateDir.open(dst) as d:
            d.taken = taken
            there = _which_file(s, "index")
            if there is not None:
                _copy_state_file(s, d, "index", in_ref_tree=False)
            return _IndexCopy(dst, there, _which_file(d, "index"))
    except OSError as e:
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            raise _no_room(_why(e), StateLimit) from e
        raise _os_error("could not copy the git index", e) from e


class _IndexConflict(_RefConflict):
    """The index is no longer the one the host read: the container's stays. HEAD and its branch are as they were, and
    the call has changed no ref, so it can be made again."""


def _head_moved(metadata: Path, before: _RefState) -> bool:
    """Whether HEAD in the workspace, or the branch it names, is no longer what the host read."""
    with _StateDir.open(metadata) as root:
        head = _read_if_file(root, "HEAD") or b""
        ref = _symbolic(head)
        if head != before.files.get("HEAD") or ref is None:
            return head != before.files.get("HEAD")
        value = _read_if_file(root, ref)
        if value is None:
            value = _packed_refs(_read_if_file(root, "packed-refs") or b"").get(ref, b"")
        return value.strip() != before.refs.get(ref, b"")


def _index_back(copy: _IndexCopy, index_dir: Path) -> None:
    """Make the index that the host's git wrote the workspace's, under git's own lock and through held handles. One
    that the container's git changed meanwhile stays (`_IndexConflict`)."""
    with _StateDir.open(copy.at) as own:
        if _which_file(own, "index") == copy.here:
            return
        st = os.stat("index", dir_fd=own.fd, follow_symlinks=False)
        data = own.read_whole("index", _STATE_INDEX)        # no call after this one would read a larger one
    with _StateDir.open(index_dir) as root:
        try:
            with _entry_lock(root, "index", time.monotonic() + _REF_LOCK_WAIT) as lock:
                if _which_file(root, "index") != copy.there:
                    raise _IndexConflict("the workspace's index changed during this operation")
                lock.current()      # refuses a link
                lock.commit(data, (st.st_atime_ns, st.st_mtime_ns))
        except _IndexConflict:
            raise
        except _RefConflict as e:
            raise _IndexConflict(str(e)) from e


# ---------------------------------------------------------------- the objects a host call makes

def _own_objects(folder: Path, lines: Sequence[bytes]) -> Path:
    """An objects folder in `folder` for a host call's git: it writes there, and reads the folders in `lines` as well
    (each as `_quoted` gives it)."""
    objects = folder / "objects"
    (objects / "info").mkdir(parents=True)
    (objects / "info" / "alternates").write_bytes(b"".join(line + b"\n" for line in lines))
    return objects


_LOOSE_FOLDER, _LOOSE = re.compile(r"[0-9a-f]{2}"), re.compile(r"[0-9a-f]{38}([0-9a-f]{24})?")
_PACK_TRIES = 5             # listings of the packs, while the workspace's git replaces them
_MANY_OBJECTS = 1000        # so many new objects of one call go into the workspace as a pack
# A large object file that can't be linked is held open instead of copied, on Linux: from this size on, and so many at
# most: loose ones and pack files in one repository, and all in this process.
_HELD_FROM, _HELD_LOOSE, _HELD_PACKS, _HELD_IN_ALL = 1 << 20, 4, 16, 128
_BY_HANDLE = sys.platform == "linux" and os.path.isdir("/proc/self/fd")
_HELD_AT = "/proc/"
_LENT, _LENT_BYTES = 8, 1 << 16         # other objects folders of the workspace that one repository can name


_T = TypeVar("_T")
# What one call may read of a workspace's objects folders. Names: a workspace with 50,000 objects in files of their own
# is a large one, and git packs them from 7,000 on. Bytes copied, where the files belong to the user of a container and
# can't be linked: large files are held open on Linux, so most of what is copied is smaller than 1 MB, and 100,000
# files may have 40 KB each. And bytes for all calls of the process together, shared by `_Shares`: a session by itself
# can get 4 GB of them.
_NAMES, _COPIED, _COPIED_IN_ALL = 100_000, 4 << 30, 16 << 30
_BLOCK = 4096
# The same for the state in its git dir: refs, logs, packed-refs, the index and its settings. Git state has no objects,
# so these are copies in the folder for temporary files, which may be in memory and have few files left.
#
# Names, each with a block of the disk: a branch that isn't packed has two, itself and its log. Bytes on the disk: a
# million lines of logs are 200 MB. Text that is read into memory, which is all but the logs and the index: a packed ref
# has about 100 bytes, and a call that writes needs nine times as many once it has read them. The index: a file has
# about 112 bytes. One session can get a quarter of what there is for all calls together.
_STATE_NAMES, _STATE_BYTES, _STATE_TEXT, _STATE_INDEX = 50_000, 512 << 20, 32 << 20, 256 << 20
_STATE_NAMES_IN_ALL, _STATE_BYTES_IN_ALL, _STATE_TEXT_IN_ALL = 400_000, 4 << 30, 128 << 20
# So much of one call's state is copied to a disk that is nearly full, too: the clean-up has to work there.
_STATE_NAMES_ANYWAY, _STATE_BYTES_ANYWAY = 2000, 16 << 20
_STATE_DEPTH = 64           # folders above a ref or a log, each of which is held open while they are copied
_NAMED = 20_000             # commits that worktrees' reflogs and files such as FETCH_HEAD name: 2.5 s for git to look up
_FOLDER_ENTRIES = 100_000   # names in one folder of a git dir
_REF_BYTES = 8 << 10        # a ref, or a file with a path: git takes a path of 4 KB at most
_SHALLOW_BYTES = 8 << 20    # commits where the history was cut off, each on a line
_MESSAGE_BYTES = 8 << 20    # the message of an open merge: it lists the files in conflict, or the commits it squashes
# The settings that git gets through its environment (`_inject_config`). Linux takes 2 MB of that and a Mac 1 MB, with
# the arguments; 128 KB in one text, and each has a name and a place besides. That is enough for the upstreams of 7,000
# branches, or 3,000.
_SYSTEM_TAKES = min(max(os.sysconf("SC_ARG_MAX"), 1 << 20), 2 << 20) if hasattr(os, "sysconf") else 1 << 20
_SETTINGS_BYTES, _SETTING_BYTES, _ENTRY_BYTES = _SYSTEM_TAKES - (256 << 10), 100 << 10, 32
# What a copy leaves free of the disk it is on: 1 GB, or a twentieth of a small one.
_LEFT_FREE, _LEFT_FREE_PART = 1 << 30, 20
# Seconds between the tries of `when_there_is_room`: a minute together, and less where a person waits for the answer.
ROOM_WAITS, SHORT_ROOM_WAITS = (0.5, 1, 2, 4, 8, 15, 30), (0.5, 1, 2, 4)
# Seconds in which one call reads the changed files of a workspace (`reading_time`). A runner's answer is waited for no
# longer than 120.
READ_TIME = 90


class ObjectsLimit(Refusal):
    """Host git doesn't read the workspace's objects: they are more than one call takes (`_Taken`), or, with status 503,
    there is no room for them at the moment. `git` raises it with `check=False` too."""
    what = "git objects"


class FilesLimit(ObjectsLimit):
    """The same for the workspace's files, which are read from private copies (`store_files`). `late`: the call's time
    is over (`reading_time`), so it reads no other file either."""
    what = "files"

    def __init__(self, message: str, status: int = 409, late: bool = False):
        super().__init__(message, status)
        self.late = late


class StateLimit(ObjectsLimit):
    """The same for its refs, logs, index and settings."""
    what = "refs and logs"

    def at(self, path: str) -> StateLimit:
        """This error for the repository at `path` in the workspace, or itself when it isn't about one repository."""
        text = str(self)
        for begins, instead in (("the workspace's ", "in the workspace: its "), ("the workspace ", "in the workspace ")):
            if self.status != 503 and text.startswith(begins):
                return StateLimit(f"the repository {named(path)} {instead}{text[len(begins):]}", self.status)
        return self


def _most_of(path: str) -> int:
    """The bytes that file `path` of a workspace's git dir may have for the host to read it."""
    return {"index": _STATE_INDEX, "packed-refs": _STATE_TEXT, "FETCH_HEAD": _STATE_TEXT, "shallow": _SHALLOW_BYTES,
            "config": _CONFIG_BYTES, **dict.fromkeys(("MERGE_MSG", "MERGE_RR", "SQUASH_MSG"), _MESSAGE_BYTES)
            }.get(path, _REF_BYTES)


_WHAT_HELPS = {
    "packed-refs": "delete branches and tags that it doesn't need",
    "index": "it has more files than host git reads",
    "config": "delete branches that it doesn't need with `git branch -D`, which removes their settings as well",
    "shallow": "run `git fetch --unshallow` in the workspace",
    "FETCH_HEAD": "delete it; the next `git fetch` writes it again"}


def _too_large(name: str, most: int) -> StateLimit:
    size = f"{most >> 10} KB" if most < 1 << 20 else f"{most >> 20} MB"
    # A ref can have any of these names.
    helps = "put it right with `git symbolic-ref`" if name == "HEAD" else (
        "git writes no such file, so put it right or delete it")
    if most != _REF_BYTES:
        helps = _WHAT_HELPS.get(name, helps)
    return StateLimit(f"the workspace's git file {_shown_name(name)} is larger than {size}; {helps}")


def _too_deep() -> StateLimit:
    return StateLimit(f"the workspace has branches, tags or logs in folders that are nested more than {_STATE_DEPTH} "
                      "deep; delete them or give them shorter names")


def _no_room(why: str, kind: type[ObjectsLimit] = ObjectsLimit) -> ObjectsLimit:
    return kind(f"could not read the workspace's {kind.what} now: {why}; try again", 503)


_READ_UNTIL: ContextVar[float | None] = ContextVar("harness_read_until", default=None)


@contextmanager
def reading_time():
    """One host call that reads the files of a workspace: all that it copies of them, what git does with the copies and
    its waits for other host calls take `READ_TIME` seconds together. Then `FilesLimit`."""
    token = _READ_UNTIL.set(time.monotonic() + READ_TIME)
    try:
        yield
    finally:
        _READ_UNTIL.reset(token)


def _too_late() -> FilesLimit:
    return FilesLimit(f"reading the workspace's files took too long (more than {READ_TIME} seconds); try again", 503,
                      late=True)


def time_to_read(most: float) -> float:
    """The seconds that a step of `reading_time` may take, `most` without one."""
    until = _READ_UNTIL.get()
    left = most if until is None else min(most, until - time.monotonic())
    if left <= 0:
        raise _too_late()
    return left


@contextmanager
def _in_time():
    """A git command that `time_to_read` stopped is a `FilesLimit`."""
    try:
        yield
    except subprocess.TimeoutExpired:
        if _READ_UNTIL.get() is None:
            raise
        raise _too_late() from None


@contextmanager
def _locked_state(metadata: Path):
    """Hold the lock that host calls on the git dir `metadata` share. Within `reading_time`, wait no longer than that:
    each call that waits keeps a thread."""
    lock, until = _git_state_lock(metadata), _READ_UNTIL.get()
    if not lock.acquire(timeout=-1 if until is None else max(0, until - time.monotonic())):
        raise _no_room("another call is using them")
    try:
        yield
    finally:
        lock.release()


def when_there_is_room(waits: Iterator[float], step: Callable[..., _T], *args) -> _T:
    """`step(*args)`, again after each of `waits` while there is no room for the workspace's objects. A step that is
    refused has done nothing yet, or can be done twice. Several steps may use up one `waits` together."""
    while True:
        try:
            return step(*args)
        except ObjectsLimit as e:
            wait = next(waits, None) if e.status == 503 else None
            if wait is None:
                raise
        time.sleep(wait)


class _Shares:
    """How much each session has of something that all calls of this process share, by its user and its own name.

    A session gets no more than what it leaves for the other sessions of its user, and a user no more than what is left
    for the others. So there is always some for whoever comes next."""

    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.held: dict[tuple[str, ...], int] = {}

    def in_all(self) -> int:
        return self.held.get((), 0)

    def take(self, whose: tuple[str, str], count: int, total: int, free: int | None = None) -> bool:
        """Give `whose` session `count` of the `total`, of which no more than `free` are there now."""
        with self.guard:
            in_all, user, session = (self.held.get(whose[:n], 0) for n in range(3))
            room = total - in_all if free is None else min(total - in_all, free)
            # The user can get (room - user) / 2 more, and `count` has to leave as much of that as the session has then.
            if 2 * (session + 2 * count) > room - user:
                return False
            for n in range(3):
                self.held[whose[:n]] = self.held.get(whose[:n], 0) + count
            return True

    def others(self, whose: tuple[str, str]) -> bool:
        """Whether a session other than `whose` has any."""
        with self.guard:
            return self.held.get((), 0) > self.held.get(whose, 0)

    def give(self, whose: tuple[str, str], count: int) -> None:
        with self.guard:
            for n in range(3):
                left = self.held.get(whose[:n], 0) - count
                if left:
                    self.held[whose[:n]] = left
                else:
                    self.held.pop(whose[:n], None)


_BYTES, _FILES = _Shares(), _Shares()
_STATE_NAMES_HELD, _STATE_BYTES_HELD, _STATE_TEXT_HELD = _Shares(), _Shares(), _Shares()


class _HeldFiles:
    """The object files that one call holds open."""

    def __init__(self) -> None:
        self.fds: list[int] = []
        self.before = 0     # how many of them are for the folders that were read earlier
        self.refused = False    # whether other sessions hold files while there was none left for this call

    def keep(self, fd: int, most: int, whose: tuple[str, str]) -> bool:
        """Take over `fd`, unless this call holds `most` already or the session's share is used up."""
        if len(self.fds) - self.before >= most:
            return False
        if not _FILES.take(whose, 1, _HELD_IN_ALL):
            self.refused = _FILES.others(whose)
            return False
        self.fds.append(fd)
        return True

    def close(self, whose: tuple[str, str]) -> None:
        while self.fds:
            os.close(self.fds.pop())
            _FILES.give(whose, 1)


class _Taken:
    """What one host call has taken from the workspace's objects folders so far, or all calls in one `shared_reads`.
    `refused`: the git state that was copied of repositories which could not be read then. It has a limit too, and isn't
    given back; several blocks can have one together."""

    def __init__(self, refused: Counter[str] | None = None) -> None:
        self.refused = refused if refused is not None else Counter()
        self.names = self.copied = 0
        self.state = {"names": 0, "bytes": 0, "text": 0}    # of its git state (`count_state`)
        self.earlier = dict(self.state)     # of that, for the repositories that were read before the present one
        self.whose: tuple[str, str] | None = None   # the user and the workspace, once they are known
        self.held = _HeldFiles()
        # Of each file that wasn't linked: its copy, or where it is held open.
        self.places: dict[tuple[int, ...], str] = {}

    def __enter__(self) -> _Taken:
        return self

    def __exit__(self, *_exc) -> None:
        if self.whose is not None:
            self.held.close(self.whose)
            _BYTES.give(self.whose, self.copied)
            self.give_state_back(dict.fromkeys(self.state, 0))
        self.copied = 0

    def entries(self, folder: _StateDir) -> Iterator[os.DirEntry]:
        """What is in `folder`, whatever it is: each name counts."""
        with os.scandir(folder.fd if folder.fd is not None else folder.path) as entries:
            for entry in entries:
                self.names += 1
                if self.names > _NAMES:
                    raise ObjectsLimit(f"the workspace's git folder has more than {_NAMES} object files; "
                                       "run `git gc` in the workspace")
                yield entry

    def charge(self, size: int, target: int, kind: type[ObjectsLimit] = ObjectsLimit) -> None:
        """Count `size` bytes that are about to be written to the folder open on `target`."""
        assert self.whose is not None
        if self.copied + size > _COPIED:
            if kind is FilesLimit:
                raise _no_room(f"one call copies no more than {_COPIED >> 20} MB", kind)
            if self.held.refused:
                raise _no_room("other calls hold too many files open")
            raise ObjectsLimit(f"more than {_COPIED >> 20} MB of the workspace's git objects would have to be "
                               "copied; run `git gc` in the workspace")
        free = _free_for_copies(target)
        if not _BYTES.take(self.whose, size, _COPIED_IN_ALL, free):
            if free is not None and free < _COPIED_IN_ALL - _BYTES.in_all():
                raise _no_room("too little of the disk is free", kind)
            raise _no_room("other calls are copying some", kind)
        self.copied += size

    def count_state(self, kind: str, count: int, target: int) -> None:
        """Count `count` names, bytes on the disk or bytes of text, of git state that is about to be copied to the folder
        open on `target`. Each repository has a limit, and all that the call reads have the session's share together."""
        assert self.whose is not None
        most, in_all, shares, limit, together = {
            "names": (_STATE_NAMES, _STATE_NAMES_IN_ALL, _STATE_NAMES_HELD,
                      f"the workspace has more than {_STATE_NAMES} branches, tags and logs; run `git pack-refs --all` in "
                      "it, and delete branches that it doesn't need",
                      "branches, tags and logs to read at once; run `git pack-refs --all` in each of them"),
            "bytes": (_STATE_BYTES, _STATE_BYTES_IN_ALL, _STATE_BYTES_HELD,
                      f"the workspace has more than {_STATE_BYTES >> 20} MB of refs, logs and index; shorten its long "
                      "reflogs one by one, as with `git reflog expire --expire=now HEAD` (with `--all`, stashes go too)",
                      "refs, logs and index to read at once; shorten their long reflogs one by one, as with "
                      "`git reflog expire --expire=now HEAD`"),
            "text": (_STATE_TEXT, _STATE_TEXT_IN_ALL, _STATE_TEXT_HELD,
                     f"the workspace's refs take more than {_STATE_TEXT >> 20} MB of memory; delete branches and tags "
                     "that it doesn't need",
                     "refs to read at once; delete branches and tags that they don't need"),
        }[kind]
        if self.state[kind] - self.earlier[kind] + count > most:
            raise StateLimit(limit)
        free = None
        if kind == "names" and self.state[kind] + count > _STATE_NAMES_ANYWAY:
            free = _free_names(target)
        elif kind == "bytes" and self.state[kind] + count > _STATE_BYTES_ANYWAY:
            free = _free_for_copies(target)
        if not shares.take(self.whose, count, in_all, free):
            if free is not None and free < in_all - shares.in_all():
                raise _no_room("too little of the disk is free", StateLimit)
            if self.earlier[kind] and 4 * (self.state[kind] + count) > in_all:    # `_Shares.take` without other calls
                raise StateLimit(f"the repositories in the workspace have together too many {together}")
            raise _no_room("other calls are copying some", StateLimit)
        self.state[kind] += count

    def count_file(self, part: str, name: str, size: int, target: int) -> None:
        """Count file `name` of a git dir, in its folder `part`, with `size` bytes: all of them, holes as well, since git
        reads them. The block that each name in `part` has was counted with the names."""
        if part != "logs":
            most = _REF_BYTES if part else _most_of(name)
            if size > most and (part or name != "packed-refs"):     # what is said about all the text helps with that
                raise _too_large(name, most)
            if part or name != "index":
                self.count_state("text", size, target)
        size = _whole_blocks(size)
        self.count_state("bytes", max(0, size - _BLOCK) if part else size, target)

    def give_state_back(self, before: dict[str, int]) -> None:
        """What was counted since `before` is gone."""
        assert self.whose is not None
        for kind, shares in (("names", _STATE_NAMES_HELD), ("bytes", _STATE_BYTES_HELD), ("text", _STATE_TEXT_HELD)):
            # In this order: an interrupt in between must not have it given back twice.
            count, self.state[kind] = self.state[kind] - before[kind], before[kind]
            shares.give(self.whose, count)

    def refuse(self, before: dict[str, int]) -> None:
        """A repository could not be read, and the copies made of it since `before` are gone."""
        self.refused.update({kind: self.state[kind] - before[kind] for kind in before})
        self.give_state_back(before)

    def check_refused(self) -> None:
        """Refusal when repositories that could not be read have cost more than twice what one may have. It is no
        `ObjectsLimit`: each further one is a repository that can't be read, and what was read stays."""
        if any(self.refused[kind] > 2 * most for kind, most in (
                ("names", _STATE_NAMES), ("bytes", _STATE_BYTES), ("text", _STATE_TEXT))):
            raise Refusal("host git reads no more repositories of the workspace now, since several large ones in it could "
                          "not be read; put those right or remove them")

    def give_back(self, size: int) -> None:
        """Copies of `size` bytes are gone."""
        assert self.whose is not None
        _BYTES.give(self.whose, size)
        self.copied -= size


def _free_for_copies(folder: int) -> int | None:
    """How many bytes copies may take of the disk that the folder open on `folder` is on; None when it doesn't say."""
    disk = os.fstatvfs(folder)
    size = disk.f_blocks * disk.f_frsize
    return disk.f_bavail * disk.f_frsize - min(_LEFT_FREE, size // _LEFT_FREE_PART) if size else None


def _free_names(folder: int) -> int | None:
    """The same for the number of files."""
    disk = os.fstatvfs(folder)
    return disk.f_favail - min(_STATE_NAMES, disk.f_files // _LEFT_FREE_PART) if disk.f_files else None


def _workspace_objects(metadata: Path, lent: Sequence[Path], folder: Path, taken: _Taken) -> list[Path]:
    """Private objects folders, in `folder`, with the object files of the workspace's git dir `metadata` and of the
    objects folders `lent` (`_lent_inside`).

    Only the files that hold objects are in them, by their names: `ab/<rest of the id>`, and packs with their index.
    Each is a hard link to the workspace's file, made through held folder handles; where the system allows none, a copy,
    or for a large file on Linux a link to the file held open by `taken`. A link among the workspace's files is refused,
    and one that comes later changes nothing. Loose objects are taken before the packs, so one that the workspace's git
    packs meanwhile is found in either."""
    views = []
    for number, objects in enumerate((metadata / "objects", *lent)):
        view = folder / f"workspace{number}"
        view.mkdir(mode=0o700)
        try:
            source = _StateDir.open(objects)
        except OSError as e:
            if number:      # it is gone, or behind a link: git goes on without it as well
                continue
            raise _os_error("could not read the workspace's git objects", e) from e
        try:
            with source, _StateDir.open(view) as out:
                _take_all(source, out, taken)
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                raise _no_room(_why(e)) from e
            raise _os_error("could not read the workspace's git objects", e) from e
        views.append(view)
    return views


def _lent_inside(metadata: Path, workspace: Path) -> list[Path]:
    """The objects folders inside `workspace` that git dir `metadata` names as places to look for objects, by their
    path alone. What such a folder names in turn doesn't count."""
    objects = metadata / "objects"
    try:
        with _StateDir.open(objects / "info") as info:
            listed = info.read_bytes("alternates", most=_LENT_BYTES)
    except (OSError, GitError):
        return []
    lent: dict[Path, None] = {}
    for line in listed.splitlines():
        if line and not line.startswith((b"#", b'"')):
            path = Path(os.path.normpath(objects / os.fsdecode(line)))
            if path not in (objects, workspace) and _lexically_within(path, workspace):
                lent[path] = None
    return list(lent)[:_LENT]


def _take_all(objects: _StateDir, out: _StateDir, taken: _Taken) -> None:
    taken.held.before = len(taken.held.fds)
    names = {entry.name for entry in taken.entries(objects)}
    for name in sorted(filter(_LOOSE_FOLDER.fullmatch, names)):
        try:
            source = objects.subdir(name)
        except FileNotFoundError:       # git removes one that its last object left
            continue
        with source, out.ensure_subdir(name) as target:
            _take_objects(source, target, _LOOSE.fullmatch, taken)
    if "pack" in names:
        with objects.subdir("pack") as source, out.ensure_subdir("pack") as target:
            _take_packs(source, target, taken)


def _take_objects(source: _StateDir, target: _StateDir, wanted: Callable[[str], object], taken: _Taken,
                  most: int = _HELD_LOOSE) -> None:
    """Bring the files of `source` that are `wanted` into `target`, but for those that go away meanwhile. `most`: how
    many files of this repository may be held open after it."""
    there = {entry.name: (entry.is_file(follow_symlinks=False), entry.inode()) for entry in taken.entries(source)
             if wanted(entry.name)}
    linked, left = [], []
    for name, (is_file, _) in there.items():
        if not is_file:
            raise Refusal(f"refusing symlinked or special git state {named(f'{source.path.name}/{name}')}")
        try:
            os.link(name, name, src_dir_fd=source.fd, dst_dir_fd=target.fd, follow_symlinks=False)
            linked.append(name)
        except FileNotFoundError:
            pass
        except (OSError, NotImplementedError):  # another owner's file, one with too many names, another disk, ...
            left.append(name)
    if linked:      # what was linked has to be the file that was listed: its name may have become a link's
        with os.scandir(target.fd if target.fd is not None else target.path) as entries:
            here = {entry.name: (entry.is_file(follow_symlinks=False), entry.inode()) for entry in entries}
        for name in linked:
            if here.get(name) != there[name]:
                target.remove(name)
                left.append(name)
    for name in sorted(left, key=lambda name: _size(source, name), reverse=True):   # the largest are held open
        _take_by_handle(source, target, name, taken, most)


def _size(folder: _StateDir, name: str) -> int:
    try:
        return os.stat(folder._at(name), dir_fd=folder.fd, follow_symlinks=False).st_size
    except FileNotFoundError:
        return 0


def _take_by_handle(source: _StateDir, target: _StateDir, name: str, taken: _Taken, most: int) -> None:
    """Bring file `name` into `target` without a hard link to it, if it is still there. A file with several names is
    copied once, and its copy gets them."""
    assert target.fd is not None and taken.whose is not None
    try:
        fd = source.open_read(name)
    except FileNotFoundError:
        return
    try:
        st = os.fstat(fd)
        file = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns     # a number alone can be another file's by now
        place = taken.places.get(file)
        if place is not None and place.startswith(_HELD_AT):
            os.symlink(place, name, dir_fd=target.fd)
            return
        if place is not None:
            try:
                os.link(place, name, dst_dir_fd=target.fd)
                return
            except (OSError, NotImplementedError):
                pass        # that copy is gone, or can have no more names: make another
        if _BY_HANDLE and st.st_size >= _HELD_FROM and taken.held.keep(fd, most, taken.whose):
            taken.places[file], fd = f"{_HELD_AT}{os.getpid()}/fd/{fd}", -1
            os.symlink(taken.places[file], name, dir_fd=target.fd)
        else:
            _copy_file(fd, name, target.fd, functools.partial(taken.charge, target=target.fd))
            taken.places[file] = str(target.path / name)
    finally:
        if fd >= 0:
            os.close(fd)


def _take_packs(source: _StateDir, target: _StateDir, taken: _Taken) -> None:
    """Bring the packs of `source` into `target`, each with its index. Git writes a new pack before it removes the ones
    the new one replaces, so when one goes away, another listing has its objects."""
    for _ in range(_PACK_TRIES):
        names = {entry.name for entry in taken.entries(source)}
        wanted = {f"{name[:-4]}{end}" for name in names if name.endswith(".idx") and f"{name[:-4]}.pack" in names
                  for end in (".pack", ".idx")} - set(target.names())
        if wanted:
            _take_objects(source, target, wanted.__contains__, taken, _HELD_LOOSE + _HELD_PACKS)
        gone = wanted - set(target.names())
        if not gone:
            return
        for pack in {name.rpartition(".")[0] for name in gone}:
            for end in (".pack", ".idx"):
                target.remove(f"{pack}{end}")
    raise _no_room("its packs kept changing")


# ---------------------------------------------------------------- whose workspace it is, and what that one borrows

@dataclass(frozen=True)
class SessionWorkspace:
    """A session's workspace as the harness's own records know it. `borrows` gives the objects folders outside it that
    its repository uses (`borrowed`). `user` is whose session it is, for the shares (`_Shares`)."""
    path: Path
    borrows: Callable[[], Sequence[bytes]] = tuple
    user: str = ""


_SESSION: ContextVar[SessionWorkspace | None] = ContextVar("harness_session_workspace", default=None)
_FINDERS: list[WeakMethod] = []


def find_sessions_with(finder: Callable[[Path], SessionWorkspace | None]) -> None:
    """Ask bound method `finder` which session's workspace a path is, or lies in. It is held weakly."""
    _FINDERS.insert(0, WeakMethod(finder))


def stop_finding_with(finder: Callable[[Path], SessionWorkspace | None]) -> None:
    with suppress(ValueError):
        _FINDERS.remove(WeakMethod(finder))


@contextmanager
def session_workspace(workspace: Path, borrows: Callable[[], Sequence[bytes]] = tuple):
    """Inside this block, `workspace` is a session's, whose repository borrows what `borrows` gives."""
    token = _SESSION.set(SessionWorkspace(_resolve(workspace), borrows))
    try:
        yield
    finally:
        _SESSION.reset(token)


def _session_of(path: Path) -> SessionWorkspace | None:
    known = _SESSION.get()
    if known is not None and _lexically_within(path, known.path):
        return known
    for reference in list(_FINDERS):
        finder = reference()
        if finder is None:
            with suppress(ValueError):      # another thread was first
                _FINDERS.remove(reference)
            continue
        found = finder(path)
        if found is not None:
            return found
    return None


def borrowed(repo: str, shared: bool = False, base_only: bool = False) -> tuple[bytes, ...]:
    """The objects folders that a clone of `repo` made by `prepare` borrows from, each as `_quoted` gives it: with
    `shared` the source's own, and otherwise those the source itself borrows from, whose names git copies. Worked out
    from the source, which is the owner's or a member's managed copy: no agent writes there."""
    if base_only or not repo or is_url(repo):
        return ()
    source = Path(repo)
    objects = _source_objects(source)
    if objects is None:
        return ()
    if shared:
        return (_quoted(os.fsencode(objects)),)
    if not (objects / "info" / "alternates").is_file():
        return ()
    listed = git(source, "count-objects", "-v", trusted=True, lossless=True, check=False).out
    # Git quotes a path here the way it reads one from a list.
    return tuple(line[len("alternate: "):].encode("utf-8", "surrogateescape") for line in listed.split("\n")
                 if line.startswith("alternate: "))


def _source_objects(source: Path) -> Path | None:
    """The objects folder of repository `source`, or None when there is none."""
    folder = source / ".git"
    if not folder.is_dir():     # a bare repository, or a linked worktree
        # Its own repository only, never one of a folder above it.
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(source.parent)}
        found = _run(["-c", f"safe.directory={source.as_posix()}", "-C", str(source), "rev-parse", "--git-common-dir"],
                     check=False, lossless=True, trusted=True, env=env)
        if found.code != 0:
            return None
        folder = source / found.out.removesuffix("\n")
    objects = _resolve(folder / "objects")
    return objects if objects.is_dir() else None


def _quoted(path: bytes) -> bytes:
    """`path` in the quotes that git reads in a list of paths, one a line. For a nested repository the workspace chooses
    the path, and a folder's name may hold a line break."""
    return b'"' + b"".join(b"\\%03o" % c if c < 0x20 or c > 0x7e or c in b'"\\' else b"%c" % c for c in path) + b'"'


def _pack_many(flags: list[str], env: dict, made: Path) -> None:
    """Put the loose objects that a host call's git made into one pack, if they are many: each later call links every
    loose object of the workspace (`_workspace_objects`). When git can't, they stay as they are."""
    ids = [f"{folder.name}{file.name}" for folder in made.iterdir() if _LOOSE_FOLDER.fullmatch(folder.name)
           for file in folder.iterdir() if _LOOSE.fullmatch(file.name)]
    if len(ids) < _MANY_OBJECTS:
        return
    # As fast as git stores a loose object, and without a search for similar ones.
    command = [*flags, "-c", "pack.compression=1", "pack-objects", "-q", "--window=0", str(made / "pack" / "pack")]
    try:
        _run(command, env=env, input_="".join(f"{sha}\n" for sha in ids))
    except (GitError, subprocess.TimeoutExpired):
        return
    for sha in ids:
        (made / sha[:2] / sha[2:]).unlink()


def _objects_back(made: Path, metadata: Path) -> None:
    """Move the objects that the host's git made into the workspace's objects folder, through held handles that refuse
    links. An object's name says what it holds, so one that is there already is the same."""
    with _StateDir.open(made) as source, _StateDir.open(metadata) as root, \
            _folder_there(root, "objects") as objects:
        for name in sorted(source.names()):
            if name == "info" or source.kind(name) != _DIR:
                continue
            with source.subdir(name) as own:
                files = [file for file in own.names() if not file.startswith("tmp_")]   # left by a git that was stopped
                if not files:
                    continue
                with _folder_there(objects, name) as folder:
                    for file in sorted(files, key=lambda file: (file.endswith(".idx"), file)):  # git finds a pack by it
                        _move_file(own, folder, file)


def _folder_there(parent: _StateDir, name: str) -> _StateDir:
    try:
        return parent.open_or_create_subdir(name)
    except FileExistsError:         # the container's git made it just now
        return parent.open_or_create_subdir(name)


def _move_file(source: _StateDir, target: _StateDir, name: str) -> None:
    try:
        os.replace(name, name, src_dir_fd=source.fd, dst_dir_fd=target.fd)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        fd = source.open_read(name)
        try:
            target.write(name, fd)
        finally:
            os.close(fd)


def read_state_file(git_dir: Path, name: str) -> bytes | None:
    """The content of regular file `name` below canonical git dir `git_dir`, or None when there is none. A link at it
    or on the way is refused (GitError), and so is a file larger than `_most_of` gives (`StateLimit`)."""
    try:
        with _StateDir.open(git_dir) as d:
            return _read_if_file(d, name)
    except OSError as e:
        raise _os_error(f"could not read git state {named(name)}", e) from e


def put_state_file(git_dir: Path, name: str, data: bytes | None) -> None:
    """Replace regular file `name` in canonical git dir `git_dir` with `data`, or remove it when `data` is None.

    Uses the state copy's link-safe access (`_StateDir`): every directory from the filesystem root down to `git_dir`
    is opened without following a link, and the file is written to a temp file renamed over `name`, so a link raced
    in at `name` is replaced, never written through; the file keeps its mode (`_StateDir.write_bytes`). Removal unlinks
    a regular file only and never recurses (`_StateDir.unlink_file`). A link or anything but a regular file already
    at `name` is refused. Fails closed with GitError, also where that access is unavailable.
    """
    try:
        with _StateDir.open(git_dir) as d:
            if data is None:
                d.unlink_file(name)
                return
            if d.kind(name) not in (_FILE, _MISSING):
                raise Refusal(f"refusing symlinked or special git state {named(name)}")
            d.write_bytes(name, data)
    except GitError:
        raise
    except OSError as e:  # a link or a type change on the path (ELOOP, ENOTDIR, ...), or a failed write
        raise _os_error(f"could not write git state {named(name)}", e) from e


def read_open_state(git_dir: Path) -> dict[str, tuple[bytes, int]]:
    """The files in canonical git dir `git_dir` that note an open merge, cherry-pick or revert, each with its content and
    its permission bits. Anything but a regular file at one of these names is refused (GitError), and so is one that is
    larger than `_most_of` gives: `put_open_state` couldn't remove the first or put back the second."""
    found = {}
    try:
        with _StateDir.open(git_dir) as d:
            for name in _OPEN_STATE:
                kind = d.kind(name)
                if kind not in (_FILE, _MISSING):
                    raise Refusal(f"refusing symlinked or special git state {named(name)}")
                if kind == _FILE:
                    mode = os.stat(d._at(name), dir_fd=d.fd, follow_symlinks=False).st_mode
                    found[name] = d.read_whole(name, _most_of(name)), stat.S_IMODE(mode) & 0o777
    except OSError as e:
        raise _os_error("could not read what git notes of an open merge", e) from e
    return found


def put_open_state(git_dir: Path, state: dict[str, tuple[bytes, int]]) -> None:
    """Make these files what `read_open_state` gave; `{}` ends whatever is open, as `git reset` does. Through the same
    link-safe access as `put_state_file`. MERGE_HEAD goes first and comes back last, so wherever this ends, a commit
    made after it says that it has the other side's work only if everything else is in place."""
    try:
        with _StateDir.open(git_dir) as d:
            for name in _OPEN_STATE:
                if name not in state:
                    d.unlink_file(name)
            for name in reversed(_OPEN_STATE):
                if name in state:
                    if d.kind(name) not in (_FILE, _MISSING):
                        raise Refusal(f"refusing symlinked or special git state {named(name)}")
                    d.write_bytes(name, *state[name])
    except OSError as e:
        raise _os_error("could not write what git notes of an open merge", e) from e


def _write_isolated_config(dest: Path, hooks: Path) -> None:
    dest.write_text(
        "[core]\n\trepositoryformatversion = 0\n\tfilemode = false\n\tbare = false\n"
        "\tlogallrefupdates = true\n\tautocrlf = false\n\tfsmonitor =\n"
        f"\thooksPath = {hooks.as_posix()}\n",
        encoding="utf-8",
    )


def _allowlisted_config(real_config: Path) -> list[tuple[str, str]]:
    """The real repo config's allowlisted entries: one `git config --list` process, no per-key writes."""
    data = read_state_file(real_config.parent, real_config.name)
    if data is None:
        return []
    listed = _run(["config", "--file", "-", "--null", "--list"], check=False, env=_isolate_env(),
                  input_=data.decode("utf-8", "replace"))
    if listed.code != 0 or not listed.out:
        return []
    entries = []
    for item in listed.out.split("\0"):
        if not item or "\n" not in item:
            continue
        key, value = item.split("\n", 1)
        if _safe_config_key(key):
            entries.append((key, value))
    sizes = [len(os.fsencode(text)) for entry in entries for text in entry]
    if sum(sizes) + _ENTRY_BYTES * len(sizes) > _SETTINGS_BYTES or max(sizes, default=0) > _SETTING_BYTES:
        raise StateLimit("the workspace's git settings for remotes and branches are too large; delete branches that it "
                         "doesn't need with `git branch -D`, which removes their settings as well")
    return entries


def _inject_config(env: dict, entries: list[tuple[str, str]]) -> None:
    """Hand the allowlisted entries to git through GIT_CONFIG_COUNT/KEY_n/VALUE_n (appended after any existing)."""
    try:
        start = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        start = 0
    for i, (key, value) in enumerate(entries, start):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    env["GIT_CONFIG_COUNT"] = str(start + len(entries))


def _no_filters(git_dir: Path) -> None:
    """Have git calls through the throwaway `git_dir` write files as they are in the commit: a filter in the global or
    system config (Git LFS) is set up for the owner's repositories, not for a workspace. Git takes the attributes
    here before those of any `.gitattributes`, so this holds for every filter, whatever its name."""
    info = git_dir / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("* -filter\n", encoding="utf-8")


def _isolated_flags(work_tree: Path, tmp: Path, hooks: Path) -> list[str]:
    # -c overrides beat any copied key and any trusted global config for these executable settings.
    return [
        "-c", "core.quotepath=off",
        "-c", f"safe.directory={work_tree.as_posix()}",
        "-c", f"safe.directory={tmp.as_posix()}",
        "-c", "core.fsmonitor=",
        "-c", "core.useBuiltinFSMonitor=false",
        "-c", f"core.hooksPath={hooks.as_posix()}",
        # No tidying after a fetch or merge: it would rewrite the workspace's objects folder, and one in the background
        # would still use the throwaway git dir when that is removed.
        "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "fetch.writeCommitGraph=false",
        "-c", "core.pager=cat",
        "-c", "core.editor=true",
        "-c", "commit.gpgSign=false",
        "--git-dir", str(tmp),
        "--work-tree", str(work_tree),
        "-C", str(work_tree),
    ]


def git(repo: Path | str | None, *args: str, timeout: float = 600, check: bool = True,
        input_: str | None = None, trusted: bool = False, within: Path | None = None,
        lossless: bool = False, read_only: bool = False, index: Path | None = None,
        env: dict | None = None) -> GitResult:
    """Run git. Workspace repositories are isolated unless `trusted=True` (owner source repos only).

    Pass `read_only=True` for a command that only reads: its git leaves the workspace's index alone and nothing is
    written back to the workspace (see `isolated_git_dir`). Inside `shared_reads`, such commands on one repository
    share one throwaway git dir. With `read_only`, `index` names an index file of the caller's own (`scratch_index`)
    that git uses instead of the copy of the workspace's.

    `within` is the outer workspace repository when `repo` is a submodule checked out inside it (its git dir lives
    under the outer `.git/modules`). `lossless=True` keeps the output's bytes recoverable (see `_run`). `env` replaces
    the environment of a call that isn't isolated.

    Isolation uses a throwaway GIT_DIR with an allowlisted config, shared objects/index, and copied refs, so
    workspace hooks, filters, fsmonitor, credential helpers, and gitdir escapes cannot run on the host.
    Global/system config is kept so reviewed fetch/push can still use the owner's credential helper.
    Its filters take no part in a `checkout`, which writes files (`_no_filters`).
    """
    # No core.autocrlf override on trusted repos: source repos keep their own checkout settings (Git for Windows
    # defaults to true), or every CRLF file there would look modified. Workspaces get autocrlf=false at clone.
    if repo is None or trusted:
        cmd = ["-c", "core.quotepath=off"]
        if repo is not None:
            cmd += ["-c", f"safe.directory={Path(repo).as_posix()}", "-C", str(repo)]
        return _run(cmd + list(args), timeout=timeout, check=check, input_=input_, env=env, lossless=lossless,
                    trusted=repo is not None)

    require_host_git()  # raised even with check=False: a caller must not read a refusal as git's own answer
    if index is not None and not read_only:
        raise Refusal("a scratch index is for read-only git commands only")
    shared = _SHARED_READS.get() if read_only else None
    add_all = args == ("add", "-A") and index is None
    try:
        if shared is not None:
            flags, env = shared.enter(Path(repo), within)
            result = _run(flags + list(args), timeout=timeout, check=False, input_=input_,
                          env=_with_index(env, index), lossless=lossless, own_index=index)
        else:
            with isolated_git_dir(Path(repo), _isolate_env(), within=within, read_only=read_only) as \
                    (flags, env, tmp):
                if args[:1] == ("checkout",):
                    _no_filters(tmp)
                if add_all:
                    result, left_out = _add_all(Path(repo), flags, env, timeout)
                    if left_out:    # as `git add` does; all the rest is staged, which git leaves undone
                        result = GitResult(1, "", str(NotSaved(*left_out, False)))
                else:
                    result = _run(flags + list(args), timeout=timeout, check=False, input_=input_,
                                  env=_with_index(env, index), lossless=lossless, own_index=index)
    except GitError as e:
        if check or isinstance(e, ObjectsLimit):    # as with `require_host_git`
            raise
        return GitResult(1, "", str(e), e)
    if check and result.code != 0:
        raise _failed(args[:3], result)
    return result


# ---------------------------------------------------------------- storing a workspace's files

_STORE = ("update-index", "--add", "--remove", "--replace", "-z", "--stdin")
_STORE_TRIES = 3            # times a workspace is listed and stored while listed paths keep going away
_STORE_FILES, _STORE_BYTES = 10_000, 1 << 30    # what one batch of private copies holds, but for one larger file
# The same for files that are only read: their text is worked on after each batch, and the time ends between batches.
_READ_BYTES = 64 << 20
_COPY_CHUNK = 1 << 20
_HELD = 16                  # levels of a folder that stay open while files are stored
_ATTRIBUTES = 100 << 20     # git reads a `.gitattributes` that is smaller (ATTR_MAX_FILE_SIZE)
# All the `.gitattributes` files that git reads for one file. Every batch reads them again, so they have to be much less
# than `_STORE_BYTES`: a batch full of them would hold a single file. A real one has some KB.
_ABOVE = 10 << 20


@contextmanager
def _private_folder(work_tree: Path | None):
    """An empty folder that no sandbox reaches, on the workspace's own disk where possible: a workspace may be larger
    than the folder for temporary files. `work_tree` is the session's workspace, or None when it isn't known."""
    where = _temp_dir() or (str(work_tree.parent) if work_tree is not None else None)
    if where is not None and not os.access(where, os.W_OK | os.X_OK):
        where = None
    folder = _resolve(Path(tempfile.mkdtemp(prefix="harness-files-", dir=where)))
    try:
        yield folder
    finally:
        _remove_folder(folder)


def _remove_folder(folder: Path) -> None:
    """Remove a private folder with copies, however deep it is: `shutil.rmtree` holds a handle for each level. Here each
    folder is moved to the top before it is emptied. A link in its place is refused."""
    if not _is_folder(folder):
        raise NotADirectoryError(errno.ENOTDIR, "not a folder", str(folder))
    token, moved, waiting = secrets.token_hex(16), 0, [folder]
    while waiting:
        at = waiting.pop()
        with os.scandir(at) as entries:
            inside = [(entry.path, entry.is_dir(follow_symlinks=False)) for entry in entries]
        for path, is_folder in inside:
            if not is_folder:
                os.unlink(path)
            elif at == folder:
                waiting.append(Path(path))
            else:
                waiting.append(folder / f"{token}.{moved}")
                os.rename(path, waiting[-1])
                moved += 1
        if at != folder:
            os.rmdir(at)
    os.rmdir(folder)


class _Copied:
    """The private copies that one call makes of a workspace's files, in all its batches (`_Copies`).

    A file with several names is copied once: its copy stays in `folder` for the other names, the last ones up to
    `_STORE_BYTES`. With `taken`, the copies count there while they are on the disk. `stored`: git stores each batch as
    objects that stay until the call ends, so its bytes stay counted."""

    def __init__(self, folder: Path, taken: _Taken | None = None, stored: bool = False):
        self.folder, self.taken, self.stored = folder, taken, stored
        self.batch = 0      # bytes of the copies that go with their batch
        self.kept: dict[tuple[int, ...], tuple[str, int]] = {}      # name in `folder` and bytes, the last used last

    def __enter__(self) -> _Copied:
        return self

    def __exit__(self, *_exc) -> None:
        for file in list(self.kept):
            self._drop(file)
        self.end_batch()
        if self.folder.exists():
            _remove_folder(self.folder)

    def _drop(self, file: tuple[int, ...]) -> None:
        name, size = self.kept.pop(file)
        self.batch += size
        with suppress(FileNotFoundError):
            os.unlink(self.folder / name)

    def end_batch(self) -> None:
        """The batch's folder is gone."""
        while len(self.kept) > 1 and sum(size for _, size in self.kept.values()) > _STORE_BYTES:
            self._drop(next(iter(self.kept)))
        if self.taken is not None and not self.stored:
            self.taken.give_back(self.batch)
        self.batch = 0

    def _charge(self, target: int, size: int) -> None:
        assert self.taken is not None
        self.taken.charge(size, target, FilesLimit)
        self.batch += size

    def put(self, source: int, name: str, out: int) -> bool:
        """Copy the file open on `source` to `name` in the folder open on `out`; False when its copy got one more
        name."""
        st = os.fstat(source)
        # The number alone may be another file's by now, one that came after the first was removed.
        file = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        kept = self.kept.pop(file, None)
        if kept is not None:
            self.kept[file] = kept
            with suppress(OSError):     # it has as many names as it can have: copy it again
                os.link(self.folder / kept[0], name, dst_dir_fd=out)
                return False
            self._drop(file)
        before = self.batch
        if self.taken is None:
            _copy_file(source, name, out)
        else:
            _copy_file(source, name, out, functools.partial(self._charge, out), lambda: time_to_read(1))
        if st.st_nlink > 1:
            self.folder.mkdir(mode=0o700, exist_ok=True)
            copy = secrets.token_hex(16)
            with suppress(OSError):     # no hard links on this disk
                os.link(name, self.folder / copy, src_dir_fd=out)
                self.kept[file] = copy, self.batch - before if self.taken is not None else st.st_size
                self.batch = before
        return True


def store_files(root: Path, paths: Sequence[str], folder: Path, store, prefix: str = "", pointer=None,
                taken: _Taken | None = None, stored: bool = True, unread: list[str] | None = None,
                ) -> tuple[GitResult, list[str]]:
    """Give the files `paths` of a workspace to git through private copies: the one way files get into an index.

    Git opens a file by its path, and the workspace may change meanwhile: a folder on the way that becomes a link would
    lead git out of it. So each path is walked here from `root`, a canonical path, through held folder handles that
    follow no link, the file is copied from its own handle into `folder`, and `store(tree, paths)` runs git with that
    copy as its work tree. A link is copied as a link. `paths` lie below `prefix` in `root`, and git sees them without
    it. The `.gitattributes` beside and above the files are copied too, since git reads them there.

    `pointer(path)` gives the commit a repository at `path` is at, or None: git sees a repository at that commit there.
    Without `pointer` a folder counts as missed. Returns git's result and the missed paths, which git wasn't given: no
    longer there, or behind a link.

    With `taken`, the copies have its limits (`FilesLimit`), and `reading_time` has one for all of it. `stored`: whether
    `store` makes objects of the files. A file that can't be copied, or has no room, is an error, or goes to `unread`."""
    missed: list[str] = []
    most = _STORE_BYTES if stored else _READ_BYTES
    said, done = [], GitResult(0, "", "")
    try:
        with _Files(root, tuple(part for part in prefix.split("/") if part)) as files, \
                _Copied(folder / "copies", taken, stored) as copied:
            waiting = list(reversed(paths))
            while waiting and done.code == 0:
                with _Copies(files, folder / "files", pointer, copied) as copies:
                    batch = []
                    while waiting and (not batch or len(batch) < _STORE_FILES and copies.size < most):
                        time_to_read(1)
                        path = waiting.pop()
                        try:
                            (batch if copies.take(path) else missed).append(path)
                        except FilesLimit as e:
                            if e.late:
                                raise
                            if batch:       # there is more room without the others
                                waiting.append(path)
                                break
                            if unread is None:
                                raise
                            unread.append(path)
                        except OSError as e:
                            if unread is None:
                                raise cannot_read("/".join(filter(None, (prefix, path))), _why(e)) from e
                            unread.append(path)
                        except GitError:
                            if unread is None:
                                raise
                            unread.append(path)
                    if batch:
                        done = store(copies.tree, batch)
                        said.append(done.err)
    except OSError as e:
        raise _os_error("could not copy the workspace's files", e) from e
    return GitResult(done.code, done.out, "".join(said)), missed


class _Files:
    """Opens what lies below a folder through held folder handles, never through a link, and few at a time: a workspace
    can be deeper than the number of files a process may open."""

    def __init__(self, root: Path, top: tuple[str, ...] = ()):
        self.root, self.top = _StateDir.open(root), top
        if self.root.fd is None:        # Windows, where nothing gets here yet
            raise Refusal("storing files needs folder handles")
        self.fd: int = self.root.fd
        # The folders from the root to the last path's: the first `_HELD` are open, and the last one.
        self.held: list[tuple[str, int | None]] = []
        self.parts: tuple[str, ...] | None = None   # the last path, while it is held

    def __enter__(self) -> _Files:
        return self

    def __exit__(self, *_exc) -> None:
        self.forget()
        self.root.close()

    def forget(self) -> None:
        """Walk the next path from the root again."""
        self._keep(0)

    def _keep(self, count: int) -> None:
        self.parts = None
        while len(self.held) > count:
            fd = self.held.pop()[1]
            if fd is not None:
                os.close(fd)

    def folder(self, parts: Sequence[str]) -> int:
        """The handle of a folder, good until the next call. OSError when it isn't there or a link is on the way."""
        parts, same = (*self.top, *parts), 0
        if parts == self.parts:     # most files lie in the folder of the one before
            return self._last()
        self.parts = None           # until the whole way is open
        if any(part in ("", ".", "..") for part in parts):
            raise Refusal("refusing a path that leads out of the workspace")
        while same < min(len(self.held), len(parts)) and self.held[same][0] == parts[same]:
            same += 1
        if same < len(self.held):
            same = min(same, _HELD)     # walk again from the last one that is open
            self._keep(same)
        for part in parts[same:]:
            above = self._last()
            self.held.append((part, os.open(part, _DIR_FLAGS, dir_fd=above)))
            if len(self.held) > _HELD + 1:
                os.close(above)
                self.held[-2] = (self.held[-2][0], None)
        self.parts = parts
        return self._last()

    def _last(self) -> int:
        fd = self.held[-1][1] if self.held else self.fd
        assert fd is not None
        return fd


_GONE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)      # what a path that went away, or became a link, gives


class _Copies:
    """A private folder `tree` with copies of a workspace's files, there until the block ends. It is written through
    handles as well, so a path may be as long here as git takes it in the workspace."""

    def __init__(self, files: _Files, tree: Path, pointer, copied: _Copied):
        self.files, self.tree, self.pointer, self.copied = files, tree, pointer, copied
        self.size = 0                               # of all the files, each with all its names: git reads them all
        # The folders made here (a copied link is never walked through), each with the size of the `.gitattributes`
        # files in it and above it.
        self.made: dict[tuple[str, ...], int] = {(): 0}

    def __enter__(self) -> _Copies:
        self.tree.mkdir(mode=0o700)
        self.out = _Files(self.tree)
        try:
            self._copy((".gitattributes",), attributes=True)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self.out.__exit__()
        _remove_folder(self.tree)
        self.copied.end_batch()

    def _make_folder(self, parts: tuple[str, ...]) -> bool:
        there = len(parts)
        while parts[:there] not in self.made:
            there -= 1
        for n in range(there, len(parts)):
            try:
                os.mkdir(parts[n], 0o700, dir_fd=self.out.folder(parts[:n]))
            except FileExistsError:     # a file or link was here a moment ago
                return False
            self.made[parts[:n + 1]] = self.made[parts[:n]]
            try:
                self._copy((*parts[:n + 1], ".gitattributes"), attributes=True)
            except (GitError, OSError):     # no file is read without the attributes it has
                self._unmake(parts[:n + 1])
                raise
        return True

    def _unmake(self, parts: tuple[str, ...]) -> None:
        """Remove a folder that was just made."""
        del self.made[parts]
        with suppress(FileNotFoundError):
            os.unlink(".gitattributes", dir_fd=self.out.folder(parts))
        self.out.forget()
        os.rmdir(parts[-1], dir_fd=self.out.folder(parts[:-1]))

    def take(self, path: str) -> bool:
        """Copy `path`; False when it isn't there, or is behind a link."""
        parts = tuple(path.split("/"))
        try:
            self.files.folder(parts[:-1])   # first, so that a folder that is gone leaves nothing here
            return self._make_folder(parts[:-1]) and self._copy(parts)
        except OSError as e:
            if e.errno in _GONE:
                return False
            raise

    def _copy(self, parts: tuple[str, ...], attributes: bool = False) -> bool:
        """Copy one entry. `attributes`: a `.gitattributes` that git only reads; when it can't be read, git goes by the
        one in the index, as it does in a workspace."""
        name = parts[-1]
        if parts in self.made:      # it was a folder a moment ago
            return False
        try:
            at, out = self.files.folder(parts[:-1]), self.out.folder(parts[:-1])
            mode = os.stat(name, dir_fd=at, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode) and not attributes:
                return self._repository(parts)
            if name == ".gitattributes" and self._is_there(name, out):
                return True         # copied when its folder was made
            if stat.S_ISLNK(mode):
                try:
                    os.symlink(os.readlink(name, dir_fd=at), name, dir_fd=out)
                except OSError as e:
                    if e.errno == errno.EINVAL:     # it is no link any more
                        return False
                    raise
                return True
            if stat.S_ISREG(mode):
                fd = os.open(name, _NOFOLLOW_READ, dir_fd=at)
                try:
                    if attributes:
                        self._copy_attributes(fd, out, parts[:-1])
                    else:
                        self.size += os.fstat(fd).st_size
                        self.copied.put(fd, name, out)
                finally:
                    os.close(fd)
                return True
        except OSError as e:
            if attributes and e.errno in (*_GONE, errno.EACCES):
                return False
            if e.errno in (errno.ENOSPC, errno.EDQUOT) and self.copied.taken is not None:
                raise _no_room(_why(e), FilesLimit) from e
            raise
        if attributes:
            return False
        raise Refusal(f"could not store {named('/'.join(parts))}: unsupported file type. Ask the agent to remove "
                      "it, then try again")

    @staticmethod
    def _is_there(name: str, at: int) -> bool:
        try:
            os.stat(name, dir_fd=at, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    def _copy_attributes(self, source: int, out: int, folder: tuple[str, ...]) -> None:
        """Copy the `.gitattributes` of `folder` that git is to read. Each folder on the way to a file has one, so a
        file with many names is copied once: it could take far more space here than in the workspace."""
        name, st = ".gitattributes", os.fstat(source)
        if st.st_size >= _ATTRIBUTES:
            return                  # git ignores it
        self.made[folder] += st.st_size
        if self.made[folder] > _ABOVE:
            raise Refusal(f"{named('/'.join((*folder, name)))} and those above it are larger than "
                           f"{_ABOVE >> 20} MB together")
        if self.copied.put(source, name, out):
            self.size += st.st_size

    def _repository(self, parts: tuple[str, ...]) -> bool:
        """A folder that git takes for a repository at the same commit, or for an empty one."""
        if self.pointer is None:
            return False
        commit = self.pointer("/".join(parts))
        if not commit:          # none, or the folder is not the one it was: git may only hear of the first
            self.files.forget()
            self.files.folder(parts)
        os.mkdir(parts[-1], 0o700, dir_fd=self.out.folder(parts[:-1]))
        if commit:
            os.mkdir(".git", 0o700, dir_fd=self.out.folder(parts))
            at = self.out.folder((*parts, ".git"))
            for name in ("objects", "refs"):
                os.mkdir(name, 0o700, dir_fd=at)
            fd = os.open("HEAD", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=at)
            try:
                _write_all(fd, f"{commit}\n".encode("ascii"))
            finally:
                os.close(fd)
        return True


def _whole_blocks(size: int) -> int:
    return size + -size % _BLOCK


def _copy_file(source: int, name: str, at: int, charge: Callable[[int], None] | None = None,
               go_on: Callable[[], object] | None = None) -> int:
    """Copy the open regular file `source` to the new file `name` in the folder open on `at`, no further than its size
    now, since it may be growing. On Linux, holes stay holes. `charge` is told what the copy takes of the disk before it
    does, most of it at the start. `go_on` can stop it, by raising. Returns the size."""
    st = os.fstat(source)
    if not stat.S_ISREG(st.st_mode):
        raise FileNotFoundError(errno.ENOENT, "not a regular file any more")
    charged = max(_BLOCK, _whole_blocks(min(st.st_size, st.st_blocks * 512)))
    if charge is not None:
        charge(charged)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700 if st.st_mode & stat.S_IXUSR else 0o600,
                 dir_fd=at)
    try:
        _copy_data(source, fd, st, charge, charged, go_on)
        return st.st_size
    finally:
        os.close(fd)


def _copy_data(source: int, fd: int, st: os.stat_result, charge: Callable[[int], None] | None = None, charged: int = 0,
               go_on: Callable[[], object] | None = None) -> int:
    """Copy what the open file `source` held when it was `st` to the new file open on `fd`, for `_copy_file`, which
    `charged` so much already. Returns the size of the copy: less than that when the file was cut short."""
    # Linux only: another system may take a file that its file system compressed for one hole.
    at, taken, sparse = 0, 0, sys.platform == "linux" and st.st_blocks * 512 < st.st_size
    while at < st.st_size:
        end = st.st_size
        if sparse:
            try:
                at = os.lseek(source, at, os.SEEK_DATA)
                end = min(end, os.lseek(source, at, os.SEEK_HOLE))
            except OSError as e:
                if e.errno == errno.ENXIO:      # no more data
                    break
                sparse = False                  # a file system that can't tell
            os.lseek(source, at, os.SEEK_SET)
            os.lseek(fd, at, os.SEEK_SET)
        while at < end:
            if go_on is not None:
                go_on()
            data = os.read(source, min(_COPY_CHUNK, end - at))
            if not data:
                break       # it was cut short
            taken += _whole_blocks(len(data))
            if charge is not None and taken > charged:      # a hole that isn't one any more, for example
                charge(taken - charged)
                charged = taken
            _write_all(fd, data)
            at += len(data)
        else:
            continue
        break
    if sparse:
        at = min(st.st_size, os.fstat(source).st_size)
        os.ftruncate(fd, at)
    return at


_SYMREFS = 4        # the most refs that git goes through from HEAD to a commit
_OWN_REFS = ("refs/worktree/", "refs/bisect/", "refs/rewritten/")      # those that each linked worktree has for itself


def _pointer(work_tree: Path, path: str) -> str | None:
    """The commit that the repository at `path` in a workspace is at. None when `path` is a plain folder, or a
    repository without a commit yet. GitError when it can't be told: refs in another format than files, or outside the
    workspace. Read through held handles, like all git state, and without a call of `git`: the caller holds the
    workspace's state lock, and that can be this repository's too (a linked worktree)."""
    if not os.path.lexists(work_tree / path / ".git"):
        return None
    git_dir, metadata, _ = _resolve_workspace_git(work_tree / path, work_tree)
    commit, ref = head_names(read_state_file(git_dir, "HEAD") or b"")
    if commit:
        return commit
    packed: dict[str, bytes] | None = None
    for _ in range(_SYMREFS):
        value = read_state_file(git_dir if ref.startswith(_OWN_REFS) else metadata, ref)
        if value is None:
            if packed is None:
                packed = _packed_refs(read_state_file(metadata, "packed-refs") or b"")
            value = packed.get(ref)
            if value is None:
                return None
        target = _symbolic(value)
        if target is None:
            commit = value.strip().decode("ascii", "replace")
            if _COMMIT_ID.fullmatch(commit):
                return commit
            break
        if not _under_refs(target):
            break
        ref = target
    raise Refusal(f"could not read which commit {named(path)} is at")


def _unreadable(work_tree: Path, paths: Sequence[str]) -> list[str]:
    """Those of `paths` that are repositories whose commit can't be told."""
    found = []
    for path in paths:
        try:
            _pointer(work_tree, path)
        except (GitError, OSError):
            found.append(path)
    return found


def _add_all(work_tree: Path, flags: list[str], env: dict,
             timeout: float) -> tuple[GitResult, tuple[list[str], list[str]] | None]:
    """`git add -A` on a workspace's own index, without git's look inside each submodule (`workspace_args`): the
    changed and new paths come from `git status`, and `store_files` puts them into the index. Before it, a path leaves
    the index when it is gone, or is a folder now and was a file, so either can take the other's place. Returns the
    result and what was left out, or None: the paths whose names git refuses, which `update-index` passes over, and the
    repositories whose commit can't be told, which stay as they are in the index. `git add` would stage nothing then.

    A path that is no longer there when it is stored, or lies behind a link by then, makes it list and store again."""
    for _ in range(_STORE_TRIES):
        result, refused, unread, missed = _add_all_once(work_tree, flags, env, timeout)
        left_out = (refused, unread) if refused or unread else None
        if result.code != 0 or not missed:
            return result, left_out
    result = _run([*flags, "update-index", "--force-remove", "-z", "--stdin"], timeout=timeout, check=False, env=env,
                  lossless=True, input_="".join(f"{path}\0" for path in missed))
    return result, left_out


def _add_all_once(work_tree: Path, flags: list[str], env: dict,
                  timeout: float) -> tuple[GitResult, list[str], list[str], list[str]]:
    """One round of `_add_all`: the result, the names refused, the repositories that can't be read, and the listed
    paths that were missed."""
    def run(*args: str, paths: Sequence[str] = ()) -> GitResult:
        return _run([*flags, *args], timeout=timeout, check=False, env=env, lossless=True,
                    input_="".join(f"{path}\0" for path in paths) if paths else None)

    listed = run("status", "--porcelain=v2", "-z", "--no-renames", "--untracked-files=all")
    if listed.code != 0:
        return listed, [], [], []
    submodule, gone, there, hidden = f"{GITLINK:o}", [], [], []
    repositories: list[str] = []
    for entry in filter(None, listed.out.split("\0")):
        kind = entry[:2]
        if kind in ("# ", "! "):
            continue    # what a setting of the owner's adds (`# stash 1`), and ignored files
        if kind == "? ":
            there.append(entry[2:].removesuffix("/"))
            if entry.endswith("/"):     # a nested repository
                repositories.append(there[-1])
            continue
        # `1 <XY> <sub> <modes: HEAD, index, work tree> <2 ids> <path>`, or for a conflict
        # `u <XY> <sub> <modes: the ancestor's, ours, theirs, work tree> <3 ids> <path>`
        count = {"1 ": 8, "u ": 10}.get(kind, 0)
        fields = entry.split(" ", count) if count else []
        if len(fields) != count + 1 or not count:       # a rename (`2`) is never asked for
            raise Refusal(f"could not read git's list of changed files: {named(entry)}")
        path, status = fields[-1], fields[1]
        folder = _is_folder(work_tree / path)
        repository = folder and os.path.lexists(work_tree / path / ".git")
        if repository:
            repositories.append(path)
        if kind == "1 ":
            if status[1] == ".":
                continue    # staged, and the file is still as staged
            if status[1] == "D":
                gone.append(path)
                continue
            if folder and fields[4] != submodule:   # a repository in a file's place
                gone.append(path)
            there.append(path)
            continue
        sides = [mode for mode in fields[3:6] if mode != "000000"]
        # In the place of a file, a plain folder's own files are listed as untracked. In the place of a submodule, it
        # means that one isn't checked out and nobody has decided which pointer counts: `update-index` refuses it as
        # `git add` does. Like `git add`, go by the first side the conflict left.
        if not folder or repository or sides[0] == submodule:
            there.append(path)
        else:
            gone.append(path)
            if submodule in sides:
                hidden.append(path)
    if hidden:      # a submodule's entry kept the folder's files off the list; `git add` would need a second run
        result = run("update-index", "--force-remove", "-z", "--stdin", paths=hidden)
        if result.code == 0:
            result = run("ls-files", "--others", "--exclude-standard", "-z")
        if result.code != 0:
            return result, [], [], []
        inside = tuple(f"{path}/" for path in hidden)
        found = [path for path in result.out.split("\0") if path.startswith(inside)]
        there += [path.removesuffix("/") for path in found]
        repositories += [path[:-1] for path in found if path.endswith("/")]
    unread = _unreadable(work_tree, sorted(set(repositories)))
    there = _breaks_first(sorted(set(there) - set(unread)))
    gone = [path for path in gone if path not in unread]
    result, missed = GitResult(0, "", ""), []
    if gone:
        result = run("update-index", "--force-remove", "-z", "--stdin", paths=gone)
    if there and result.code == 0:
        root, private = _resolve(work_tree), Path(env["GIT_OBJECT_DIRECTORY"]).parent    # see `isolated_git_dir`
        result, missed = store_files(
            root, there, private, lambda tree, paths: _run(
                [*flags, "--work-tree", str(tree), "-C", str(tree), *_STORE], timeout=timeout, check=False, env=env,
                lossless=True, input_="".join(f"{path}\0" for path in paths)),
            pointer=lambda path: _pointer(root, path))
        if result.code == 0:    # The index holds the times of the copies: note those of the workspace's files. Git
            # opens them by name for this and compares; what it reads is not kept.
            run("update-index", "-q", "--refresh")
    if result.code != 0 or "Ignoring path " not in result.err:
        return result, [], unread, missed
    refused = [path for path in _refused_names(result.err, there) if os.path.lexists(work_tree / path)]
    return result, refused, unread, missed


def _breaks_first(paths: list[str]) -> list[str]:
    """The order in which `_refused_names` needs `update-index` to be given its paths: names with line breaks first, and
    of two that begin alike the longer one first."""
    return sorted((path for path in paths if "\n" in path), reverse=True) + [path for path in paths if "\n" not in path]


def _refused_names(err: str, given: list[str]) -> list[str]:
    """The paths of `given`, in that order (`_breaks_first`), that `update-index` says it ignored. It writes each on a
    line of its own, unquoted, so a name with a line break takes several, the first of which can look like another
    name's. Such a name comes first here, and each path is compared with the next message only."""
    refused, at, start = [], 0, "Ignoring path "
    for path in given:
        while at < len(err) and not err.startswith(start, at):      # a warning
            at = err.find("\n", at) + 1 or len(err)
        said = f"{start}{_readable(path)}\n"
        if err.startswith(said, at):
            refused.append(path)
            at += len(said)
    return refused


def _is_folder(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _commit_index(flags: list[str], env: dict, message: str, merge: _OpenMerge | None = None) -> bool:
    """Commit the index on HEAD's branch as `git commit --no-verify -m` does: its author, message, parent and reflog
    entry. False when the index holds what HEAD does, and then nothing is written. Built from commands that never look
    at the work tree, so what changes there meanwhile makes no difference (see `_WORKSPACE_COMMANDS`).

    With `merge`, the commit gets the other side as its second parent, as git gives it, when the index holds that merge
    finished (`_OpenMerge.is_finished`). Otherwise it is an ordinary commit: a commit that names main as a parent and
    lacks its files would take them out of main at the next Merge."""
    def run(*args: str, check: bool = True, input_: str | None = None) -> str:
        result = _run([*flags, "-c", f"user.name={AGENT_NAME}", "-c", f"user.email={AGENT_EMAIL}", *args],
                      env=env, check=False, input_=input_)
        if check and result.code != 0:
            raise _failed(args[:1], result)
        return result.out.strip() if result.code == 0 else ""

    message = message.strip()
    tree = run("write-tree")
    parent = run("rev-parse", "--verify", "-q", "HEAD", check=False)     # none on a branch without a commit
    if parent:
        before = run("rev-parse", f"{parent}^{{tree}}")
    else:       # the id of an empty tree, in the repository's own format
        before = run("hash-object", "-t", "tree", "--stdin", input_="")
    merged = merge is not None and bool(parent) and merge.is_finished(parent, tree)
    if tree == before and not merged:
        return False
    parents = [parent] * bool(parent) + ([merge.theirs] if merge is not None and merged else [])
    commit = run("commit-tree", *(arg for one in parents for arg in ("-p", one)), tree, input_=f"{message}\n")
    # The value HEAD must still have: an empty one means that its branch must not exist yet.
    entry = f"commit{' (merge)' if merged else '' if parent else ' (initial)'}: {message.splitlines()[0]}"
    run("update-ref", "-m", entry, "HEAD", commit, parent)
    return True


def _merge_head(git_dir: Path) -> str:
    """The commit that an open merge in `git_dir` brings in. '' when there is no merge, when it brings in several (git
    stops in none of those over a conflict), and when the file can't be read: then a save is an ordinary commit."""
    try:
        text = (read_state_file(git_dir, "MERGE_HEAD") or b"").decode("ascii", "replace").strip()
    except GitError as e:
        log.warning("a workspace's open merge is left as it is: %r", str(e))
        return ""
    return text if _COMMIT_ID.fullmatch(text) else ""


def _end_merge(git_dir: Path, theirs: str) -> None:
    """Remove git's notes of the merge of `theirs`, which the branch has now. MERGE_AUTOSTASH stays, as it did before: it
    names work that git took out of the files when the merge began, and puts back after the agent's next commit."""
    if _merge_head(git_dir) != theirs:
        return
    try:
        for name in _OPEN_MERGE:
            put_state_file(git_dir, name, None)
    except GitError as e:       # the commit is made, and a second one of the same merge takes nothing away
        log.warning("git's notes of a merge that is saved stay: %r", str(e))


def _open_merge(flags: list[str], env: dict, folder: Path, theirs: str) -> _OpenMerge | None:
    """The open merge of `theirs`, None when git can't read the index: the save then says so itself."""
    try:
        return _OpenMerge(flags, env, folder, theirs)
    except (GitError, subprocess.TimeoutExpired) as e:
        log.warning("a save doesn't record an open merge, which git could not read: %r", ending(str(e), most=500))
        return None


# A line that git writes around the two sides of a conflict. The one between them can be a heading's underline.
_CONFLICT_LINE = "^(<{7,}|>{7,}|[|]{7,})( |$)"
_COMPARE_SECONDS = 120


class _OpenMerge:
    """A merge that the agent began and didn't commit, as it was before the save stages everything.

    Git itself takes the next commit for the end of the merge whatever the files hold. The harness doesn't: nobody has
    told it that the merge is done, and the files can also be without the other side's work (`git checkout HEAD -- .`
    leaves MERGE_HEAD there)."""

    def __init__(self, flags: list[str], env: dict, folder: Path, theirs: str):
        self.flags, self.env, self.folder, self.theirs = flags, env, folder, theirs
        self.staged: dict[str, set[tuple[str, str]]] = {}       # what the index has for a path: (mode, id)
        self.disputed: dict[str, set[tuple[str, str]]] = {}     # the same of each side, while it isn't staged
        self.settled: dict[str, set[tuple[str, str]]] = {}      # and for one that was in conflict and is staged
        for option in ("--stage", "--resolve-undo"):
            for entry in self._git("ls-files", option, "-z").split("\0"):
                if entry:
                    fields, _, path = entry.partition("\t")
                    mode, oid, stage = fields.split(" ")
                    at = self.settled if option != "--stage" else self.disputed if stage != "0" else self.staged
                    at.setdefault(path, set()).add((mode, oid))

    def _git(self, *args: str, flags: Sequence[str] = (), env: dict | None = None, codes: tuple[int, ...] = (0,)) -> str:
        done = _run([*self.flags, *flags, *args], env=env or self.env, check=False, lossless=True,
                    timeout=_COMPARE_SECONDS)
        if done.code not in codes:
            raise _failed(args[:1], done)
        return done.out

    def is_finished(self, ours: str, tree: str) -> bool:
        """Whether `tree`, the files of a commit on `ours`, is this merge with every conflict resolved and the rest of
        what the other side changed in it. False when git can't tell, with a git before 2.38 for one."""
        try:
            return self._is_finished(ours, tree)
        except (GitError, subprocess.TimeoutExpired, OSError) as e:
            log.warning("a save doesn't record an open merge, which git could not check: %r", ending(str(e), most=500))
            return False

    def _is_finished(self, ours: str, tree: str) -> bool:
        if _run([*self.flags, "merge-base", "--is-ancestor", self.theirs, ours], env=self.env, check=False).code == 0:
            return False        # a commit says so already
        # What is made only to compare goes into a folder of its own, not into the workspace.
        objects = _own_objects(self.folder / "compare", [_quoted(os.fsencode(self.env["GIT_OBJECT_DIRECTORY"]))])
        env = {**self.env, "GIT_OBJECT_DIRECTORY": str(objects)}
        identity = ("-c", f"user.name={AGENT_NAME}", "-c", f"user.email={AGENT_EMAIL}")
        saved = self._git("commit-tree", "-p", ours, "-m", "compare", tree, flags=identity, env=env).strip()
        had, has = self._files(ours, env), self._files(tree, env)
        made, in_conflict = self._merged(ours, env)
        again, still = self._merged(saved, env)
        # Merged once more, what git can merge by itself has to change nothing: else it isn't in the files.
        if any(has.get(path) != again.get(path) for path in (has.keys() | again.keys()) - still):
            return False
        came = {path for path in had.keys() | made.keys() if had.get(path) != made.get(path)} - in_conflict
        # A line of the other side's that the agent changed again, in a file that git had merged. The rest of what the
        # other side did there has to be in it, and the index has to hold git's file or the agent's: an older one shows
        # that the file was put back before that line was written.
        changed = still - in_conflict
        kept = self._merged(saved, env, "-X", "ours")[0] if changed else {}
        if any(has.get(path) != kept.get(path) or not self.staged.get(path, set()) <= {made.get(path), has.get(path)}
               for path in changed):
            return False
        # Until something is committed on it, the index shows what the agent staged; after that, also what a save did.
        fresh = self._git("rev-parse", "-q", "--verify", "ORIG_HEAD", codes=(0, 1)).strip() == ours
        marked = self._with_conflict_lines(self.theirs, tree, env)
        if fresh:       # a file that had such lines before the merge
            marked &= self._with_conflict_lines(ours, tree, env)
        # Where a file and a folder want one name, git makes one up for the file: `name~branch`.
        made_up = {path for path in self.disputed.keys() | self.settled.keys() if "~" in path} - in_conflict
        for path in in_conflict | made_up:
            if path in marked:
                return False
            left = {made.get(path)} if path in in_conflict else self.disputed.get(path) or self.settled[path]
            untouched = path in has and has[path] in left       # a binary file, or one that a side deleted
            if untouched and not (fresh and path not in self.disputed):
                return False
        # Files that are as they were on `ours`, with nothing of the merge in them or in the index, are no merge.
        return (not came and not in_conflict or bool(self.disputed)
                or any(has.get(path) == made.get(path) or self.staged.get(path) == {made.get(path)} for path in came)
                or any(path in self.settled and has.get(path) != had.get(path) for path in in_conflict))

    def _files(self, tree: str, env: dict) -> dict[str, tuple[str, str]]:
        """(mode, id) of each file of a commit or tree."""
        found = {}
        for entry in self._git("ls-tree", "-r", "-z", tree, env=env).split("\0"):
            if entry:
                fields, _, path = entry.partition("\t")
                mode, _, oid = fields.split(" ")
                found[path] = (mode, oid)
        return found

    def _merged(self, ours: str, env: dict, *options: str) -> tuple[dict[str, tuple[str, str]], set[str]]:
        """The files as git leaves them when it merges the other side into `ours`, and the paths in conflict. Without
        the owner's settings, which can name programs for a merge, and in an empty folder: in the workspace git would
        open its submodules."""
        empty = self.folder / "empty"
        empty.mkdir(exist_ok=True)
        plain = {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_SOURCE": ours}
        tree, *paths = self._git("merge-tree", "--write-tree", "-z", "--name-only", "--no-messages",
                                 "--allow-unrelated-histories", *options, ours, self.theirs, env=plain, codes=(0, 1),
                                 flags=("--work-tree", str(empty), "-C", str(empty))).rstrip("\0").split("\0")
        return self._files(tree, env), set(paths)

    def _with_conflict_lines(self, old: str, new: str, env: dict) -> set[str]:
        """The files of `new` where a line that git writes around a conflict came since `old`, or went."""
        return set(self._git("diff-tree", "-r", "-z", "--name-only", "--no-renames", "--text", "--no-ext-diff",
                             "--no-textconv", f"-G{_CONFLICT_LINE}", old, new, env=env).split("\0")) - {""}


def _with_index(env: dict, index: Path | None) -> dict:
    return env if index is None else {**env, "GIT_INDEX_FILE": str(index)}


class _SharedReads:
    """The throwaway git dirs that `shared_reads` keeps open, one per git metadata dir, made by the first read of each.

    Keyed by the metadata dir, whose state lock each holds: two repositories whose git dirs lead to the same one (a
    submodule's `.git` file may name the outer `.git`) would otherwise wait on a lock their own thread holds. The
    second of them is refused instead (GitError), as a repository that can't be read."""

    def __init__(self, stack: ExitStack, exact: bool = False, refused: Counter[str] | None = None):
        self.stack, self.exact = stack, exact
        self.taken = stack.enter_context(_Taken(refused))
        self.dirs: dict[Path, tuple[tuple[Path, Path, Path], list[str], dict]] = {}
        self.linked: dict[Path, tuple[list[str], dict]] = {}    # `_reads_of_a_worktree`
        # Why a repository can't be read. Without a traceback, which would keep what was read of it in memory.
        self.failed: dict[tuple[Path, Path, Path], GitError] = {}

    def enter(self, repo: Path, within: Path | None) -> tuple[list[str], dict]:
        if repo in self.linked:
            return self.linked[repo]
        # A GitError here is the call's own, as without sharing.
        resolved = _resolve_workspace_git(repo) if within is None else _resolve_workspace_git(repo, within)
        if self.exact and str(resolved[2]) != os.path.normpath(str(repo)):
            raise Refusal("refusing git work tree outside the workspace")
        held = self.dirs.get(resolved[1])
        if held is None:
            if resolved in self.failed:
                raise copy.copy(self.failed[resolved])
            try:
                flags, env, _tmp = self.stack.enter_context(
                    isolated_git_dir(repo, _isolate_env(), within=within, read_only=True, resolved=resolved))
            except GitError as e:
                if e.status != 503:     # otherwise the next read tries again
                    self.failed[resolved] = copy.copy(e)
                raise
            held = self.dirs[resolved[1]] = (resolved, flags, env)
        elif held[0] != resolved:
            raise GitError(f"{repo} shares its git metadata with another repository in this workspace",
                           shown="a repository in the workspace shares its git metadata with another one there")
        return held[1], held[2]


_SHARED_READS: ContextVar[_SharedReads | None] = ContextVar("harness_shared_reads", default=None)


@contextmanager
def shared_reads(exact: bool = False, refused: Counter[str] | None = None):
    """Inside this block, read-only git calls (`git(..., read_only=True)`) on one workspace repository share one
    throwaway git dir: its ref state, config and index are copied once, by the first of them, rather than once per
    call (#1165). They all read that one copy, so they agree with each other even while the agent's git changes refs.
    A repository that can't be read is not copied again either: each read of it gets the first one's error, unless that
    was only for a lack of room (503).

    Each repository's state lock is held from its first read to the end of the block, so make no other host git call
    on those repositories inside it. A block inside another adds nothing. The limits of one call (`_Taken`) are those of
    the whole block.

    `exact`: every repository is named by its canonical path, as for one found inside a workspace. One that is somewhere
    else by now, behind a link, is refused (GitError). `refused`: for several blocks that belong together, what the
    repositories that could not be read have cost in all of them (`_Taken`).
    """
    if _SHARED_READS.get() is not None:
        yield
        return
    with ExitStack() as stack:
        token = _SHARED_READS.set(_SharedReads(stack, exact, refused))
        try:
            yield
        finally:
            _SHARED_READS.reset(token)


@contextmanager
def scratch_index():
    """The path of an index file that doesn't exist yet, in a private temp directory removed afterwards: for
    read-only git commands that build an index of their own (`git(..., index=...)`)."""
    with tempfile.TemporaryDirectory(prefix="harness-index-", dir=_temp_dir()) as raw_tmp:
        yield _resolve(Path(raw_tmp)) / "index"


@contextmanager
def _private_reads(repo: Path, within: Path | None):
    """For host code that reads the files of the workspace repository `repo` itself: yield (flags, env, root, prefix,
    folder, taken). The first two are for git (`shared_reads`), `folder` is private and on the workspace's disk, and the
    files lie below `prefix` in the canonical path `root`, the outer repository or folder, for `store_files`."""
    with _in_time(), shared_reads():
        shared = _SHARED_READS.get()
        assert shared is not None
        flags, env = shared.enter(repo, within)
        # Not looked up again: what the path leads to may have changed.
        work_tree = next(resolved[2] for resolved, _flags, known in shared.dirs.values() if known is env)
        top = Path(os.path.normpath(str(repo))).relative_to(within).parts if within is not None else ()
        root = Path(*work_tree.parts[:len(work_tree.parts) - len(top)])
        yield flags, env, root, "/".join(top), Path(env["GIT_OBJECT_DIRECTORY"]).parent, shared.taken


def _in_tree(tree: Path) -> tuple[str, ...]:
    """Options before a git command that make the private folder `tree` its work tree."""
    return "--work-tree", str(tree), "-C", str(tree)


def read_files(repo: Path, paths: Sequence[str], read: Callable[[tuple[str, ...], list[str]], None],
               within: Path | None = None, unread: list[str] | None = None) -> None:
    """Call `read(options, paths)` for files of a workspace, a batch at a time and in this order. With `options` before
    the command, `git(repo, ..., read_only=True)` finds private copies of them in place of the work tree, so that it
    opens nothing by name there (`store_files`). A path that is gone, or behind a link, is left out. One that can't be
    read is a GitError, or goes to `unread`; so do those that are left when it can't go on."""
    done: set[str] = set()

    def each(tree: Path, batch: list[str]) -> GitResult:
        read(_in_tree(tree), batch)
        done.update(batch)
        return GitResult(0, "", "")
    try:
        with _private_reads(repo, within) as (_flags, _env, root, prefix, folder, taken):
            store_files(root, paths, folder, each, prefix=prefix, taken=taken, stored=False, unread=unread)
    except GitError:
        if unread is None:
            raise
        done.update(unread)
        unread += [path for path in paths if path not in done]


@contextmanager
def work_tree_index(repo: Path, untracked: Sequence[str] = (), within: Path | None = None, timeout: float = 600,
                    unread: list[str] | None = None):
    """The work tree of a workspace repository as an index, for `git diff --cached`: yield (index, options).

    `index` is a copy of the workspace's, in which every file that differs from it is stored as it is now, through
    private copies (`store_files`). With it as `index=` and `options` before the command,
    `git(repo, ..., read_only=True)` tells what `git diff` tells about the work tree, and opens no file there: `options`
    name a private folder as the work tree. It holds only the `.gitattributes` files among the `untracked` paths; git
    finds the others in the index. A path that went away meanwhile, or is behind a link by now, counts as deleted.
    GitError when a file can't be read. With `unread` it goes there and stays as the workspace's index has it. One that
    git takes into no index (a link named `.gitmodules`) goes there too, and counts as deleted."""
    with _private_reads(repo, within) as (flags, env, root, prefix, folder, taken), scratch_index() as index:
        copied = Path(env["GIT_INDEX_FILE"])
        if copied.is_file():
            shutil.copy2(copied, index)     # with its time, which git compares with the files'
        env = _with_index(env, index)
        # This index is never checked out, so any name in it will do. A diff doesn't mind line endings.
        flags = [*flags, "-c", "core.protectNTFS=false", "-c", "core.protectHFS=false", "-c", "core.safecrlf=false"]

        def run(*args: str, paths: Sequence[str] = (), tree: Path | None = None) -> GitResult:
            result = _run([*flags, *(_in_tree(tree) if tree is not None else ()), *args],
                          timeout=time_to_read(timeout), check=False, env=env, lossless=True,
                          input_="".join(f"{path}\0" for path in paths) if paths else None)
            if result.code != 0 or "Ignoring path " in result.err:
                raise git_could_not("could not read the workspace's changed files", result)
            return result

        def store(tree: Path, paths: list[str]) -> GitResult:
            try:
                return run(*_STORE, paths=paths, tree=tree)
            except FilesLimit:
                raise
            except GitError:
                if len(paths) == 1:
                    if unread is not None and (tree / paths[0]).is_symlink():
                        unread.append(paths[0])
                        return run("update-index", "--force-remove", "-z", "--stdin", paths=paths)
                    return _store_as_it_is(run, tree, paths[0])
            half = len(paths) // 2
            store(tree, paths[:half])
            return store(tree, paths[half:])
        listed = run("diff", "--raw", "-z", "--no-renames")
        gone, there, repositories, unmerged = _changed_files(listed.out)
        inside = f"{prefix}/" if prefix else ""
        top = tuple(part for part in prefix.split("/") if part)
        if listed.err:      # git leaves out what it can't look at, and only says so
            closed = _closed(root, top, [path for path in dict.fromkeys(run("ls-files", "-z").out.split("\0")) if path])
            if closed and unread is None:
                raise cannot_read(inside + closed[0], "its folder can't be opened")
            if unread is not None:
                unread += closed
        unknown = {path for path in repositories if _unreadable(root, [inside + path])}    # git compares nothing then
        gone, there = ([path for path in paths if path not in unknown] for paths in (gone, there))
        if gone:
            run("update-index", "--force-remove", "-z", "--stdin", paths=gone)
        if unmerged:        # whose kind of file counts where the disk can't tell
            run("update-index", "-z", "--index-info", paths=_first_entries(run("ls-files", "-u", "-z").out, unmerged))
        if there:
            _, missed = store_files(root, there, folder, store, prefix=prefix,
                                    pointer=lambda path: _pointer(root, inside + path), taken=taken, unread=unread)
            if missed:
                run("update-index", "--force-remove", "-z", "--stdin", paths=missed)
        with ExitStack() as stack:
            try:
                files = stack.enter_context(_Files(root, top))
                copied = stack.enter_context(_Copied(folder / "copies", taken))
                copies = stack.enter_context(_Copies(files, folder / "files", None, copied))
                for path in untracked:
                    if path.rpartition("/")[2] == ".gitattributes":
                        copies.take(path)
            except OSError as e:
                raise _os_error("could not copy the workspace's files", e) from e
            yield index, _in_tree(copies.tree)


def _closed(root: Path, top: tuple[str, ...], paths: list[str]) -> list[str]:
    """Those of `paths`, below `top` in `root`, of which nobody can say whether they are there. One behind a link is
    gone, wherever the link leads."""
    def fails(look: Callable[[str], object], path: str) -> bool:
        try:
            look(path)
        except OSError as e:
            return e.errno not in _GONE
        return False
    where = root.joinpath(*top)
    try:
        with _Files(root, top) as files:
            def held(path: str) -> None:
                *folder, name = path.split("/")
                os.stat(name, dir_fd=files.folder(tuple(folder)), follow_symlinks=False)
            # By its name too: git can look into a folder that can't be listed.
            return [path for path in paths if fails(held, path) and fails(lambda path: os.lstat(where / path), path)]
    except OSError as e:
        raise _os_error("could not read the workspace's files", e) from e


def _changed_files(raw: str) -> tuple[list[str], list[str], list[str], set[str]]:
    """From `git diff --raw -z` between an index and its work tree: the paths that have to leave the index first, those
    to store, those that are repositories, and those in conflict that are in the work tree."""
    submodule, fields = f"{GITLINK:o}", raw.split("\0")
    gone, there, repositories, unmerged = {}, {}, {}, set()      # in git's order
    for meta, path in zip(fields[::2], fields[1::2], strict=False):
        before, now, _, _, status = meta.removeprefix(":").split(" ")
        if now == "000000":
            gone[path] = True
            continue
        there[path] = True
        if status == "U":
            unmerged.add(path)
        if now == submodule:
            repositories[path] = True
            if before != submodule and status != "U":       # it stands where a file was
                gone[path] = True
    return list(gone), list(there), list(repositories), unmerged


def _first_entries(listed: str, unmerged: set[str]) -> list[str]:
    """From `git ls-files -u -z`, for `update-index --index-info`: the first entry of each path that is `unmerged`, the
    one that `git diff` of a commit and the work tree goes by."""
    entries: dict[str, str] = {}
    for line in filter(None, listed.split("\0")):
        meta, _, path = line.partition("\t")
        if path in unmerged:
            mode, blob, _ = meta.split(" ")
            entries.setdefault(path, f"{mode} {blob} 0\t{path}")
    return list(entries.values())


def _store_as_it_is(run, tree: Path, path: str) -> GitResult:
    """Store one file that git can't convert as `.gitattributes` says (`working-tree-encoding`), unconverted: a diff
    shows it so."""
    mode = os.lstat(tree / path).st_mode
    if not stat.S_ISREG(mode):
        raise Refusal(f"could not store {named(path)}: git takes no such file. Ask the agent to remove it, then "
                      "try again")
    blob = run("hash-object", "-w", "--no-filters", "--", path, tree=tree).out.strip()
    executable = "100755" if mode & stat.S_IXUSR else "100644"
    return run("update-index", "--add", "--replace", "--cacheinfo", f"{executable},{blob},{path}")


@contextmanager
def isolated_git_dir(repo: Path, base_env: dict, keep_on_error: bool = True, within: Path | None = None,
                     read_only: bool = False, resolved: tuple[Path, Path, Path] | None = None):
    """Yield (git flags, env, temp git dir) that run git on workspace `repo` through a throwaway GIT_DIR.

    The temp git dir gets an allowlisted copy of the workspace config and an empty hooks dir. Git works on a copy of the
    index and writes objects into a folder of its own, reading the workspace's in another (`_workspace_objects`), so it
    opens nothing in the workspace's git dir. On exit (on an exception too, unless `keep_on_error` is False) the host
    moves the new objects there, then the index if git changed it (`_index_back`), then the refs its git changed, those
    only (`_write_back`). With `read_only`, nothing is ever written back. `base_env` is the caller's environment: the
    owner's (global config kept for reviewed push credentials) or a member's (no owner config at all). Raises GitError
    for a workspace whose git dir escapes it. `resolved` is what `_resolve_workspace_git` gave for `repo` and `within`,
    when the caller has read it.
    """
    if resolved is None:
        resolved = _resolve_workspace_git(repo) if within is None else _resolve_workspace_git(repo, within)
    index_dir, metadata, work_tree = resolved
    # Copy-in and copy-out are one transaction among host callers (#426). Git in the container takes no part in this
    # lock; `_write_back` handles what it changes meanwhile (#1164). Keep other repos independent.
    shared = _SHARED_READS.get()
    with _locked_state(metadata), ExitStack() as stack:
        taken = shared.taken if shared is not None else stack.enter_context(_Taken())
        # For a repository to read that nobody knows, the folder above it may be an agent's.
        outer = _resolve(within or repo)
        session = _session_of(outer)
        if taken.whose is None:
            taken.whose = (session.user, str(session.path)) if session is not None else ("", str(outer))
        taken.check_refused()
        before = taken.earlier = dict(taken.state)
        ready = False

        def give_back() -> None:
            if not ready:       # otherwise the call has it to its end
                taken.refuse(before)
        stack.callback(give_back)       # after the copies are deleted
        raw_tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="harness-git-", dir=_temp_dir()))
        base = _resolve(Path(raw_tmp))  # canonical: the state copy refuses links anywhere on its paths
        tmp, hooks = base / "git", base / "hooks"
        hooks.mkdir(parents=True)
        tmp.mkdir()
        try:
            _copy_git_state(metadata, tmp, taken)
            state = _RefState.read(tmp)
            _check_ref_state(state)
            _check_git_folder(index_dir, metadata, taken)
            _write_isolated_config(tmp / "config", hooks)
            env = dict(base_env)
            _inject_config(env, _allowlisted_config(metadata / "config"))
            index = _copy_index(index_dir, base, taken)
        except StateLimit as e:
            below = os.path.relpath(work_tree, session.path if session is not None else outer)
            told = e if below == "." else e.at(Path(below).as_posix())
            try:
                if told is e:
                    raise
                raise told from e
            finally:
                del told    # its traceback has this frame: together they would keep `state` in memory
        # Beside the workspace, not in it, so that objects can be linked and moved rather than copied. `_add_all` keeps
        # its copies of files there too.
        private = stack.enter_context(_private_folder(
            session.path if session is not None else None if read_only else outer))
        lent = _lent_inside(metadata, session.path if session is not None else outer)
        lines = [_quoted(os.fsencode(view)) for view in _workspace_objects(metadata, lent, private, taken)]
        if session is not None and (work_tree == session.path or session.path / ".git" in (
                metadata, *(path.parent for path in lent if path.name == "objects"))):
            lines += session.borrows()
        made = _own_objects(private, lines)
        env["GIT_INDEX_FILE"] = str(base / "index")
        env["GIT_OBJECT_DIRECTORY"] = str(made)
        if read_only:
            env["GIT_OPTIONAL_LOCKS"] = "0"  # for status; `git diff` ignores it and refreshes the index regardless

        def keep() -> None:
            try:
                _pack_many(flags, env, made)
                _objects_back(made, metadata)
                try:
                    _index_back(index, index_dir)
                except _IndexConflict as e:
                    if not _head_moved(metadata, state):
                        raise
                    _copy_git_state(_HostCall(tmp, state), metadata)    # says which refs changed as well
                    raise _RefConflict(str(e)) from e
            except OSError as e:    # a link or a type change raced in after a check: fail closed
                raise _os_error("could not write git state", e) from e
            _copy_git_state(_HostCall(tmp, state), metadata)
        flags = _isolated_flags(work_tree, tmp, hooks)
        ready = True
        try:
            yield flags, env, tmp
        except BaseException:
            if keep_on_error and not read_only:
                with suppress(_RefConflict):  # the command's own error says more
                    keep()
            raise
        if not read_only:
            keep()


def is_url(repo: str) -> bool:
    return "://" in repo or repo.startswith("git@")


_SHOWN_LOGIN = re.compile(r"""(?<=://)[^\s/?#'"]*@""")


def _login_and_host(repo: str) -> tuple[str, str]:
    """The `user:password@` of a repository URL and the host after it; two empty strings for an address without one."""
    rest = repo.partition("://")[2]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    at = authority.rfind("@")
    if at < 0:
        # A "/", "?" or "#" in a password that nobody percent-encoded ends the authority early: `user:pass/word@host`.
        port = authority.partition(":")[2]
        if port and not port.isdigit() and not authority.startswith("["):
            at = rest.rfind("@")
    if at < 0:
        return "", ""
    return rest[:at + 1], re.split(r"[/?#]", rest[at + 1:], maxsplit=1)[0]


def without_login(text: str, repo: str) -> str:
    """`text` as events, errors, logs and answers may show it: without the login of the repository address `repo`,
    and without any other in a URL. Host, owner and repository stay. Pass the address as both to show the address.

    Git leaves a login out of most of its messages, not of all: it names the user it wants a password for, which is
    where a token often is. Call this before cutting a text, which could split an address. The name `git` by itself
    holds no secret and stays, as in `git@host:owner/repo` and `ssh://git@host/owner/repo`.
    """
    login, host = _login_and_host(repo)
    if login:
        name = re.sub(r":\d*$", "", host)  # ssh names the host without the port, and an IPv6 one without its brackets
        user = login[:-1].partition(":")[0] + "@"
        for known in (login, unquote(login), user, unquote(user)):  # the whole login first: `user:user@` ends in `user@`
            for shown in (name, name.strip("[]")):
                if known != "git@":
                    text = text.replace(known + shown, shown)
    return _SHOWN_LOGIN.sub(lambda m: m[0] if m[0] == "git@" else "", text)


# ---------------------------------------------------------------- the login of the project's address, out of a workspace

# Far beyond any ordinary workspace: the agent writes these files, and the run waits for the clean-up.
_CONFIG_BYTES = 2**20
_LOGINS = 20  # different ones in the addresses of `origin`
_MODULE_DEPTH = 64  # folders below `.git/modules`
_LOGIN_SECONDS = 30.0  # for the whole workspace
_SSH_USER = re.compile(r"(?:ssh|git\+ssh|ssh\+git)://[^\s/?#:@]*@(?![^/?#]*@)")


class LoginStays(GitError):
    """A login could not be taken out of a workspace, so no run may start there. `denied`: for lack of permission, so
    it can work once the files belong to the daemon user."""

    def __init__(self, reason: str | Exception, denied: bool = False,
                 advice: str = "repair or remove that file in the workspace, or start a new session", repo: str = ""):
        def said(why: str) -> str:
            return (f"the run did not start: could not take the repository's login out of the workspace's git config: "
                    f"{without_login(why, repo)}. The work in the workspace is untouched; {advice}.")
        super().__init__(said(f"{reason.strerror} ({reason.filename})" if isinstance(reason, OSError) and reason.strerror
                              else str(reason)),
                         shown=said(shown(reason) if isinstance(reason, Exception) else reason))
        self.denied = denied


def _saved_address(address: str) -> str:
    """The repository address `address` as a workspace may hold it: without its login. An ssh user name alone stays:
    it is no secret, and a fetch needs it."""
    return address if _SSH_USER.match(address) else without_login(address, address)


def _login_pattern(addresses: list[str]) -> re.Pattern | None:
    """What to replace by `://` in a git config file to take the logins of `addresses` out of it: a whole login in
    every URL, and its user name alone in a URL on the same host (not for ssh, see `_saved_address`). Any other login
    stays: a remote that the agent added with one still works. None when there is no login."""
    whole, users = set(), set()
    for address in {address for address in addresses if _saved_address(address) != address}:
        if len(address) > 4096:
            raise LoginStays("the address of origin is longer than 4096 characters")
        for inner in re.finditer("://", address):  # `https://proxy/https://user:token@host/...` too
            login, host = _login_and_host(address[inner.start():])
            user = login[:-1].partition(":")[0] + "@"
            if ":" in login:
                whole.add(login)
            if user != "git@":  # the name `git` holds no secret, see `without_login`
                users.add((user, host))
        if len(whole | users) > 2 * _LOGINS:
            raise LoginStays(f"the addresses of origin hold more than {_LOGINS} different logins")
    if not whole and not users:
        return None

    def spelled(login: str) -> str:  # as it is, and as git writes it into a config file
        quoted = login.replace("\\", "\\\\").replace('"', '\\"')
        return f"(?:{re.escape(login)}|{re.escape(quoted)})"

    logins = [spelled(login) for login in sorted(whole, key=len, reverse=True)]  # `a:p@w@` before `a:p@`
    logins += [f"(?<!ssh://)(?<!ssh\\+git://){spelled(user)}(?={re.escape(host)}(?![\\w.:-]))" for user, host in users]
    return re.compile(f"://(?:{'|'.join(logins)})")


def _origin_with_login(text: str) -> list[str]:
    """The addresses of the remote `origin` in git config file `text` that hold a login."""
    listed = _run(["config", "--file", "-", "--null", "--list"], check=False, env=_isolate_env(), input_=text,
                  lossless=True, timeout=30)
    if listed.code != 0:  # broken: git reads no address from it, and the agent may repair it if it holds no login
        if any(_saved_address(word) != word for word in text.split()):
            raise LoginStays("git can't read .git/config, and there is a login in it")
        return []
    entries = (item.partition("\n") for item in listed.out.split("\0"))
    return [value for key, _, value in entries
            if key in ("remote.origin.url", "remote.origin.pushurl") and _saved_address(value) != value]


def _read_config(git_dir: _StateDir) -> str:
    data = git_dir.read_bytes("config", most=_CONFIG_BYTES + 1)
    if len(data) > _CONFIG_BYTES:
        raise LoginStays(f"{named(f'{git_dir.path.name}/config')} is larger than {_CONFIG_BYTES >> 10} KB")
    return data.decode("utf-8", "surrogateescape")


def _drop_from_config(git_dir: _StateDir, login: re.Pattern) -> None:
    """Rewrite `config` in `git_dir` without what `login` matches, under git's lock; not if it holds none.

    An edit of the text, so it also reaches a URL in a key (`url.<address>.insteadOf`) or a comment, moves nothing
    else, and puts no login into the arguments of a `git config`."""
    def cleaned() -> bytes:
        return login.sub("://", _read_config(git_dir)).encode("utf-8", "surrogateescape")

    if not login.search(_read_config(git_dir)):
        return
    if git_dir.fd is not None and not (folder := os.fstat(git_dir.fd).st_mode) & stat.S_IWUSR:
        with suppress(PermissionError):  # made read-only by the agent; if it isn't ours, the caller hands it back
            os.chmod(git_dir.fd, stat.S_IMODE(folder) | stat.S_IWUSR)
    try:
        with _entry_lock(git_dir, "config", time.monotonic() + _lock_wait(git_dir)) as lock:
            mode = os.stat(git_dir._at("config"), dir_fd=git_dir.fd, follow_symlinks=False).st_mode
            os.chmod(lock.fd, stat.S_IMODE(mode) & 0o777)
            lock.commit(cleaned())
    except _RefConflict:  # git holds this lock for an instant, so a killed git left it: don't wait for ever
        git_dir.write_bytes("config", cleaned())


def _lock_wait(git_dir: _StateDir) -> float:
    """How long to wait for a lock on `config`: until it is `_REF_LOCK_WAIT` old. Many that a killed git left are then
    waited for once, together, and old ones not at all."""
    try:
        made = os.stat(git_dir._at("config.lock"), dir_fd=git_dir.fd, follow_symlinks=False).st_mtime
    except FileNotFoundError:
        return _REF_LOCK_WAIT
    age = time.time() - made
    return _REF_LOCK_WAIT - age if 0 <= age < _REF_LOCK_WAIT else 0


def _drop_from_modules(directory: _StateDir, login: re.Pattern, deadline: float, depth: int = 0) -> None:
    """`_drop_from_config` for the git dir of each submodule below `directory` (`.git/modules`): git resolves a
    relative submodule address against `origin`, login included."""
    if depth > _MODULE_DEPTH:
        raise LoginStays(f"folders in .git/modules are nested more than {_MODULE_DEPTH} deep")
    for name in directory.names():
        if time.monotonic() >= deadline:
            raise LoginStays(f"it took longer than {_LOGIN_SECONDS:.0f} seconds",  # what is done stays done
                             advice="send a message to go on with it")
        kind = directory.kind(name)
        if kind == _OTHER:
            raise Refusal(f"refusing symlinked or special git state {named(f'modules/{name}')}")
        if kind != _DIR:
            continue
        with directory.subdir(name) as sub:
            if sub.kind("HEAD") == _MISSING:  # the `a` of a submodule `a/b`
                _drop_from_modules(sub, login, deadline, depth + 1)
                continue
            _drop_from_nested(sub, login, deadline, depth + 1)
            if sub.kind("config") != _MISSING:
                _drop_from_config(sub, login)


def _drop_from_nested(git_dir: _StateDir, login: re.Pattern, deadline: float, depth: int = 0) -> None:
    kind = git_dir.kind("modules")
    if kind == _OTHER:
        raise Refusal("refusing symlinked or special git state modules")
    if kind == _DIR:
        with git_dir.subdir("modules") as modules:
            _drop_from_modules(modules, login, deadline, depth)


def drop_login(workspace: Path, repo: str = "") -> None:
    """Take the project's login out of the git configuration of `workspace` and its submodules, before a run starts.

    For a workspace that an earlier version cloned from an address with a login. That login is the one in `repo`, the
    project's address now, and any in the address of `origin`: the project's may have changed since. Only addresses
    change; commits, branches, files and remotes stay (`_login_pattern`).

    Raises LoginStays when a login is there and can't be removed, or when the configuration can't be checked, so that
    no run starts with it. A git dir that the host refuses as a whole (a link, say; not one it has no permission for)
    does that only when `repo` has a login: host git reports it otherwise.
    """
    if not os.path.lexists(workspace / ".git"):
        return
    deadline = time.monotonic() + _LOGIN_SECONDS
    try:
        metadata = _resolve_workspace_git(workspace)[1]
    except (GitError, OSError) as e:
        denied = isinstance(e, PermissionError) or isinstance(e.__cause__, PermissionError)
        if not denied and _saved_address(repo) == repo:
            return
        raise LoginStays(e, denied, repo=repo) from None
    try:
        with _StateDir.open(metadata) as git_dir:
            if git_dir.kind("config") == _MISSING:
                return
            text = _read_config(git_dir)
            known = _login_pattern([repo])  # known without git's reading of the file, which may be broken
            login = _login_pattern([repo, *_origin_with_login(known.sub("://", text) if known else text)])
            if login is None:
                return
            _drop_from_nested(git_dir, login, deadline)
            _drop_from_config(git_dir, login)  # last: after a failure above, `origin` still names the login
            if _origin_with_login(_read_config(git_dir)):
                raise LoginStays("the address of origin still holds one")
    except LoginStays:
        raise
    except (GitError, OSError, subprocess.SubprocessError) as e:
        raise LoginStays(e, isinstance(e, PermissionError), repo=repo) from None


def branch_name(sid: str) -> str:
    return f"agent/{sid}"


def source_path(project: Project) -> Path | None:
    return None if is_url(project.repo) else Path(project.repo)


def _is_bare(repo: Path) -> bool:
    return git(repo, "rev-parse", "--is-bare-repository", trusted=True).out.strip() == "true"


def prepare(project: Project, workspace: Path, sid: str, shared: bool = False, base_only: bool = False) -> dict:
    """Clone the project into the empty workspace and create the session branch. `shared` (local sources only)
    borrows the source's objects through git alternates instead of copying them. `base_only` clones just the base
    branch through the git transport, so the workspace holds neither other branches nor their objects.

    A login in the project's address never reaches the workspace, not even while the clone runs: git is asked for the
    address without it, which is what it saves as `origin`, and told for this one call where to connect instead."""
    require_host_git()  # before the clone writes anything
    src = project.repo
    if not is_url(src) and not Path(src).is_dir():
        raise GitError(f"project {project.name}: repository {src} doesn't exist", 400,
                       f"project {project.name}: its repository doesn't exist. Ask the person who runs the server to "
                       "correct the project's address")
    with _no_folder_named(workspace):
        workspace.mkdir(parents=True, exist_ok=True)    # it stays, empty, when the clone fails
    with cloned_beside(workspace, sid) as tree, session_workspace(tree, lambda: borrowed(src, shared, base_only)):
        return _prepare(project, tree, sid, shared, base_only)


@contextmanager
def _no_folder_named(workspace: Path) -> Iterator[None]:
    """An OSError before a clone to `workspace` becomes a GitError that shows no path of the host."""
    try:
        yield
    except OSError as e:
        raise GitError(f"could not get ready for a clone to {workspace}: {e}", shown="a folder for the project's "
                       "repository could not be read or made, so nothing was cloned. Ask the person who runs the server "
                       "whether its disk is full") from e


def refuse_a_full_workspace(workspace: Path) -> None:
    """Refuse a first clone into a workspace that has files: they are the session's. One that can't be listed raises
    OSError."""
    if workspace.exists() and any(workspace.iterdir()):
        raise _workspace_not_empty(workspace)


def _workspace_not_empty(workspace: Path) -> GitError:
    return GitError(f"workspace {workspace} is not empty", shown="the workspace is not empty, so the project's "
                    "repository was not cloned into it. Its files stay as they are. To work with the repository, start "
                    "a new session")


def _clone_prefix(sid: str) -> str:
    return f".clone-{sid}-"


def unfinished_clones(workspace: Path, sid: str) -> list[Path]:
    """What a stopped Server or runner left of session `sid`'s first clone (`cloned_beside`).

    Only of this session's, also where another's id goes on after this one with a "-": what `mkdtemp` puts after the
    prefix never has a "-" in it. (The ids the Server makes have none either.)"""
    if not workspace.parent.is_dir():
        return []
    prefix = _clone_prefix(sid)
    return [folder for folder in sorted(workspace.parent.iterdir())
            if folder.name.startswith(prefix) and "-" not in folder.name[len(prefix):] and not folder.is_symlink()]


def erase_unfinished_clones(workspace: Path, sid: str) -> None:
    """Remove `unfinished_clones` with their session. OSError when one stays, so that nobody takes it for erased."""
    for folder in unfinished_clones(workspace, sid):
        remove_tree(folder)


def drop_unfinished_clones(workspace: Path, sid: str) -> None:
    """Remove `unfinished_clones` before a new clone, which one that stays doesn't stop."""
    with _no_folder_named(workspace):
        left = unfinished_clones(workspace, sid)
    for folder in left:
        _remove_clone(folder)


def _remove_clone(folder: Path) -> None:
    try:
        remove_tree(folder)
    except Exception as e:  # noqa: BLE001 - whatever it is, it must not replace how the clone ended
        log.warning("part of a clone stays in %s: %s: %s", folder, type(e).__name__, e)


@contextmanager
def cloned_beside(workspace: Path, sid: str) -> Iterator[Path]:
    """Gives the path of a folder, not made yet, for session `sid`'s first clone, and moves it to `workspace` when the
    block ends without an error.

    The folder is beside the workspace, where only the harness writes. So a clone that fails is removed without a look
    at the workspace. The move is one rename, which replaces an empty folder and never one that has files, a link or a
    file: what appears in the workspace while the clone runs stays, and the clone is refused. A folder that can't be
    removed is named in the log and goes with the session's next clone, or with the Server's cleanup."""
    with _no_folder_named(workspace):
        refuse_a_full_workspace(workspace)
        drop_unfinished_clones(workspace, sid)
        workspace.parent.mkdir(parents=True, exist_ok=True)
        outside = Path(tempfile.mkdtemp(prefix=_clone_prefix(sid), dir=workspace.parent))
    try:
        yield outside / "tree"
        try:
            os.rename(outside / "tree", workspace)
        except OSError as e:
            if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise _workspace_not_empty(workspace) from None
            raise GitError(f"could not move the clone to {workspace}: {e}", shown="the repository was cloned, but could "
                           "not be moved into the workspace. Start a new session") from e
    finally:
        _remove_clone(outside)


def _prepare(project: Project, workspace: Path, sid: str, shared: bool, base_only: bool) -> dict:
    src = project.repo
    if base_only:
        args = ["clone", "--no-local", "--single-branch", "--config", "core.autocrlf=false"]
    else:
        args = ["clone", "--shared" if shared else "--no-hardlinks", "--config", "core.autocrlf=false"]  # LF checkout
    if project.base_branch:
        args += ["--branch", project.base_branch]
    saved, env = _saved_address(src), None
    if saved != src:
        env = os.environ.copy()
        _inject_config(env, [(f"url.{src}.insteadOf", saved)])
    result = git(None, *args, "--", saved, str(workspace), check=False, env=env)
    if result.code != 0:
        if project.base_branch and "Remote branch" in result.text and "not found" in result.text:
            raise Refusal(f"base branch {project.base_branch} was deleted or is inaccessible")
        name = without_login(src, src)
        ours = name if is_url(src) and not src.lower().startswith("file:") else "the project's repository"
        raise git_could_not(f"could not clone {name}", result, src, f"could not clone {ours}")
    base_branch = git(workspace, "rev-parse", "--abbrev-ref", "HEAD", read_only=True).out.strip()
    base_commit = git(workspace, "rev-parse", "HEAD", read_only=True).out.strip()
    branch = branch_name(sid)
    git(workspace, "checkout", "-q", "-b", branch)
    cfg = workspace / ".git" / "config"  # real file: isolation would otherwise throw the identity away
    for key, value in (("user.name", AGENT_NAME), ("user.email", AGENT_EMAIL)):
        git(None, "config", "--file", str(cfg), key, value)
    return {"branch": branch, "base_branch": base_branch, "base_commit": base_commit}


def refresh_origin(project: Project, workspace: Path, base_branch: str = "", own_branch: str = "") -> str:
    """Fetch the source so `origin/<base>` is current when the agent starts a run. Returns the first error or ''.

    Fetches from `project.repo`, not the workspace's `origin` URL, which the agent can rewrite and which holds no
    login. With `base_branch`, only that branch is fetched, and from a URL source the session's `own_branch`, which
    `push` records in the workspace.

    Clean-up takes work that has a record for saved. So then, and always with a `file://` source, all records go first,
    the base's too, and only a branch that is fetched gets one again: a fetch that fails or never ends leaves no old one.
    What they named is told to the source, so that it isn't sent again. When a record can't be removed, nothing is
    fetched, and clean-up doesn't count the records (`_records_stay`). Every branch of another URL source is fetched over
    the old records: such a source is often out of reach for a while, and they stay as long.

    Takes a login that an earlier version left in the workspace out of it before it fetches, and raises LoginStays if that
    fails (`drop_login`).
    """
    if base_branch:
        renewed = own_branch != "" and is_url(project.repo)
    else:
        renewed = project.repo.lower().startswith("file://")
    unmarked = _doubt_records(workspace, True) if renewed else None
    drop_login(workspace, project.repo)
    had: list[str] = []
    if base_branch or renewed:
        try:
            if unmarked:
                raise unmarked
            had = _drop_records(workspace, base_branch, symbolic_only=not renewed)
            if renewed and (failed := _doubt_records(workspace, False)):
                raise failed
        except GitError as e:
            return tell("could not refresh origin", e, project.repo)
    if not (base_branch and renewed):
        return _fetch_origin(project, workspace, base_branch, had=had)
    errors = []
    for branch in dict.fromkeys((base_branch, own_branch)):
        try:
            errors.append(_fetch_origin(project, workspace, branch, may_be_missing=branch == own_branch, had=had))
        except subprocess.TimeoutExpired as e:      # the source hangs, and would for the next branch as well
            errors.append(tell("could not refresh origin", e, project.repo))
            break
    return next(filter(None, errors), "")


_RECORDS = "refs/remotes/origin/"
_IN_DOUBT = "harness-old-records"       # the file in a workspace's git dir that says that a refresh didn't remove them
_TOLD_COMMITS = 200     # of the records that were dropped; together well below the 32,767 characters of a command line


def _doubt_records(workspace: Path, doubted: bool) -> GitError | None:
    """Mark that clean-up mustn't count the workspace's records, before a refresh removes them, or take the mark away once
    they are gone. So a refresh that is stopped halfway, or by a lock that somebody removes later, leaves no old record
    that counts. Returns what went wrong: the login has to go out of the workspace all the same."""
    try:
        metadata = _resolve_workspace_git(workspace)[1]
        with _locked_state(metadata), _StateDir.open(metadata) as git_dir:
            if doubted:
                git_dir.write_bytes(_IN_DOUBT, b"")
            else:
                git_dir.unlink_file(_IN_DOUBT)
    except GitError as e:
        return e
    except OSError as e:
        return _os_error("could not mark the records of origin", e)
    return None


def _drop_records(workspace: Path, base_branch: str, symbolic_only: bool) -> list[str]:
    """Remove what the workspace has recorded of its source's branches, or only the symbolic ones: a fetch of one branch
    by its name writes to where such a one leads, which can be a local branch (git passes them over in a fetch of every
    branch). `origin/HEAD` stays when it leads to another record, as git makes it: by itself it says nothing. The refs
    are read as files, since git doesn't list a symbolic one that leads nowhere.

    Returns commits that the removed records named and the workspace has, `_TOLD_COMMITS` at most: the base's, then the
    newest. What only the others named may be downloaded once more."""
    with isolated_git_dir(workspace, _isolate_env()) as (flags, env, tmp):
        gone, named_there = [], {}
        for ref, value in _RefState.read(tmp).refs.items():
            leads_to = _symbolic(value)
            if not ref.startswith(_RECORDS) or not _under_refs(ref) or symbolic_only and leads_to is None:
                continue
            if ref != f"{_RECORDS}HEAD" or leads_to is None or not leads_to.startswith(_RECORDS):
                gone.append(ref)
                if leads_to is None:
                    named_there[ref] = value.decode("ascii", "replace")
        if not gone:
            return []
        _run([*flags, "update-ref", "--no-deref", "--stdin"], env=env, lossless=True,
             input_="".join(f"delete {ref}\n" for ref in sorted(gone)))
        newest = _run([*flags, "rev-list", "--no-walk=sorted", "--ignore-missing", "--stdin"], env=env, check=False,
                      input_="".join(f"{commit}\n" for commit in sorted(set(named_there.values())))).out.split()
        base = named_there.get(f"{_RECORDS}{base_branch}")
        return sorted(newest, key=lambda commit: commit != base)[:_TOLD_COMMITS]


def _fetch_origin(project: Project, workspace: Path, base_branch: str, may_be_missing: bool = False,
                  had: Sequence[str] = ()) -> str:
    """`refresh_origin` for one branch, or for all without one. `had`: commits that the workspace has although no ref may
    name them. Git tells them to the source with those that the refs name, and records nothing of them."""
    tips = [f"--negotiation-tip={tip}" for tip in (*had, "refs/*")] if had else []
    refspec = (f"+refs/heads/{base_branch}:{_RECORDS}{base_branch}" if base_branch
               else f"+refs/heads/*:{_RECORDS}*")
    try:
        result = git(workspace, "fetch", "--quiet", "--prune", *tips, "--", project.repo, refspec, timeout=300,
                     check=False)
        missing = result.code != 0 and not result.refused and base_branch != "" and _is_missing(
            project, workspace, base_branch)
    except ObjectsLimit as e:       # the run starts all the same: its agent can run `git gc`
        return tell("could not refresh origin", e, project.repo)
    if result.code == 0 or missing and may_be_missing:
        return ""
    return tell("could not refresh origin", result.refused or GitError(
        ending(result.text, project.repo), shown=_NO_SUCH_BRANCH if missing else _known_failure(result)), project.repo)


def _is_missing(project: Project, workspace: Path, branch: str) -> bool:
    """Whether the source answers that it has no such branch. By git's exit code: its words are in the server's
    language."""
    try:
        return git(workspace, "ls-remote", "--exit-code", "--", project.repo, f"refs/heads/{branch}", timeout=60,
                   check=False, read_only=True).code == 2
    except subprocess.TimeoutExpired:
        return False


def _ignored_submodules(workspace: Path) -> set[str]:
    """The paths of the submodules that `.gitmodules` marks `ignore = all`: git shows no change of theirs that isn't
    staged. The host's `status` shows it, since the option it needs beats `.gitmodules`."""
    modules = workspace / ".gitmodules"
    if modules.is_symlink() or not modules.is_file():
        return set()
    listed = git(None, "config", "--file", str(modules), "--null", "--get-regexp", r"^submodule\..*\.(path|ignore)$",
                 check=False, timeout=30, lossless=True).out
    values: dict[str, dict[str, str]] = {"path": {}, "ignore": {}}
    for item in filter(None, listed.split("\0")):
        key, _, value = item.partition("\n")
        name, _, field = key.rpartition(".")
        values[field][name] = value
    return {path for name, path in values["path"].items() if values["ignore"].get(name) == "all"}


def _uncommitted(workspace: Path) -> bool:
    """Whether the workspace has something to commit. Work inside a submodule that isn't committed there is nothing:
    the commit holds a submodule's pointer only."""
    listed = git(workspace, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal",
                 read_only=True, lossless=True).out
    entries = [(entry[:2], entry[3:]) for entry in listed.split("\0") if entry]
    if any(code not in (" M", " D") for code, _ in entries):
        return True
    paths = {path for _, path in entries}
    hidden = paths & _ignored_submodules(workspace) if paths else paths
    if hidden:      # `.gitmodules` can name any path: only a submodule in the index (which is HEAD's here) counts
        listed = git(workspace, "ls-files", "--stage", "-z", read_only=True, lossless=True).out
        hidden &= {entry.partition("\t")[2] for entry in listed.split("\0") if entry.startswith(f"{GITLINK:o} ")}
    return bool(paths - hidden)


def snapshot(workspace: Path, message: str) -> bool:
    """Commit anything the agent left uncommitted, so the branch holds all of its work. Returns True if it did.
    Raises `NotSaved`, after the commit, when files had to be left out. A merge that the agent resolved and didn't commit
    is saved as one; one that isn't finished stays open beside an ordinary commit."""
    if not (workspace / ".git").exists():
        return False
    for last in (False, False, True):
        git_dir = _resolve_workspace_git(workspace)[0]
        theirs, saved = _merge_head(git_dir), False
        if not theirs and not _uncommitted(workspace):
            return False
        try:
            with isolated_git_dir(workspace, _isolate_env()) as (flags, env, tmp):
                merge = _open_merge(flags, env, tmp, theirs) if theirs else None
                staged, left_out = _add_all(workspace, flags, env, 600)
                if staged.code != 0:
                    raise _failed(("add", "-A"), staged)
                committed = _commit_index(flags, env, message, None if left_out else merge)
                if merge is not None:   # so it is too when the last save got no further than its commit
                    saved = _run([*flags, "merge-base", "--is-ancestor", theirs, "HEAD"], env=env, check=False).code == 0
        except _IndexConflict:      # no ref has changed yet; even a `git status` of the agent's can write the index
            if last:
                raise
            continue
        if saved:
            _end_merge(git_dir, theirs)
        if left_out:
            raise NotSaved(*left_out, committed)
        return committed
    return False


def save_work(workspace: Path, message: str) -> dict:
    """`snapshot` for the end of a run, where files that git can't store don't hold up the rest: `auto_commit` says
    whether there was something to commit, and `not_saved`, only when files were left out, which they are."""
    try:
        return {"auto_commit": snapshot(workspace, message)}
    except NotSaved as e:
        return {"auto_commit": e.committed, "not_saved": str(e)}


def head(workspace: Path, trusted: bool = False) -> str:
    return git(workspace, "rev-parse", "HEAD", trusted=trusted, read_only=True).out.strip()


def commits_ahead(workspace: Path, base: str) -> list[str]:
    """The commits of HEAD that `base` (a commit or a ref) doesn't have, one line each. Raises GitError when git can't
    list them: an empty list always means that there are none."""
    try:
        listed = git(workspace, "log", "--format=%h %s", "--no-color", f"{base}..HEAD", check=False, read_only=True)
        problem = "" if listed.code == 0 else ending(listed.text, most=500) or f"exit code {listed.code}"
    except subprocess.TimeoutExpired:
        raise Refusal(f"git could not list the commits after {base}: it ran into the time limit") from None
    if problem:
        raise GitError(f"git could not list the commits after {base}: {problem}", shown=_known_failure(listed))
    return listed.out.splitlines()


def saved_commits(workspace: Path, base_commit: str) -> dict:
    """`commits_ahead` for the end of a run, where the branch is saved already: `commits`, and `commits_error` only when
    git couldn't list them. That is a fixed sentence for the session; what git said goes to the log."""
    try:
        return {"commits": commits_ahead(workspace, base_commit)}
    except GitError as e:
        log.warning("the branch in %s is saved, but its commits are not listed: %r", workspace.name, str(e))
        return {"commits": [], "commits_error": "git could not list its commits"}


def yes_or_no(repo: Path, *args: str) -> bool | None:
    """Git's yes (exit code 0) or no (1, without a message) to a command that asks something in a workspace, or None
    when it can't tell."""
    answer = git(repo, *args, timeout=60, check=False, read_only=True)
    if answer.code == 0:
        return True
    return False if answer.code == 1 and not answer.err.strip() else None


WORK_SECONDS = 200          # for the check of one workspace; the Server waits 300 for a runner's answer
WORK_REPOSITORIES = 200     # that a workspace may hold and still be checked
SANDBOX_WORKSPACE = "/workspace"    # where the container has it


def reason_to_keep(project: Any, workspace: Path, sid: str, branch: str, base_commit: str, merged: str = "") -> str:
    """Why removing this workspace would lose work, for a person to read, or ''. The branch of a local project is saved
    to its source first. `project` is the Server's or the runner's, None when it isn't configured any more. A session
    without a base commit never had a repository checked out. `merged` is the start of the commit that was merged into
    the base: a branch that is still there needs no saving."""
    if not base_commit:
        return ""
    if not project or not project.repo:
        return "its project is no longer set up with a repository"
    if not os.path.lexists(workspace / ".git"):
        return "its git repository is missing"
    known = [base_commit]
    try:
        if source_path(project) is not None:
            snapshot(workspace, f"Uncommitted work before cleanup (session {sid})")
            tip = git(workspace, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False, read_only=True).out
            if not merged or not tip.startswith(merged):
                publish_local(project, workspace, branch, ahead_stays=True)
            known.append(f"refs/heads/{branch}")
        return _work_only_here(workspace, known, project.repo.lower().startswith("file://"))
    except subprocess.TimeoutExpired:
        return "git could not save or check it: it ran into the time limit"
    except GitError as e:
        return f"git could not save or check it: {e}"


def _work_only_here(workspace: Path, known: list[str], renewed: bool = False) -> str:
    """What the workspace, a repository checked out inside it, or a linked worktree of either holds that is nowhere
    else: a commit of HEAD, of a local branch, of a stash or that git keeps for a command (`_parked_commits`) that
    neither `origin` nor `known` has, such a command that isn't finished, or an uncommitted file. '' only when git has
    said for each of them that there is none; GitError when it can't tell. What git ignores isn't looked at, but for
    linked worktrees, and neither are commits that only a tag or a repository's own reflog still names: tags come with
    the clone, too, and git doesn't record who made one. `renewed`: each refresh drops the workspace's records of `origin`
    first, so where it can't (`_records_stay`) they don't count."""
    ends, seen, count, base = time.monotonic() + WORK_SECONDS, set(), 0, known[0]
    waiting = [_Checkout(workspace, of_the_workspace=True)]
    while waiting:
        place, count = waiting.pop(), count + 1
        if count > WORK_REPOSITORIES:
            return "it has too many repositories inside to check"
        repo, linked, top = place.repo, place.linked, place.repo == workspace and place.linked is None
        within, which = (None, "it") if top else (workspace, f"a {'linked worktree' if linked else 'repository'} inside it")
        git_dir, metadata = linked or _resolve_workspace_git(repo, within)[:2]
        seen |= {git_dir, metadata}
        with shared_reads() if linked is None else _reads_of_a_worktree(workspace, place):
            if linked is None:          # for its worktrees as well
                if not top:
                    known = _from_a_remote(repo, within, ends, metadata, place.recorded)
                parked = _parked_commits(metadata, top)
                named = _told(repo, within, ends, "rev-list", "--no-walk", "--ignore-missing", "--stdin",
                              input_="".join(f"{commit}\n" for commit in parked.named)).split() if parked.named else []
                # `--all` is HEAD and every ref. Stashes behind the last one are in its reflog, so the last one is
                # enough.
                recorded = () if top and renewed and _records_stay(metadata) else ("--remotes=origin",)
                if _told(repo, within, ends, "rev-list", "--max-count=1", "--exclude=refs/remotes/*",
                         "--exclude=refs/tags/*", "--all", "--stdin", "--not", *recorded,
                         input_="".join(f"{commit}\n" for commit in (*parked.commits, *named,
                                                                     *(f"^{commit}" for commit in known)))):
                    return f"{which} has commits or stashed changes that exist only there"
                if parked.unfinished:
                    return f"{which} has a rebase or another git command that is not finished"
            if place.gone:
                if _told(repo, within, ends, "diff", "--cached", "--name-only", "-z"):
                    return f"{which} has files that were not committed"
                continue
            # "<tag> <mode> <object> <stage>\t<path>": the tag is a small letter or S for a file `status` passes over.
            listed = _told(repo, within, ends, "ls-files", "-v", "--stage", "-z").split("\0")
            inside = {entry.partition("\t")[2] for entry in listed if entry[2:].startswith(f"{GITLINK:o} ")}
            passed_over = [entry.partition("\t")[2] for entry in listed if entry[:1].islower() or entry[:1] == "S"]
            status = _told(repo, within, ends, "status", "--porcelain=v1", "-z", "--no-renames",
                           "--untracked-files=normal").split("\0")
            changed = [(entry[:2], entry[3:]) for entry in status if entry]
            commit = base if place.of_the_workspace else "HEAD"
            pointers = _pointers(repo, within, ends, commit, inside) if inside else {}
        if top and changed:         # what `_uncommitted` leaves out as well: no commit can hold it
            hidden = inside & _ignored_submodules(workspace)
            changed = [(code, path) for code, path in changed if code not in (" M", " D") or path not in hidden]
        if changed:
            return f"{which} has files that were not committed"
        if any(_is_there(repo / path) for path in passed_over):
            return f"{which} has files that git was told not to look at"
        # A folder with tracked files can have a repository of its own, which `status` says nothing about.
        inside |= {path for path in _folders_above(entry.partition("\t")[2] for entry in listed)
                   if _is_there(repo / path / ".git")}
        for path in sorted(inside):
            if _is_there(repo / path / ".git"):
                waiting.append(_Checkout(repo / path, pointers.get(path, "")))
            elif _holds_entries(repo / path):       # git shows nothing of such a folder
                return "a repository inside it has lost its .git, but not its files"
        if linked is None:
            waiting += _linked_worktrees(workspace, metadata, top, ends)
    if any(_submodule_repositories(folder) - seen for folder in list(seen)):
        return "it has the repository of a submodule that is no longer checked out"
    return ""


def _records_stay(metadata: Path) -> bool:
    """Whether this git dir has records of `origin` that a refresh couldn't remove (`_doubt_records`), or couldn't now:
    a git that was stopped left a lock, or the folder isn't the harness's to write to."""
    def fail(e: OSError) -> None:
        raise _os_error("could not look at the records of origin", e) from e

    return (_is_there(metadata / _IN_DOUBT) or _is_there(metadata / "packed-refs.lock")
            or not os.access(metadata, os.W_OK)
            or _is_there(metadata / _RECORDS) and any(name.endswith(".lock") for _, _, names in
                                                      os.walk(metadata / _RECORDS, onerror=fail) for name in names))


def _is_there(path: Path) -> bool:
    """Whether something, a link as well, is at `path`. GitError when that can't be told, as in a closed folder."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        raise _os_error("could not look at a place inside it", e) from e
    except ValueError as e:
        raise Refusal("could not look at a place inside it: nothing can have such a name") from e
    return True


def _folders_above(paths: Iterable[str]) -> set[str]:
    """The folders that `paths` lie in, at any depth."""
    folders: set[str] = set()
    for path in paths:
        folder = path.rpartition("/")[0]
        while folder and folder not in folders:
            folders.add(folder)
            folder = folder.rpartition("/")[0]
    return folders


@dataclass(frozen=True)
class _Checkout:
    """Where `_work_only_here` looks: a repository, for which the one around it `recorded` a commit, or a worktree that
    is `linked` to one. Of that, its own git dir and the repository's; `gone`: its folder isn't in the workspace."""
    repo: Path
    recorded: str = ""
    linked: tuple[Path, Path] | None = None
    of_the_workspace: bool = False      # the workspace's own repository, or a worktree of it
    gone: bool = False


def _on_the_host(pointer: str, root: Path) -> str:
    """A path in a pointer file of git: one in the sandbox is one in the workspace `root`."""
    inside = pointer.startswith(f"{SANDBOX_WORKSPACE}/")
    return str(root / pointer[len(SANDBOX_WORKSPACE) + 1:]) if inside else pointer


def _leads_to(folder: _StateDir, git_dir: Path, root: _StateDir) -> bool:
    """Whether the `.git` in a worktree's folder is the file that names its `git_dir`. Anything else there can be, or
    lead to, a repository that nobody has looked into."""
    if folder.kind(".git") != _FILE:
        return False
    try:
        pointer = _on_the_host(_gitdir_line(_read_pointer(folder, ".git")), root.path)
        return root.path.joinpath(*_pointer_parts(pointer, folder.path.relative_to(root.path).parts, root.path,
                                                  "directory")) == git_dir
    except StateLimit:
        raise
    except GitError:
        return False


def _refuse_moved_worktrees(root: Path, names: set[str], ends: float) -> None:
    """GitError when a `.git` file in the workspace `root` names one of the worktrees `names`, which aren't where git
    recorded them: somebody moved it without git."""
    waiting = [root]
    with _StateDir.open(root) as held:
        while waiting:
            if time.monotonic() > ends:
                raise Refusal("it ran into the time limit")
            folder, git_file = waiting.pop(), False
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            waiting.append(folder / entry.name)
                        elif entry.name == ".git":
                            git_file = entry.is_file(follow_symlinks=False)
            except OSError as e:
                raise _os_error("could not look for a linked worktree inside it", e) from e
            if not git_file:
                continue
            parts = folder.relative_to(root).parts
            with _open_parts(held, parts, "worktree") as place:
                text = _read_pointer(place, ".git")
            try:
                pointer = os.path.normpath(_gitdir_line(text)).replace("\\", "/").split("/")
            except GitError:        # it isn't git's
                continue
            if pointer[-2:-1] == ["worktrees"] and pointer[-1] in names:
                raise Refusal(f"a linked worktree inside it was moved to {_shown_name('/'.join(parts))}; run "
                              "`git worktree repair` with that folder in it")


def _linked_worktrees(workspace: Path, metadata: Path, top: bool, ends: float) -> list[_Checkout]:
    """The worktrees that a repository in the workspace lists. Git records where one is as an absolute path: the
    sandbox's, or the host's. One that isn't there any more is gone, unless another folder has it (GitError)."""
    root, found = _resolve(workspace), []
    base = metadata.relative_to(root).parts
    for name in _folder_names(metadata / "worktrees"):
        git_dir = metadata / "worktrees" / name
        pointer = _on_the_host((read_state_file(git_dir, "gitdir") or b"").decode("utf-8", "replace").strip(), root)
        path = Path(os.path.normpath(root.joinpath(*base, "worktrees", name, pointer)))
        parts: tuple[str, ...] = ()
        if not pointer or _lexically_within(path, root):        # otherwise it is elsewhere
            *parents, last = _pointer_parts(pointer, (*base, "worktrees", name), root, "worktree") or ("",)
            if not parents or last != ".git":
                raise Refusal("a linked worktree inside it is recorded at a place that can't be one")
            parts = tuple(parents)
        gone = not parts or not _is_there(root.joinpath(*parts))
        found.append(_Checkout(root if gone else root.joinpath(*parts), "", (git_dir, metadata), top, gone))
    if missing := {place.linked[0].name for place in found if place.gone and place.linked}:
        _refuse_moved_worktrees(root, missing, ends)
    return found


@contextmanager
def _reads_of_a_worktree(workspace: Path, place: _Checkout):
    """`shared_reads` for a linked worktree, which has a HEAD and an index of its own.

    Git goes to the folder by its name. So it is held meanwhile, and has to be the same one afterwards (GitError)."""
    assert place.linked is not None
    git_dir, metadata = place.linked
    with shared_reads(), _StateDir.open(_resolve(workspace)) as root:
        parts = place.repo.relative_to(root.path).parts
        with _open_parts(root, parts, "worktree") as held:
            if not place.gone and not _leads_to(held, git_dir, root):
                raise Refusal("a linked worktree inside it has another .git than its own")
            with isolated_git_dir(place.repo, _isolate_env(), within=workspace, read_only=True,
                                  resolved=(git_dir, metadata, place.repo)) as (flags, env, tmp):
                own = read_state_file(git_dir, "HEAD") or b""      # the copied one is the repository's
                head_names(own)
                (tmp / "HEAD").write_bytes(own)
                shared = _SHARED_READS.get()
                assert shared is not None
                shared.linked[place.repo] = flags, env
                yield
            with _open_parts(root, parts, "worktree") as now:
                if held.fd is not None and now.fd is not None and \
                        not os.path.samestat(os.fstat(held.fd), os.fstat(now.fd)):      # Windows' handles hold it
                    raise Refusal("a linked worktree inside it was replaced meanwhile")


def _told(repo: Path, within: Path | None, ends: float, *args: str, input_: str | None = None) -> str:
    """What git answers before the time `ends`. A message counts as a failure (GitError): a broken ref or a folder that
    git can't open is only a warning to it."""
    left = ends - time.monotonic()
    if left <= 0:
        raise Refusal("it ran into the time limit")
    told = git(repo, *args, timeout=left, check=False, within=within, lossless=True, read_only=True, input_=input_)
    if told.code != 0 or told.err.strip():
        raise GitError(f"git {args[0]}: {ending(told.err, most=300) or f'exit code {told.code}'}",
                       shown=_known_failure(told))
    return told.out


def _pointers(repo: Path, within: Path | None, ends: float, commit: str, paths: set[str]) -> dict[str, str]:
    """The commits that `commit`, which a remote has, records for the repositories at `paths`."""
    listed = _told(repo, within, ends, "ls-tree", "-z", commit, "--", *sorted(paths)).split("\0")
    entries = [entry.partition("\t")[::2] for entry in listed if entry.startswith(f"{GITLINK:o} ")]
    return {path: entry.split()[2] for entry, path in entries}


_CLONED = re.compile(rb"0+ ([0-9a-f]{40,64}) [^\n]*\tclone: from ")


def _from_a_remote(repo: Path, within: Path | None, ends: float, metadata: Path, recorded: str) -> list[str]:
    """The commits that a repository inside the workspace shows to come from a remote, though no branch of `origin` has
    to name them, as at a release's tag: what the outer repository `recorded`, where a shallow history ends (git makes
    no such commit itself) and what it was cloned at (the first entry of the reflog)."""
    commits = [recorded] if recorded else []
    commits += (read_state_file(metadata, "shallow") or b"").decode("ascii", "replace").split()
    cloned = None
    if _is_folder(metadata / "logs"):
        with _StateDir.open(metadata / "logs") as logs:
            if logs.kind("HEAD") != _MISSING:
                cloned = _CLONED.match(logs.read_bytes("HEAD", most=_BLOCK))
    commits += [cloned.group(1).decode()] if cloned else []
    if not all(_COMMIT_ID.fullmatch(commit) for commit in commits):
        raise Refusal("refusing git state that holds no commit id")
    if not commits:
        return []
    # Only those that it still has: git takes no other in a question. Through stdin: a command line may be too short.
    return _told(repo, within, ends, "rev-list", "--no-walk", "--ignore-missing", "--stdin",
                 input_="\n".join(commits) + "\n").split()


@dataclass(frozen=True)
class _Parked:
    commits: list[str]          # that have to be there
    named: list[str]            # that may be gone by now, or be no commits
    unfinished: bool


# What git keeps of a command that isn't finished: todo lists, patches, notes, and what a bisect began at and has found.
_UNFINISHED = ("rebase-merge", "rebase-apply", "sequencer", "NOTES_MERGE_WORKTREE", "BISECT_START", "BISECT_LOG")
_PSEUDO_REF = re.compile(r"[A-Z][A-Z_]*")
# What else git has in the git dir of a linked worktree: what is read elsewhere (its HEAD, index, refs, reflogs and
# submodules), settings, messages, notes for git itself, and AUTO_MERGE, a tree that git made from two commits.
_OF_A_WORKTREE = frozenset((
    "HEAD", "index", "refs", "logs", "modules", "commondir", "gitdir", "locked", "config.worktree", "info",
    "AUTO_MERGE", "MERGE_MSG", "MERGE_MODE", "MERGE_RR", "SQUASH_MSG", "COMMIT_EDITMSG", "TAG_EDITMSG",
    "BISECT_NAMES", "BISECT_TERMS", "BISECT_ANCESTORS_OK", "BISECT_FIRST_PARENT", "BISECT_RUN"))


class _Texts:
    """Reads files of git dirs into memory, so many bytes and names together."""

    def __init__(self) -> None:
        self.left, self.names = _STATE_TEXT, 0

    def count(self, names: int, size: int) -> None:
        self.names += names
        self.left -= size
        if self.names > _STATE_NAMES:
            raise StateLimit(f"its linked worktrees have more than {_STATE_NAMES} refs and logs of their own; remove those "
                             "that it doesn't need with `git worktree remove`")
        if self.left < 0:
            raise StateLimit(f"the refs and reflogs of its worktrees, and files such as FETCH_HEAD, take more than "
                             f"{_STATE_TEXT >> 20} MB; {_SHORTER}")

    def lines(self, folder: _StateDir, name: str) -> list[bytes]:
        data = folder.read_bytes(name, most=self.left + 1)
        self.count(0, len(data))
        if data.count(b"\n") > len(data) // 40 + 1:         # each has a commit id
            raise Refusal(f"{_shown_name(name)} has lines that git doesn't write; remove them")
        return [line for line in data.split(b"\n") if line]


_SHORTER = ("if nothing in them is needed, run `git reflog expire --expire=now HEAD` in the worktree, remove the worktree "
            "with `git worktree remove`, or delete the file")


def _add_named(named: set[str], commits: set[str]) -> None:
    """Add `commits` to the ones that are looked up, of which there can be only so many."""
    named |= commits
    if len(named) > _NAMED:
        raise StateLimit(f"the refs and reflogs of its worktrees, and files such as FETCH_HEAD, name more than {_NAMED} "
                         f"commits; {_SHORTER}")


def _parked_commits(metadata: Path, of_the_workspace: bool) -> _Parked:
    """What the git dir of a repository, and that of each of its linked worktrees, names outside of the refs that they
    share: where a worktree is without a branch, a worktree's own refs and reflogs, the uncommitted files that a paused
    rebase has put aside, and what files like MERGE_HEAD or ORIG_HEAD name. Of these every file counts whose name is in
    capitals, with each line that is a commit id, and FETCH_HEAD with what came from a folder: a server still has what
    came from there. Two in the workspace's own repository don't count: ORIG_HEAD, which a rewind of the harness
    writes, and REBASE_HEAD, which a finished rebase leaves behind.

    GitError for anything else in a worktree's git dir."""
    unfinished, left_behind = False, ("ORIG_HEAD", "REBASE_HEAD")
    commits: set[str] = set()
    named: set[str] = set()
    texts = _Texts()
    worktrees = [metadata / "worktrees" / name for name in _folder_names(metadata / "worktrees")]
    if len(worktrees) > WORK_REPOSITORIES:
        raise StateLimit(f"it has more than {WORK_REPOSITORIES} linked worktrees; remove those that it doesn't need with "
                         "`git worktree remove <folder>`, and run `git worktree prune` for those whose folder is gone")
    try:
        for folder in (metadata, *worktrees):
            linked = folder != metadata
            if linked:
                commits.add(head_names(read_state_file(folder, "HEAD") or b"")[0])
                # Where a symbolic one leads is a ref itself.
                _add_named(commits, {value.decode("ascii", "replace") for value in
                                     _RefState.read(folder, texts.count).refs.values() if _symbolic(value) is None})
            with _StateDir.open(folder) as git_dir:
                names = git_dir.names()
                for name in names:
                    if name in _UNFINISHED:
                        unfinished = True
                    elif name == "FETCH_HEAD":
                        _add_named(named, _fetched_from_a_folder(texts.lines(git_dir, name)))
                    elif name in _OF_A_WORKTREE or name in left_behind and of_the_workspace and not linked:
                        continue
                    elif _PSEUDO_REF.fullmatch(name):
                        lines = [line.decode("ascii", "replace") for line in texts.lines(git_dir, name)]
                        ids = {line for line in lines if _COMMIT_ID.fullmatch(line)}
                        if not ids and (linked or name.endswith("_HEAD")):
                            raise Refusal(f"refusing git state {_shown_name(name)} that holds no commit id")
                        _add_named(named, ids)
                    elif linked:
                        raise Refusal(f"refusing git state {_shown_name(name)} of a linked worktree")
                if linked and "logs" in names:
                    with git_dir.subdir("logs") as logs:
                        _add_logged_commits(logs, texts, named)
            for rebase in ("rebase-merge", "rebase-apply"):
                if rebase in names:
                    aside = read_state_file(folder / rebase, "autostash") or b""
                    commits.add(aside.decode("ascii", "replace").strip())
    except OSError as e:
        raise _os_error("could not read git state", e) from e
    commits.discard("")
    if not all(_COMMIT_ID.fullmatch(commit) for commit in commits):
        raise Refusal("refusing git state that holds no commit id")
    return _Parked(sorted(commits), sorted(named), unfinished)


# What git writes before the address: "branch 'main' of ", for a ref that isn't HEAD. A ref name holds no space.
_FETCHED_REF = re.compile(rb"(?:(?:branch|tag|remote-tracking branch) )?'[^ ]+' of ")
# The host in an address that git takes for one: `ssh://user@host:22/path`, or `user@host:path`. Both can have [::1].
_URL = re.compile(rb"(?:https?|ftps?|git|ssh|git\+ssh|ssh\+git)://([^/]+)")
_USER_AT_HOST = re.compile(rb"((?:[^/:\[]*@)?(?:\[[^/\]]+\]|[^/:\[]+)):(?!:)")


def _on_a_server(address: bytes) -> bool:
    """Whether `address` is on another computer. One that names this one, a drive (`C:/x`) or anything else isn't."""
    found = (_URL if b"://" in address else _USER_AT_HOST).match(address)
    if not found:
        return False
    host = found[1].decode("utf-8", "replace").rpartition("@")[2].lower()
    if host.startswith("["):
        host = host[1:].partition("]")[0]
    if host.count(":") == 1:
        host = host.partition(":")[0]
    host = host.rstrip(".")
    try:        # `inet_aton` knows each way to write one, such as 127.1
        ip = ipaddress.ip_address(host if ":" in host else socket.inet_aton(host))
    except (OSError, ValueError):
        return bool(re.fullmatch(r"[a-z0-9._-]{2,}", host)) and not re.fullmatch(
            r"(.+\.)?localhost|localhost\.localdomain|ip6-(localhost|loopback)", host)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not (ip.is_loopback or ip.is_unspecified)


def _fetched_from_a_folder(lines: list[bytes]) -> set[str]:
    """The commits in FETCH_HEAD that came from a repository on this computer, which may be gone. A line has a commit id,
    a note and `branch 'x' of <address>`, or the address alone."""
    found = set()
    for line in lines:
        commit, _, rest = line.partition(b"\t")
        address = rest.partition(b"\t")[2]
        if note := _FETCHED_REF.match(address):
            address = address[note.end():]
        if not _on_a_server(address):
            found.add(commit.decode("ascii", "replace"))
    if not all(_COMMIT_ID.fullmatch(commit) for commit in found):
        raise Refusal("refusing git state FETCH_HEAD that holds no commit id")
    return found


def _add_logged_commits(logs: _StateDir, texts: _Texts, found: set[str], depth: int = 0) -> None:
    """Add the commits that the reflogs in a folder name. A line begins with the commit before and the one after."""
    if depth > _STATE_DEPTH:
        raise _too_deep()
    names = logs.names()
    texts.count(len(names), 0)
    for name in names:
        if logs.kind(name) == _DIR:
            with logs.subdir(name) as below:
                _add_logged_commits(below, texts, found, depth + 1)
            continue
        commits = set()
        for line in texts.lines(logs, name):
            ids = [word.decode("ascii", "replace") for word in line.split(b" ", 2)[:2]]
            if len(ids) != 2 or not all(_COMMIT_ID.fullmatch(commit) for commit in ids):
                raise Refusal("refusing a reflog that can't be read")
            commits |= {commit for commit in ids if commit.strip("0")}
        _add_named(found, commits)


def _folder_names(folder: Path) -> list[str]:
    """The folders in a folder of a git dir, none when it doesn't exist. A link in its place is refused (GitError)."""
    if not _is_there(folder):
        return []
    if not _is_folder(folder):
        raise Refusal(f"{named(f'.git/{folder.name}')} is not a folder")
    try:
        with os.scandir(folder) as entries:
            names = [entry.name if entry.is_dir(follow_symlinks=False) else "" for entry in
                     itertools.islice(entries, _FOLDER_ENTRIES + 1)]
    except OSError as e:
        raise _os_error(f"could not look into {named(f'.git/{folder.name}')}", e) from e
    if len(names) > _FOLDER_ENTRIES:
        raise StateLimit(f"the workspace's git folder has more than {_FOLDER_ENTRIES} entries in {named(folder.name)}; "
                         "remove those that it doesn't need")
    return sorted(filter(None, names))


def _holds_entries(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            return next(entries, None) is not None
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        raise _os_error("could not look at a place inside it", e) from e


def _submodule_repositories(metadata: Path) -> set[Path]:
    """The git dirs that a repository keeps for its submodules, checked out or not. A name can have several parts."""
    found, waiting, steps = set(), [metadata / "modules"], 0
    while waiting:
        folder, steps = waiting.pop(), steps + 1
        if steps > 10 * WORK_REPOSITORIES:
            raise Refusal("too many folders of submodules")
        if _is_there(folder / "HEAD"):
            found.add(folder)
            waiting.append(folder / "modules")
        else:
            waiting += [folder / name for name in _folder_names(folder)]
    return found


def _anybody() -> None:
    """The `may` of a step that nobody's access decides."""


def saved_head(events: list[dict]) -> str:
    """The start (12 characters) of the commit that a session's branch was last saved at, by a run's end or a review
    (one that failed after it, too), from the Server's record of the session. '' when it holds none."""
    for event in reversed(events):
        if event["type"] in ("branch_saved", "review", "error") and event["data"].get("saved"):
            return event["data"]["saved"]
        if event["type"] in ("branch_saved", "review"):     # a review's head is what it saved; an old runner names no other
            return event["data"].get("head") or ""
    return ""


def _saved_tip(src: Path, ref: str) -> str:
    """The commit that branch `ref` is at in the source repository, '' when there is no such branch."""
    listed = git(src, "for-each-ref", "--format=%(refname) %(objectname)", ref, check=False, trusted=True)
    if listed.code != 0:
        log.warning("could not read a saved branch: %r", ending(listed.text, most=500))
        raise Refusal("git could not read the saved branch in the project's repository")
    return dict(line.split() for line in listed.out.splitlines()).get(ref, "")


def publish_local(project: Project, workspace: Path, branch: str, source_ref: str | None = None, *,
                  last_saved: str = "", ahead_stays: bool = False, may: Callable[[], None] = _anybody) -> str:
    """Copy the session branch into a local source repository and return the commit that it is at there. No-op for URL
    projects ('').

    A branch saved there before is replaced only by one that contains it, or by one that was rewritten (a rewind, an
    amended commit) and shares a commit with it, when the saved one is still at `last_saved`: the start of the commit
    that the session saved last, from the Server's own record. Otherwise somebody added to it there: GitError. With
    `ahead_stays`, a saved branch that contains this one stays as it is. `may` is as for `merge`.

    Push from the isolated workspace into the trusted source so receive-pack (and its hooks) run in the source,
    not upload-pack inside the agent-writable clone.
    """
    src = source_path(project)
    if src is None:
        return ""
    with hold_repository(src, REPOSITORY_WAIT):
        may()
        return _publish_local(src, workspace, branch, source_ref, last_saved, ahead_stays)


def _publish_local(src: Path, workspace: Path, branch: str, source_ref: str | None, last_saved: str,
                   ahead_stays: bool) -> str:
    if not (workspace / ".git").exists():
        if source_ref is not None:  # the scanned commit is what must be published, and it can't be
            raise Refusal("the workspace is not a git repository; nothing to publish")
        return ""
    ref = f"refs/heads/{branch}"
    commit = git(workspace, "rev-parse", "--verify", f"{source_ref or ref}^{{commit}}", read_only=True).out.strip()
    lease: tuple[str, ...] = ()
    saved = _saved_tip(src, ref)
    if saved == commit:
        return saved
    if saved:
        with shared_reads():
            contained = yes_or_no(workspace, "merge-base", "--is-ancestor", saved, commit)
            if contained is False and ahead_stays and yes_or_no(workspace, "merge-base", "--is-ancestor", commit, saved):
                return saved
            if contained is False and last_saved and saved.startswith(last_saved) and \
                    yes_or_no(workspace, "merge-base", saved, commit):
                lease = (f"--force-with-lease={ref}:{saved}",)      # git refuses it when the branch moves meanwhile
        if not contained and not lease:
            raise Refusal(f"the saved branch {branch} in the project's repository has commits that this session's "
                           f"branch doesn't have, so it was not replaced. Ask the agent to merge origin/{branch} into "
                           "its branch (with --allow-unrelated-histories if git asks for it); then it can be saved. "
                           "Merging also brings back what those commits hold: if something was removed on purpose, a "
                           "secret say, don't merge, and ask the person who runs the server to delete the saved branch")
    git(workspace, "push", "--quiet", "--no-verify", *lease, str(src), f"{commit}:{ref}")
    return commit


def push(project: Project, workspace: Path, branch: str, source_ref: str | None = None) -> str:
    """Push the session branch to the URL source, with the daemon's (the user's) git credentials.

    Pushes to `project.repo`, not the workspace's `origin` URL, which the agent can rewrite.
    """
    if not is_url(project.repo):
        raise Refusal("push is for URL projects; local projects already have the branch", 400)
    commit = git(workspace, "rev-parse", "--verify", f"{source_ref or f'refs/heads/{branch}'}^{{commit}}",
                 read_only=True).out.strip()
    result = git(workspace, "push", "--quiet", "--no-verify", "--", project.repo,
                 f"{commit}:refs/heads/{branch}", timeout=300, check=False)
    if result.code != 0:
        raise GitError(f"push failed: {ending(result.text, project.repo)}", shown=_known_failure(result))
    # A push by URL updates no tracking ref; record it so cleanup and the secret scan see what was published.
    git(workspace, "update-ref", "--no-deref", f"{_RECORDS}{branch}", commit)
    return f"pushed {branch} to {without_login(project.repo, project.repo)}"


def _delete_branch(src: Path, branch: str) -> None:
    if git(src, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False, trusted=True).code == 0:
        git(src, "branch", "-q", "-D", branch, trusted=True)


def merge(project: Project, workspace: Path, sid: str, branch: str, base_branch: str, title: str,
          source_ref: str | None = None, last_saved: str = "", *, start: str = "",
          may: Callable[[], None] = _anybody) -> dict:
    """Squash-merge the session branch into the base branch of a local source repository.

    The commit is made beside the repository's checkout and its index, and the base then goes forward to it in one step
    (`_land`). A checked-out source needs to be on the base branch with nothing staged; unrelated unstaged edits are fine,
    and git refuses if the merge would touch them. "Merged" is said, and the session branch deleted, only once git says
    that the base has the commit, so both hold without `hold_repository` too. The branch stays as well while the base
    lacks some of what the session did since its `start`, the commit that it began at, or when that isn't known.

    `may` raises when the merge is no longer allowed. It is asked once the repository is free, so after any wait for it.

    The repository's `post-commit` hook runs last, once the lock is free: it holds up no other merge, and the base may
    have gone on by then.
    """
    src = source_path(project)
    if src is None:
        raise Refusal("merging is for local projects; push the branch and open a pull request instead", 400)
    # A runner has already snapshotted and checked its scanned head; publish that immutable commit.
    if source_ref is None:
        snapshot(workspace, f"Work in progress from session {sid}")
    with hold_repository(src, REPOSITORY_WAIT):
        may()
        saved = publish_local(project, workspace, branch, source_ref, last_saved=last_saved)
        try:
            answer, made = _merge_saved(src, sid, branch, base_branch, title, saved, start)
        except GitError as e:
            e.saved = saved
            raise
    if made:
        try:
            git(src, "hook", "run", "--ignore-missing", "post-commit", check=False, trusted=True)   # as `git commit` does
        except subprocess.TimeoutExpired:
            log.warning("a post-commit hook took too long; %s is merged", branch)
    return answer


_MERGE_TRIES = 3    # when the base gets another commit while the merge is made


def _merge_saved(src: Path, sid: str, branch: str, base_branch: str, title: str, tip: str,
                 start: str) -> tuple[dict, bool]:
    """`merge` once the session branch is in the source repository, at commit `tip`: the answer, and whether it made a
    commit. The session branch is deleted only when the base has just got its work, contains `tip`, or has an earlier merge
    of exactly this work to which this one adds nothing. In each case the base also has to have what the session did
    before that (`_lacks`)."""
    if not tip:
        raise Refusal("the commit that the session's branch was saved at is not known, so nothing was merged")
    base_ref = _base_ref(src, base_branch)
    for _ in range(_MERGE_TRIES):
        base = git(src, "rev-parse", "--verify", "-q", f"{base_ref}^{{commit}}", check=False, trusted=True).out.strip()
        listed = git(src, "log", "--reverse", "--format=- %s", f"{base}..{tip}", check=False, trusted=True)
        if not base or listed.code != 0:    # git's text names a path of the host, and whoever asked for the merge reads the error
            log.warning("could not compare %s with its base: %r", branch, ending(listed.text, most=500))
            raise Refusal(f"git could not compare {branch} with {base_branch} in the project's repository")
        subjects = listed.out.strip()
        if not subjects:
            return {"merged": False, "message": "nothing to merge: the branch has no commits beyond the base"
                                                + _delete_merged(src, sid, branch, tip, base_branch, base, start)}, False
        message = f"{title}\n\nSquash-merged from {branch} (agent-harness session {sid}).\n\n{subjects}\n"
        bare = _is_bare(src)
        if not bare:
            _refuse_unless_ready(src, base_ref)
        tree, conflicted = _squashed_tree(src, base, tip, _short(base_ref) if bare else "")
        if not tree:
            own = _own_merge(src, sid, base, tip)       # git can't tell whether that work is still on the base
            raise Refusal("merge conflicts" + (f" in {several([named(path) for path in conflicted])}" if conflicted else "")
                          + ". Ask the agent to merge origin/<base> into its branch and resolve them, then retry."
                          + (f" This work was merged before as {own[:10]}, and {base_branch} has changed since" if own else ""))
        if tree == git(src, "rev-parse", f"{base}^{{tree}}", trusted=True).out.strip():
            own = _own_merge(src, sid, base, tip)
            if own and _is_all_there(src, sid, base, tip, start):
                return {"merged": True, "commit": own, "message": (
                    f"nothing new to merge: already squash-merged into {base_branch} as {own[:10]}")
                    + _delete_merged(src, sid, branch, tip, base_branch, base, start)}, False
            return {"merged": False, "message": (
                f"nothing was added to {base_branch}, and the branch {branch} stays: merging it changes nothing there. "
                f"What the session took back after a merge, or what was reverted on {base_branch}, is not carried over")}, False
        commit = _squash_commit(src, base, tree, message)
        result = _land(src, base_ref, base, commit, bare)
        if git(src, "merge-base", "--is-ancestor", commit, base_ref, check=False, trusted=True).code == 0:
            return {"merged": True, "commit": commit, "message": f"squash-merged into {base_branch} as {commit[:10]}"
                                    + _delete_merged(src, sid, branch, tip, base_branch, commit, start)}, True
        if git(src, "rev-parse", "--verify", "-q", base_ref, check=False, trusted=True).out.strip() == base:
            break
    if result.code != 0:
        in_the_way = [named(path) for path in _in_the_way(result.err)]
        raise GitError(f"merge refused: {ending(result.text)}", shown=(
            f"files in the project's repository that are not committed are in the way: {several(in_the_way)}. Commit them "
            "there or move them away, then try again" if in_the_way else
            _known_failure(result) if bare else
            f"{_known_failure(result).removesuffix('.')}. If git stopped half way, files of this session can be left in the "
            "folder of the project's repository; `git status` there shows them"))
    raise Refusal(f"{base_branch} did not take the changes, so nothing was merged and the session's branch stays. Look at "
                  "the project's repository, then try again")


_WAY_HEADING = re.compile(r"error: .*(files would be (overwritten|removed) by|directories would lose untracked files)")


_WAY_END = ("Please ", "Aborting", "error: ", "fatal: ", "warning: ", "hint: ")     # what git writes after such a list


def _in_the_way(said: str) -> list[str]:
    """The files that a merge would have changed: git lists them below a line of its own, before it changes anything.
    What a hook or a filter writes is no list of git's. A name can hold line breaks, which git writes as they are."""
    paths, listing = [], False
    for line in said.split("\n"):
        if listing and line.startswith("\t"):
            paths.append(line[1:])
        elif listing and paths and not line.startswith(_WAY_END):
            paths[-1] += f"\n{line}"
        else:
            listing = _WAY_HEADING.match(line) is not None
    return [path.rstrip("\n") for path in paths]


def _base_ref(src: Path, base_branch: str) -> str:
    """The full name of the base branch. A session has it as git shortened it, which is `heads/main` when there is a tag
    `main`, or as it was before there was one."""
    if base_branch == "HEAD":       # the source was detached
        return base_branch
    for ref in (f"refs/heads/{base_branch}", f"refs/{base_branch}"):
        if ref.startswith("refs/heads/") and _saved_tip(src, ref):
            return ref
    return f"refs/heads/{base_branch}"


def _short(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def _refuse_unless_ready(src: Path, base_ref: str) -> None:
    ref = git(src, "symbolic-ref", "-q", "HEAD", check=False, trusted=True).out.strip() or "HEAD"
    current, base_branch = _short(ref), _short(base_ref)
    if ref != base_ref:
        raise GitError(f"{src} is on branch {current}, not {base_branch}; switch it back to merge",
                       shown=f"the project's repository is on branch {named(current)}, not {base_branch}; switch it back "
                             "to merge")
    if git(src, "diff", "--cached", "--quiet", "--ignore-submodules=none", check=False, trusted=True).code != 0:
        # Not only a person's: git leaves a file out, or keeps its old content there, when two programs moved files at once.
        raise GitError(f"{src} has staged changes; commit or unstage them first",
                       shown="the project's repository has staged changes; commit or unstage them there first. "
                             "`git diff --cached` shows what a commit would change. For a file that nobody meant to change, "
                             "`git reset -- <file>` unstages it and leaves the one in the folder as it is")


def _squashed_tree(src: Path, base: str, tip: str, bare_branch: str) -> tuple[str, list[str]]:
    """The tree of `base` with the changes of `tip` merged in, or '' and the paths that conflict, none when git names
    none. Nothing in the checkout or its index changes.

    A bare source (`bare_branch` is its base branch) is merged in a temporary worktree, since only files that are checked
    out give a merge its `.gitattributes`; so is any other with a git before 2.38."""
    if not bare_branch:
        result = git(src, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", base, tip, check=False,
                     trusted=True)
        if result.code in (0, 1):
            tree, *paths = result.out.rstrip("\0").split("\0")
            return ("" if result.code else tree), paths
        if result.code != 129:      # git's answer to an option it doesn't know
            raise GitError(f"merge refused: {ending(result.text)}", shown=_known_failure(result))
    tmp = Path(tempfile.mkdtemp(prefix="harness-merge-", dir=_temp_dir()))
    worktree = tmp / "wt"
    try:
        # On the branch, git refuses when it is checked out elsewhere. A checkout has it, so there it is the commit.
        git(src, "worktree", "add", "-q", *([str(worktree), bare_branch] if bare_branch else
                                            ["--detach", str(worktree), base]), trusted=True)
        if head(worktree, trusted=True) != base:
            raise Refusal(f"{bare_branch} got another commit during the merge, so nothing was merged. Try again")
        result = git(worktree, "merge", "--squash", tip, check=False, trusted=True)
        listed = git(worktree, "diff", "--name-only", "-z", "--diff-filter=U", check=False, trusted=True).out
        conflicted = [path for path in listed.split("\0") if path]
        if result.code != 0 and not conflicted:
            raise GitError(f"merge refused: {ending(result.text)}", shown=_known_failure(result))
        return "" if conflicted else git(worktree, "write-tree", trusted=True).out.strip(), conflicted
    finally:
        git(src, "worktree", "remove", "--force", str(worktree), check=False, trusted=True)
        git(src, "worktree", "prune", check=False, trusted=True)
        shutil.rmtree(tmp, ignore_errors=True)


def _squash_commit(src: Path, parent: str, tree: str, message: str) -> str:
    """A commit that is on no branch yet, signed when the repository's commits are."""
    signed = git(src, "config", "--type=bool", "commit.gpgsign", check=False, trusted=True).out.strip() == "true"
    text = git(src, "stripspace", input_=message, trusted=True).out
    result = git(src, "commit-tree", *(["-S"] if signed else []), "-p", parent, tree, check=False, input_=text, trusted=True)
    if result.code != 0:
        raise GitError(f"commit failed: {ending(result.text)}", shown=_known_failure(result))
    return result.out.strip()


def _land(src: Path, base_ref: str, base: str, commit: str, bare: bool) -> GitResult:
    """Move the base branch from `base` to `commit`. In a checkout git moves the files with it, keeps what else is staged
    or edited there, and refuses when a changed or ignored file is in the way or the branch has gone on."""
    if bare:
        return git(src, "update-ref", "-m", "merge: squash", base_ref, commit, base, check=False, trusted=True)
    result = git(src, "merge", "--ff-only", "--no-squash", "--no-overwrite-ignore", "--no-autostash", "-q", commit,
                 check=False, trusted=True)
    if result.code != 0 and git(src, "diff", "--cached", "--quiet", "--ignore-submodules=none", base, check=False,
                                trusted=True).code != 0:
        # Git moves the files and the index before the branch. When it could do only the first, take back these files and
        # no others: to what the branch has now, since another program may have moved it, or else to what it had. Git does
        # neither when a file it would change is not as the merge left it.
        for now in (head(src, trusted=True), base):
            if git(src, "read-tree", "-m", "-u", commit, now, check=False, trusted=True).code == 0:
                break
    return result


def _own_merge(src: Path, sid: str, base: str, tip: str) -> str:
    """The commit on the base that an earlier merge of exactly this work made, or ''."""
    listed = git(src, "log", "--fixed-strings", f"--grep=(agent-harness session {sid}).", "--format=%H", f"{tip}..{base}",
                 check=False, trusted=True).out.split()
    for commit in listed:
        made = git(src, "rev-parse", f"{commit}^{{tree}}", trusted=True).out.strip()
        again = git(src, "merge-tree", "--write-tree", "--no-messages", f"{commit}^", tip, check=False, trusted=True)
        if again.code == 0 and again.out.strip() == made:
            return commit
    return ""


def _names(src: Path, *args: str) -> set[str] | None:
    """The paths that a `git diff` or `git log` of the project's repository names, None when git can't say."""
    said = git(src, *args, "--name-only", "--no-renames", "--ignore-submodules=none", "-z", check=False, trusted=True)
    return set(said.out.split("\0")) - {""} if said.code == 0 else None


def _is_all_there(src: Path, sid: str, base: str, tip: str, start: str) -> bool:
    """Whether the base has every path that the session changed since its `start` as `tip` has it: also one that it took
    back after a merge, and one of a merge that was reverted."""
    if not start:
        return False
    changed = _names(src, "log", "--no-show-signature", "--format=", "-c", tip, f"^{start}", f"^{base}")
    merged = _names(src, "log", "--no-show-signature", "--format=", "-c", "--fixed-strings",
                    f"--grep=(agent-harness session {sid}).", base, f"^{start}")
    differs = _names(src, "diff", base, tip)
    if changed is None or merged is None or differs is None:
        return False
    return differs.isdisjoint(changed | merged)


def _lacks(src: Path, base: str, tip: str, start: str) -> list[str] | None:
    """The paths where the commit `base` lacks something of what the branch did from `start` to `tip`, None when git can't
    say. A merge adds only what came after the last commit that both have, so what was reverted on the base after the
    session took it in isn't there. What others changed beside it doesn't count."""
    first = git(src, "rev-parse", "--verify", "-q", f"{start}^{{commit}}", check=False, trusted=True).out.strip()
    if not start or not first:
        return None
    if git(src, "merge-base", "--all", base, tip, check=False, trusted=True).out.split() == [first]:
        return []
    # Merged once more as if both had parted at the start: that changes nothing when all of it is there.
    ours, theirs = (git(src, "commit-tree", "-p", first, "-m", "compare", f"{commit}^{{tree}}", trusted=True).out.strip()
                    for commit in (base, tip))
    tree, conflicted = _squashed_tree(src, ours, theirs, "")
    if not tree:
        return conflicted or None
    names = _names(src, "diff", base, tree)
    return None if names is None else sorted(names)


def _changes_again(src: Path, commit: str, onto: str) -> set[str]:
    """The paths of the squash commit `commit` that change in `onto` when it is merged there once more: where its work
    isn't as it was. Empty with a git before 2.38, and when git can't say."""
    parted = git(src, "commit-tree", "-p", f"{commit}^", "-m", "compare", f"{onto}^{{tree}}", trusted=True).out.strip()
    again = git(src, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", parted, commit, check=False,
                trusted=True)
    if again.code not in (0, 1):
        return set()
    tree, *conflicted = again.out.rstrip("\0").split("\0")      # with a conflict there is a tree too, of all the rest
    its = _names(src, "diff", f"{commit}^", commit) or set()        # git can take another file for a renamed one
    return its & {*conflicted, *(_names(src, "diff", onto, tree) or ())}


def _taken_out(src: Path, sid: str, base: str, tip: str) -> set[str]:
    """The paths where the base lost what an earlier merge of the session did there, and `tip` has it still. `_lacks`
    doesn't see it when that merge had put something back to how it was at the session's start."""
    earlier = git(src, "log", "--no-show-signature", "--no-merges", "--fixed-strings", "--format=%H",
                  f"--grep=(agent-harness session {sid}).", base, check=False, trusted=True).out.split()
    return {path for commit in earlier for path in _changes_again(src, commit, base) - _changes_again(src, commit, tip)}


def _delete_merged(src: Path, sid: str, branch: str, tip: str, base_branch: str, base: str, start: str) -> str:
    """Delete a session branch whose work is on the base, at its commit `base`, unless some of the work since `start` isn't
    there, or the branch isn't at `tip` any more or is checked out somewhere. Returns what to add to the answer when it
    stays: the merge itself is done."""
    ref = f"refs/heads/{branch}"
    try:
        lacks = _lacks(src, base, tip, start)
        if lacks is not None:
            lacks = sorted({*lacks, *_taken_out(src, sid, base, tip)})
    except (GitError, subprocess.TimeoutExpired, OSError):
        log.warning("could not compare %s with its base after the merge", branch, exc_info=True)
        lacks = None
    if lacks != []:
        return (f". The branch {branch} stays: git can't tell whether {base_branch} has all that is in it"
                + (f"; look at {several([named(path) for path in lacks])}" if lacks else ""))
    used = git(src, "for-each-ref", "--format=%(worktreepath)", ref, check=False, trusted=True)
    if used.code == 0 and not used.out.strip() and \
            git(src, "update-ref", "-d", ref, tip, check=False, trusted=True).code == 0:
        return ""
    if git(src, "show-ref", "--verify", "-q", ref, check=False, trusted=True).code == 1:
        return ""       # somebody else deleted it
    return f". The branch {branch} was not deleted: it has changed or is in use"


def discard(project: Project, branch: str, *, may: Callable[[], None] = _anybody) -> None:
    """Delete the session branch from a local source. The workspace is removed by the caller. `may` is as for `merge`."""
    src = source_path(project)
    if src is not None and src.is_dir():
        with hold_repository(src):      # an erase must not give up: nothing would delete the branch later
            may()
            _delete_branch(src, branch)
