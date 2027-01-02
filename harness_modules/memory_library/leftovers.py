"""How the module tells what a step of its own left in the clone, when it was cut off, from the work of somebody else.
Nothing here runs git. Docs: docs/modules.md, "Memory library clone health"."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("harness.memory_library")

ENV = "AGENT_HARNESS_MEMORY_LIBRARY"   # set for every git the module starts, so one that outlives its Server is known
MARK = "agent-harness-memory-library.json"   # in .git while a step runs: one that is there before a step was cut off
# In .git while a step runs: the repository a commit is made in, the index the folder is moved with, and the files of
# the commit it is moved to.
SAVE, INDEX, NEW = "agent-harness-save", "agent-harness-index", "agent-harness-new"
LIST = "agent-harness-list"             # in .git: a long answer of git
COPY = ".agent-harness-copy"            # in the library's folder while it is copied for the first time
OLD = "agent-harness-cut-off"           # in .git, with a time behind it: the .git of a first copy that was cut off
NO_BRANCH = "ref: refs/heads/.invalid"  # git's HEAD until a clone knows the remote's branch; no branch can be named so
# The lock files that the module's own commands make, and a killed one leaves. Never the index lock: they use an index of
# their own.
OWN_LOCKS = re.compile(r"(HEAD|ORIG_HEAD|packed-refs|shallow)\.lock|(refs|reftable)/.+")
_MINE = b"held by agent-harness, memory library\n"   # what git's index.lock holds while it is the module's
_COMMIT = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})?")


def text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except (FileNotFoundError, NotADirectoryError):
        return ""


def hold_folder(root: Path) -> Callable[[], None]:
    """Keep the library's folder for this process until the answer is called, or the process ends. BlockingIOError while
    another process has it. Does nothing where the system has no such lock."""
    if sys.platform == "win32":
        import msvcrt
        fd = os.open(root.resolve().parent / f".{root.name}.agent-harness.lock", os.O_RDWR | os.O_CREAT)

        def lock():
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fd = os.open(root, os.O_RDONLY)

        def lock():
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        lock()
    except (BlockingIOError, PermissionError):  # Windows says the second
        os.close(fd)
        raise BlockingIOError from None
    except OSError as e:
        log.warning("the memory library's folder can't be kept from other processes: %s", e.strerror)
    return lambda: os.close(fd)


# ------------------------------------------------------------------------------------------------------------- the mark

def write_mark(gitdir: Path, locks: list[str], move: list | None = None) -> None:
    """`locks`: git's lock files that were there before the step. `move`: the commit the folder is at ('': none), the one
    it is brought to, and whether commits of the module's own are dropped with that."""
    (gitdir / MARK).write_text(json.dumps({"locks": locks, "move": move}), encoding="utf-8")


def read_mark(gitdir: Path) -> dict | None:
    """The mark of a step that was cut off; None without one. One that can't be read accounts for nothing."""
    try:
        mark = json.loads((gitdir / MARK).read_text(encoding="utf-8"))
        move = mark["move"]
        if isinstance(mark["locks"], list) and (move is None or len(move) == 3 and all(
                isinstance(commit, str) and _COMMIT.fullmatch(commit) for commit in move[:2]) and move[1]):
            return mark
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    log.warning("the memory library's mark of an unfinished step can't be read, so it accounts for nothing")
    return None


# ------------------------------------------------------------------------------------------------------- git's lock files

def lock_files(gitdir: Path) -> dict[str, tuple[int, int]]:
    """This user's lock files of git in the folder `git`, by name, with what tells each from a later one of that name.
    Not those of the module."""
    found = {}
    for top, deep in ((gitdir, False), (gitdir / "refs", True), (gitdir / "reftable", False)):
        for folder, folders, names in os.walk(top):  # goes into no linked folder
            if not deep:
                folders.clear()
            for name in names:
                path = Path(folder) / name
                if not name.endswith(".lock") or folder == str(top) and name.startswith("agent-harness"):
                    continue
                with contextlib.suppress(OSError):
                    st = os.lstat(path)
                    if stat.S_ISREG(st.st_mode) and (not hasattr(os, "geteuid") or st.st_uid == os.geteuid()):
                        found[path.relative_to(gitdir).as_posix()] = st.st_ino, st.st_mtime_ns
    return found


def index_is_mine(gitdir: Path) -> bool:
    try:
        return (gitdir / "index.lock").read_bytes() == _MINE
    except OSError:
        return False


def take_index(gitdir: Path) -> bool:
    """Take git's own lock of the index, which holds the module's words from its first moment. False when it is taken."""
    lock, new = gitdir / "index.lock", gitdir / f"{INDEX}.mine"
    new.write_bytes(_MINE)
    try:
        os.link(new, lock)
    except FileExistsError:
        return False
    except OSError:  # a file system without hard links
        try:
            with open(lock, "xb") as f:
                f.write(_MINE)
        except FileExistsError:
            return False
    finally:
        new.unlink()
    return True


def git_at_work(root: Path) -> list[bool]:
    """One entry for each git of this user that works in the library's folder: whether this module started it. One that
    can't be looked into counts as one that does. A git in another container or on another computer is not seen."""
    import psutil
    root, pids = root.resolve(), psutil.pids()
    found = [] if os.getpid() in pids else [False]  # not even this process is in the list: it says nothing
    for pid in pids:
        try:
            process = psutil.Process(pid)
            if not re.match(r"git($|[-.])", process.name().lower()):
                continue
            if hasattr(process, "uids") and process.uids().effective != os.geteuid():
                continue
            words = process.cmdline()
            if {"fsmonitor--daemon", "credential-cache--daemon"} & set(words[1:3]):
                continue  # they stay, and hold no lock
            try:
                env = process.environ()
            except psutil.AccessDenied:
                env = {}
            names = [".", env.get("GIT_DIR", "."), env.get("GIT_WORK_TREE", "."), *(
                word.partition("=")[2] if word.startswith("--") else word for word in words[1:])]
            places = [Path(os.path.realpath(os.path.join(process.cwd(), name))) for name in names if "\0" not in name]
            if any(place == root or root in place.parents for place in places):
                found.append(ENV in env)
        except psutil.NoSuchProcess:  # also one that has ended and waits for its parent
            continue
        except (psutil.Error, OSError):
            found.append(False)
    return found


# ------------------------------------------------------------------------------------------------- a folder half way moved

def _content(path: Path) -> bytes | None:
    """A file's bytes, or where a link points; None when neither is there."""
    try:
        return os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None


def compare(path: Path, new: Path) -> str:
    """The file `path` beside the one that git was to write: `done`, `missing`, `part` (its start, and no more) or
    `other`."""
    have, want = _content(path), _content(new)
    if have == want and path.is_symlink() == new.is_symlink():
        return "done"
    if have is None:
        return "missing"
    return "part" if want is not None and not path.is_symlink() and want.startswith(have) else "other"


def take_part_away(path: Path, new: Path) -> bool:
    """Take away the file `path`, of which git wrote only the start of `new`. False when it isn't that (any more): then it
    stays."""
    aside = new.with_name(new.name + ".part")
    os.rename(path, aside)
    if compare(aside, new) == "part":
        return True
    # Somebody wrote it meanwhile: it goes back, or beside one that was written after it.
    os.rename(aside, path.with_name(path.name + ".kept") if os.path.lexists(path) else path)
    return False
