"""File tools shared by the tower daemon and the MacBook runner.

Stdlib only and Python 3.9 compatible: the runner copies this file to the Mac, whose stock Python is 3.9.
"""

from __future__ import annotations

import contextlib
from bisect import bisect_left
import difflib
import errno
import functools
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import unicodedata
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

_WINDOWS = sys.platform == "win32"
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # opening a FIFO for reading must not wait for a writer
_LINK_ERRNOS = {errno.ELOOP, errno.EMLINK}  # O_NOFOLLOW met a symlink (EMLINK on FreeBSD)
_DIR_FD = {os.open, os.stat, os.mkdir, os.rename, os.unlink} <= os.supports_dir_fd
_KEEP_MODE = os.name == "posix"  # Windows has only a read-only flag, which a replace can't go through anyway

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}
MAX_PUT_BYTES = 32 * 1024 * 1024  # binary files the daemon may send to a runner (ComfyUI PNGs are much smaller)
OUTPUT_CAP = 1_000_000  # characters of command output kept in the sandbox / Mac runner
TIME_OUT_NOTE = "[command timed out after "  # starts the last line of a command that the harness's own limit ended
CUT_MARK = "... [output cut] ..."
CAPTURE_CAPPED_NOTE = f"[capture capped at {OUTPUT_CAP} characters per stream]"


class ToolError(Exception):
    pass


# File search matches a pattern the model wrote. The longest pattern it takes, and how long it may spend matching in
# one call (harness/pattern_search.py, which the Server matches with, reads these too).
MAX_PATTERN_CHARS = 8192
FILE_SEARCH_SECONDS = 10.0


class SearchTimeLimit(ToolError):
    """A match ran past its time limit."""


def search_time_limit(seconds: float) -> SearchTimeLimit:
    return SearchTimeLimit(f"the pattern ran past its time limit ({seconds:g} seconds of matching); "
                           "use a simpler or more specific pattern")


def pattern_too_long() -> re.error:
    return re.error(f"the pattern is longer than {MAX_PATTERN_CHARS} characters; use a shorter pattern")


# The child process ProcessLineSearch runs: the pattern and the seconds of the time limit on the first line (re's
# meaning, or its text as written when re refuses it, as file search has always done), then one JSON list of lines
# per request, answered with the indexes of the lines re.search matches. Standard library only, and the Mac's own
# Python 3.9.
#
# The child bounds its own time as well as the parent's watcher does, so it ends even when the process that started
# it has gone: a SIGALRM timer, armed for each request at what is left of the limit and disarmed once it is answered,
# and a CPU time limit (SIGXCPU) for its whole life. Both end it by their default action, in the middle of a match
# too. Neither exists on Windows, where the Mac runner never runs; there the parent's watcher is the only bound.
_LINE_SEARCH_CHILD = """
import json, math, re, signal, sys, time
source, sink = sys.stdin.buffer, sys.stdout.buffer
def answer(value):
    sink.write(json.dumps(value).encode("ascii") + b"\\n")
    sink.flush()
pattern, left = json.loads(source.readline())
try:
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    timer = signal.setitimer
except (AttributeError, OSError, ValueError):
    timer = None
try:
    import resource
    signal.signal(signal.SIGXCPU, signal.SIG_DFL)
    cpu = math.ceil(left) + 1
    soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
    for limit in (soft, hard):  # never above a limit already in force
        if limit != resource.RLIM_INFINITY:
            cpu = min(cpu, limit)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, hard))
except (ImportError, AttributeError, OSError, ValueError):
    pass
def arm():
    if timer is not None:
        timer(signal.ITIMER_REAL, max(left, 0.001))
def disarm(started):
    global left
    if timer is not None:
        timer(signal.ITIMER_REAL, 0)
    left -= time.monotonic() - started
started = time.monotonic()
arm()
try:
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
except Exception as e:
    answer({"error": str(e) or type(e).__name__})
    sys.exit(0)
answer({"ready": True})
disarm(started)
for request in source:
    started = time.monotonic()
    arm()
    answer([i for i, line in enumerate(json.loads(request)) if rx.search(line)])
    disarm(started)
"""
# How the child ends when its own time limit stops it (_LINE_SEARCH_CHILD); not on Windows.
_CHILD_TIME_LIMIT_CODES = {-getattr(signal, name) for name in ("SIGALRM", "SIGXCPU") if hasattr(signal, name)}


class ProcessLineSearch:
    """File search's matcher where the time-limited engine is not installed (the Mac runner, on the Mac's own Python
    with the standard library alone): re, in a child process that is stopped once the search has spent
    FILE_SEARCH_SECONDS matching. The runner's own threads never run the match, so a slow pattern holds up nothing
    but its own search, which ends in the time limit error. Raises re.error for a pattern longer than
    MAX_PATTERN_CHARS (before anything compiles it) or one the child can't compile."""

    def __init__(self, pattern: str):
        if len(pattern) > MAX_PATTERN_CHARS:
            raise pattern_too_long()
        self.seconds = self.left = FILE_SEARCH_SECONDS
        self.lock = threading.Condition()
        self.stop_at: float | None = None  # while a request is out: when the child is stopped
        self.closed = False
        self.proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", _LINE_SEARCH_CHILD], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._watch, name="line-search-watch", daemon=True).start()
        try:
            ready = self._ask([pattern, self.left])
        except BaseException:
            self.close()
            raise
        if "error" in ready:
            self.close()
            raise re.error(ready["error"])

    def _watch(self) -> None:
        """Stop the child when a request runs past what is left of the time limit."""
        with self.lock:
            while not self.closed:
                if self.stop_at is None:
                    self.lock.wait()
                elif time.monotonic() >= self.stop_at:
                    self.proc.kill()
                    self.stop_at = None
                else:
                    self.lock.wait(self.stop_at - time.monotonic())

    def _ask(self, value):
        if self.left <= 0:
            raise search_time_limit(self.seconds)
        started = time.monotonic()
        with self.lock:
            self.stop_at = started + self.left
            self.lock.notify()
        try:
            stdin, stdout = self.proc.stdin, self.proc.stdout
            assert stdin is not None and stdout is not None
            stdin.write(json.dumps(value).encode("ascii") + b"\n")
            stdin.flush()
            reply = stdout.readline()
        except OSError:  # the child was stopped while this was written
            reply = b""
        finally:
            with self.lock:
                self.stop_at = None
            self.left -= time.monotonic() - started
        if not reply:
            if self.left <= 0 or self._ended() in _CHILD_TIME_LIMIT_CODES:  # the child's own bound can stop it first
                raise search_time_limit(self.seconds)
            raise ToolError("the search stopped before it finished")
        return json.loads(reply)

    def _ended(self) -> int | None:
        """The child's exit code once it has closed its output, or None if it is still running a moment later."""
        try:
            return self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return None

    def lines(self, lines: list[str]) -> Iterator[int]:
        """The indexes of the lines re.search(pattern, line) matches, in order."""
        yield from self._ask(lines)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.lock.notify()
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for pipe in (self.proc.stdin, self.proc.stdout):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()


def regex_line_search(pattern: str):
    """File search's matcher on the Server: harness/pattern_search.py, which needs the regex engine."""
    from .pattern_search import LineSearch  # it imports this module
    return LineSearch(pattern)


class UntrustedToolError(ToolError):
    """A tool failure whose message carries text a remote party chose, such as a redirect target or a content type
    (#1060). The runner opens the error result with `banner` and taints the session as the tool's successful result
    would."""

    def __init__(self, message: str, *, banner: str):
        super().__init__(message)
        self.banner = banner


_WORD_MOST = 128    # characters. No id is longer. A longer run is cut where the limit is, also through an id in it
_WORD_END, _WORD_START = re.compile(r"[\w%-]*\Z", re.ASCII), re.compile(r"[\w%-]*", re.ASCII)


def _split_word(text: str, at: int) -> tuple[int, int]:
    """Where the word begins and ends that a cut at `at` would split; `at` twice when it would split none."""
    before = _WORD_END.search(text[max(0, at - _WORD_MOST):at])
    after = _WORD_START.match(text[at:at + _WORD_MOST])
    left, right = len(before[0]) if before else 0, len(after[0]) if after else 0
    return (at - left, at + right) if left and right and left + right <= _WORD_MOST else (at, at)


def first_part(text: str, most: int) -> str:
    """At most the first `most` characters. A word that the cut would split is left out, since the log couldn't
    tell a part of an id from other text (harness/log_codes.py); one of over `_WORD_MOST` characters is split all the same."""
    return text if len(text) <= most else text[:_split_word(text, most)[0]]


def last_part(text: str, most: int) -> str:
    """At most the last `most` characters, as `first_part` cuts."""
    return text if len(text) <= most else text[_split_word(text, len(text) - most)[1]:]


def truncate_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    tail = text[len(text) - half:]  # not text[-half:]: at limit 1, text[-0:] keeps it all
    return f"{text[:half]}\n... [{len(text) - limit} characters truncated] ...\n{tail}"


# An approval card holds a change's whole diff, so what is applied is what the user saw. Past CARD_NOTE_CHARS it opens
# with a line saying how long it is; past MAX_CARD_DIFF_CHARS (about 2,500 lines, more than one person reviews in one
# sitting) the change goes back to the agent to make in smaller steps, before anyone is asked.
CARD_NOTE_CHARS = 12_000
MAX_CARD_DIFF_CHARS = 100_000


def card_diff(diff: str, split_hint: str) -> str:
    """The diff as an approval card shows it: every line of it. A long one opens with a line, written here and before
    any of the change's own text, that says how long it is, so the user knows to read to the end. ToolError when it is
    too long for one approval; `split_hint` tells the agent how to make the change in smaller steps."""
    if len(diff) > MAX_CARD_DIFF_CHARS:
        raise ToolError(f"the diff of this change is {len(diff):,} characters; one approval shows at most "
                        f"{MAX_CARD_DIFF_CHARS:,}. Make it in smaller steps: {split_hint}.")
    if len(diff) <= CARD_NOTE_CHARS:
        return diff
    lines = diff.count("\n") + 1
    return f"This change is long: all {len(diff):,} characters ({lines:,} lines) of its diff follow.\n{diff}"


def file_state(rel: str, data: bytes | None, mode: int | None) -> dict:
    """What an approval binds of one file, beyond the text diff its card shows: whether it exists, a digest of its
    exact bytes and its permission bits. CRLF and LF, or a missing and an empty file, read the same on a card."""
    return {"path": rel, "exists": data is not None,
            "sha256": hashlib.sha256(data).hexdigest() if data is not None else "", "mode": mode}


def split_file_lines(text: str) -> list[str]:
    """Split text whose CRLFs are already normalized, without a phantom line after a final LF.

    Bare CR and Unicode separators stay inside the line, matching grep/sed line numbers (#1105).
    """
    return text.removesuffix("\n").split("\n") if text else []


def file_diff(old: str, new: str, fromfile: str, tofile: str, n: int = 3) -> list[str]:
    """Diff normalized views using only LF boundaries, retaining CR content and final-LF differences.

    Inputs are already normalized: normalizing here again could consume a literal CR next to LF.
    The returned display lines have no LF terminators; EOF markers distinguish unterminated data lines.
    """
    def lines(text: str) -> list[str]:
        parts = text.split("\n")
        return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

    out = []
    for i, line in enumerate(difflib.unified_diff(lines(old), lines(new), fromfile, tofile, n=n, lineterm="")):
        if i < 2 or line.startswith("@@"):
            out.append(line)
        elif line.endswith("\n"):
            out.append(line[:-1])
        else:
            out.extend((line, "\\ No newline at end of file"))
    return out


def replace_file_spans(original: str, spans: list[tuple[int, int, str]]) -> str:
    """Apply sorted, disjoint spans indexed in the CRLF-normalized read view to original text.

    Untouched slices retain their original newline bytes. Replacement text uses the read convention: LF is a
    delimiter and CR is literal content. Escape any new CR/LF adjacency so a later read cannot consume that CR.
    Callers validate bounds, uniqueness and overlap before passing spans here.
    """
    crlfs = [match.start() - n for n, match in enumerate(re.finditer("\r\n", original))]
    parts, pos = [], 0
    for start, end, new in spans:
        raw_start = start + bisect_left(crlfs, start)
        raw_end = end + bisect_left(crlfs, end)
        replacement = original[raw_start:raw_end]
        if replacement.replace("\r\n", "\n") != new:
            replacement = new.replace("\r\n", "\r\r\n")
        parts.extend((original[pos:raw_start], replacement))
        pos = raw_end
    parts.append(original[pos:])
    out, last = [], ""
    for part in parts:
        if not part:
            continue
        if last == "\r" and part.startswith("\n"):
            out.append("\r")
        out.append(part)
        last = part[-1]
    return "".join(out)


def cap_command_output(text: str, limit: int = OUTPUT_CAP) -> str:
    """Hard capture ceiling so a runaway command cannot exhaust memory."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n{CUT_MARK}\n{text[-half:]}"


class CappedStream:
    """Keep at most `limit` characters (head + tail) while still draining the pipe."""

    def __init__(self, limit: int = OUTPUT_CAP):
        self.limit = limit
        self.half = limit // 2
        self.total = 0
        self.capped = False
        self._buf: list[str] = []
        self._buf_len = 0
        self._head: str | None = None
        self._tail: list[str] = []
        self._tail_len = 0

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self.total += len(chunk)
        if not self.capped:
            self._buf.append(chunk)
            self._buf_len += len(chunk)
            if self._buf_len > self.limit:
                self.capped = True
                joined = "".join(self._buf)
                self._head = joined[:self.half]
                tail = joined[-self.half:]
                self._tail = [tail]
                self._tail_len = len(tail)
                self._buf = []
                self._buf_len = 0
            return
        self._tail.append(chunk)
        self._tail_len += len(chunk)
        extra = self._tail_len - self.half
        while extra > 0 and self._tail:
            first = self._tail[0]
            if len(first) <= extra:
                self._tail.pop(0)
                self._tail_len -= len(first)
                extra -= len(first)
            else:
                self._tail[0] = first[extra:]
                self._tail_len -= extra
                extra = 0

    def text(self) -> str:
        if not self.capped:
            return "".join(self._buf)
        tail = "".join(self._tail)
        if len(tail) > self.half:
            tail = tail[-self.half:]
        return f"{self._head}\n{CUT_MARK}\n{tail}"

    def get(self) -> str:
        body = self.text()
        if not self.capped:
            return body
        return f"{body}\n{CAPTURE_CAPPED_NOTE}"


def resolve_path(p: Path) -> Path:
    r"""Path.resolve() that never returns Windows' extended-length form. Python 3.10 sometimes yields
    `\\?\C:\...` while a directory in the path is being created, which breaks containment checks."""
    resolved = p.resolve()
    text = str(resolved)
    return Path(text[4:]) if text.startswith("\\\\?\\") else resolved


def refuse_nul(path: str, shown: str | None = None) -> None:
    """ToolError for a path with a NUL character: no system has a file of such a name, and Python's own calls raise
    ValueError for it. `shown` is the path as the tool knows it, when that is another one."""
    if "\0" in path:
        raise ToolError(f"the path {ascii(path if shown is None else shown)[:300]} has a NUL character, which no file name can have")


_CANT_RESOLVE_FILENAME = 1921  # Windows' own number for links in a circle, which Python gives the errno EINVAL


def _resolved(p: Path, shown: str) -> Path:
    """resolve_path; ToolError, with the path as the tool knows it, for a NUL character and for links that lead in a
    circle. `Path.resolve` raises RuntimeError for those up to Python 3.12 and gives the path back later, with a link
    still in it."""
    refuse_nul(str(p), shown)
    try:
        found = resolve_path(p)
    except RuntimeError:
        found = None
    except OSError as e:
        if e.errno != errno.ELOOP:
            raise
        found = None
    if found is not None:
        try:
            os.stat(found)
            return found
        except OSError as e:    # for a name behind such a link, Windows only says that the path is missing
            if e.errno != errno.ELOOP and getattr(e, "winerror", None) != _CANT_RESOLVE_FILENAME and \
                    not any(os.path.islink(part) for part in (found, *found.parents)):
                return found
    raise ToolError(f"links on the way to {shown} lead in a circle")


@functools.lru_cache(maxsize=None)
def _final_path_by_handle():
    import ctypes
    from ctypes import wintypes
    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    fn.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    fn.restype = wintypes.DWORD
    return fn


def _plain_windows_path(text: str) -> Path:
    r"""`text` without the `\\?\` or `\\?\UNC\` prefix that Windows' final-path calls return."""
    if text.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + text[8:])
    return Path(text[4:]) if text.startswith("\\\\?\\") else Path(text)


def _windows_final_path(fd: int) -> Path | None:
    import ctypes
    import msvcrt
    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return None
    final_path = _final_path_by_handle()
    size = final_path(handle, None, 0, 0)  # the length needed, terminator included; 0 on failure
    buf = ctypes.create_unicode_buffer(max(size, 1))
    # Success returns the length without the terminator; a path that grew in between returns a larger size.
    return _plain_windows_path(buf.value) if size and 0 < final_path(handle, buf, size, 0) < size else None


def _descriptor_path(fd: int) -> Path | None:
    """The real path of the file or directory open on `fd`, or None where the platform can't say."""
    if _WINDOWS:
        return _windows_final_path(fd)
    if fcntl is not None and hasattr(fcntl, "F_GETPATH"):  # macOS
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        except OSError:
            return None
        return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
    try:
        target = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None
    return Path(target) if target.startswith("/") else None


def _within(root: Path, p: Path) -> bool:
    r"""`p` is `root` or below it: by name, or else by the identity of `p` or one of its parents, which still
    matches when the two are spelled differently (letter case on a case-insensitive disk, a `\\?\` prefix). A file
    system without file ids (st_ino 0) can't be compared by identity."""
    if p == root or p.is_relative_to(root):
        return True
    try:
        want = os.lstat(root)
        return bool(want.st_ino) and any(os.path.samestat(want, os.lstat(q)) for q in (p, *p.parents))
    except OSError:
        return False


def _opened_inside(root: Path, fd: int, path: Path) -> bool:
    """Whether what is open on `fd`, opened by the resolved `path`, is inside `root`. Uses the descriptor's own
    path; where the platform has none, `path` must still resolve to itself and name the same file."""
    real = _descriptor_path(fd)
    if real is None:
        try:
            same = os.path.samestat(os.fstat(fd), os.lstat(path))
        except OSError:
            same = False
        real = path if same and resolve_path(path) == path else None
    return real is not None and _within(root, real)


def open_inside(root: Path, name: str) -> int | None:
    """A read descriptor for the regular file `name` in the folder `root`, or None when there is none, or it is outside.
    A link may lead to it inside `root`; what counts is where the opened file is, not what the path showed before."""
    try:
        root_r = resolve_path(root)
        path = _resolved(root_r / name, name)
        if not _within(root_r, path):
            return None
        fd = os.open(path, os.O_RDONLY | _O_BINARY | _O_NOFOLLOW | _O_NONBLOCK)
    except (OSError, ValueError, ToolError):
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode) and _opened_inside(root_r, fd, path):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def read_inside(root: Path, name: str) -> bytes | None:
    """The content of the file `open_inside` finds, or None."""
    fd = open_inside(root, name)
    if fd is None:
        return None
    try:
        return _read_all(fd)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_all(fd: int) -> bytes:
    chunks = []
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _open_dir(path: Path, refusal: str, access: int = os.O_RDONLY) -> int:
    """A descriptor for the directory at `path`; a symlink there raises ToolError(`refusal`)."""
    try:
        return os.open(path, access | _O_DIRECTORY | _O_NOFOLLOW)
    except OSError as e:
        if e.errno in _LINK_ERRNOS or e.errno == errno.ENOTDIR:
            raise ToolError(refusal) from None
        raise


def _is_link_at(name: str, dfd: int) -> bool:
    """Whether `name` in the directory open on `dfd`, which could not be opened as a directory without following a
    link, was a link. When it is gone or a directory by now, it was one that another writer took away."""
    try:
        mode = os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return True
    return stat.S_ISLNK(mode) or stat.S_ISDIR(mode)


def _open_folders(root: Path, names: tuple[str, ...], refusal: str) -> tuple[int, list[os.stat_result]]:
    """A descriptor for the last of the folders `names`, the first of them in the resolved `root` and each other one in
    the one before it, and the stat of each folder opened on the way, root's first (for _same_dirs). With no names it is
    root's own.

    Each is opened, and made if it is missing, through the descriptor of the one above it and never through a link, so
    what is made lands in a folder reached from `root`, whatever its path leads to by then. One that another writer makes
    at the same moment is used. A link raises ToolError(`refusal`), a file NotADirectoryError. `root` itself is not
    made: FileNotFoundError. Needs _DIR_FD."""
    access = _O_PATH or os.O_RDONLY     # O_PATH: a folder may be passed that can be entered but not listed
    fd = _open_dir(root, refusal, access)
    try:
        opened = [os.fstat(fd)]
        for name in names:
            try:
                try:
                    below = os.open(name, access | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(name, dir_fd=fd)
                    below = os.open(name, access | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=fd)
            except OSError as e:
                if (e.errno in _LINK_ERRNOS or e.errno == errno.ENOTDIR) and _is_link_at(name, fd):
                    raise ToolError(refusal) from None
                raise
            fd, above = below, fd
            os.close(above)
            opened.append(os.fstat(fd))
    except BaseException:
        os.close(fd)
        raise
    return fd, opened


def _mode_to_keep(name, at: dict) -> int | None:
    """Permission bits of the regular file at `name` (relative to `at`'s dir_fd, if any), or None."""
    try:
        st = os.stat(name, follow_symlinks=False, **at)
    except FileNotFoundError:
        return None
    return stat.S_IMODE(st.st_mode) if stat.S_ISREG(st.st_mode) else None


# Every harness write to a file holds that file's lock, so an approved change's check and write (FileOps.replace_bound)
# can't interleave with another harness write to it. Paths share a fixed set of locks, taken in index order.
_PATH_LOCKS = tuple(threading.RLock() for _ in range(64))


@contextlib.contextmanager
def _locked(*paths: Path):
    indexes = sorted({hash(os.path.normcase(str(p))) % len(_PATH_LOCKS) for p in paths})
    with contextlib.ExitStack() as stack:
        for i in indexes:
            stack.enter_context(_PATH_LOCKS[i])
        yield


def _replace_within(root: Path, dest: Path, data: bytes, refusal: str) -> None:
    with _locked(dest):
        _replace_within_unlocked(root, dest, data, refusal)


def _replace_within_unlocked(root: Path, dest: Path, data: bytes, refusal: str) -> None:
    """Replace the file at the resolved path `dest` (inside the resolved `root`) with `data`, making its missing
    folders.

    The bytes go to a new O_EXCL file beside `dest` that is then renamed over it, so a link at `dest` is replaced
    rather than written through and a failed write leaves the old file whole. Before any bytes go in, the new
    file's own descriptor must be inside `root`, which checks the directory it landed in. That directory is opened
    once, from `root` down and without following a link (_open_folders), and the new file and the rename both go
    through its descriptor. Windows has no dir_fd: there the folders are made, and the file written, by their paths.
    An existing file keeps its permission bits. Raises ToolError(`refusal`) when the check fails.
    """
    tmp = f".{dest.name[:32]}.{os.getpid()}-{os.urandom(4).hex()}.tmp"  # dest's own name may be at the length limit
    dfd = None
    if _DIR_FD:
        dfd, _ = _open_folders(root, dest.relative_to(root).parts[:-1], refusal)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
    at = {} if dfd is None else {"dir_fd": dfd}
    new, old = (dest.parent / tmp, dest) if dfd is None else (tmp, dest.name)
    try:
        mode = _mode_to_keep(old, at) if _KEEP_MODE else None
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY, 0o666, **at)
        try:
            try:
                if not _opened_inside(root, fd, dest.parent / tmp):
                    raise ToolError(refusal)
                if mode is not None:
                    os.fchmod(fd, mode)
                _write_all(fd, data)
            finally:
                os.close(fd)
            os.replace(new, old, **({} if dfd is None else {"src_dir_fd": dfd, "dst_dir_fd": dfd}))
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(new, **at)
            raise
    finally:
        if dfd is not None:
            os.close(dfd)


def write_text_within(root: Path, target: Path, text: str, *, preserve_newlines: bool = False) -> Path:
    """Replace the file `target` inside `root` with `text` (UTF-8, platform line endings) and return the resolved
    path written. Set preserve_newlines for an edit already mapped onto the file's original text. Missing folders below
    `root` are made; `root` itself must be there.

    `target` is resolved first and must land inside the resolved `root`, so neither `..` nor a symlink can move
    the write elsewhere. The text goes to a new file beside the target that then replaces it, so a hard link at
    the target is broken rather than written through, and a failed write leaves the old file whole.
    """
    refuse_nul(str(target))
    root_r = resolve_path(root)
    dest = _resolved(target, target.name)
    refusal = f"{target} is outside {root}"
    if dest == root_r or not dest.is_relative_to(root_r):
        raise ToolError(refusal)
    data = (text if preserve_newlines else text.replace("\n", os.linesep)).encode("utf-8")
    if not root_r.is_dir():
        raise ToolError(f"{target} was not written: its folder {root} is gone")
    _replace_within(root_r, dest, data, refusal)
    return dest


UNPINNED_REFUSAL = ("Approved file changes can't be made safely on this platform: it can't open directories "
                    "without following links (no dir_fd support, as on Windows). This change was not asked and "
                    "nothing was written; ask the owner to make it, or run the session on Linux or macOS.")


def bound_writes_supported() -> bool:
    """Whether approved changes can be checked and written through pinned directories (replace_bound) here."""
    return _DIR_FD


def require_bound_writes() -> None:
    """ToolError unless approved changes can be checked and written through pinned directories (replace_bound)."""
    if not bound_writes_supported():
        raise ToolError(UNPINNED_REFUSAL)


def write_bound_within(root: Path, rel: str, binding: dict, data: bytes) -> None:
    """Replace the file `rel` inside `root` with `data`, only while it is in its approved `binding` state
    (file_state), checked and written as one step (FileOps.replace_bound). For a module's approved writes."""
    files = FileOps(root, 8000, prefixes=())
    files.replace_bound({rel: (files.target(rel), rel)}, binding, lambda _datas: {rel: data})


def normalize_path(path: str | None, prefixes: tuple[str, ...] = ("/workspace",)) -> str:
    """Workspace-relative form of a path. Absolute paths under one of `prefixes` (the workspace root as the
    agent sees it) are made relative."""
    path = (path or ".").strip().replace("\\", "/")
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            path = path[len(prefix):]
            break
    return path.lstrip("/") or "."


def with_png_ending(filename: str) -> str:
    """The name generate_image saves a picture under, which the policy judges: one without the ending gets it."""
    name = filename.strip()
    return name if name.lower().endswith(".png") else name + ".png"


_UNSHOWN = {"Cc", "Cf", "Cs", "Zl", "Zp"}  # control, format (bidirectional and zero-width too), surrogate, line breaks


def unshown(path: str) -> str | None:
    """Why `path` can't be named on an approval card: it has a character that would not show as itself, or would start a
    line of its own there. None when it can."""
    if not any(unicodedata.category(c) in _UNSHOWN for c in path):
        return None
    return (f"the path {ascii(path)[:300]} has a control character, or another that doesn't show, so an approval can't "
            "name the file exactly. It was not asked and nothing was written: use a path without it.")


_PATH_BYTES = 700  # of a path given to the system in one call: with a name after it, macOS takes 1024 and Linux 4096
_LONG_PATH = 3800 if sys.platform == "linux" else _PATH_BYTES  # bytes from which on a folder is counted by handles


def _open_long(path: str) -> int:
    """A descriptor on the folder `path`, which may be longer than the system takes in one call: it is opened in steps."""
    at = os.open(os.sep if path.startswith(os.sep) else os.curdir, os.O_RDONLY | _O_DIRECTORY)
    try:
        rest = os.fsencode(path).strip(b"/")
        while rest:
            cut = len(rest) if len(rest) <= _PATH_BYTES else rest.rindex(b"/", 0, _PATH_BYTES)
            step, rest = rest[:cut], rest[cut:].lstrip(b"/")
            below = os.open(step, os.O_RDONLY | _O_DIRECTORY | (0 if rest else _O_NOFOLLOW), dir_fd=at)
            os.close(at)
            at = below
    except BaseException:
        os.close(at)
        raise
    return at


class SizeUnknown(ToolError):
    """What a folder holds could not be counted: never taken for a small size."""

    def __init__(self) -> None:
        super().__init__("the size of a folder could not be measured, because its folders were moved or too many files "
                         "were open meanwhile")


def _enough_handles(e: OSError) -> None:
    """For an OSError that leaves something out of a count: SizeUnknown if this process ran out of open files."""
    if e.errno in (errno.EMFILE, errno.ENFILE):
        raise SizeUnknown from e


class _Way:
    """The folders from where a walk began down to where it is, the last one in `levels`.

    The nearest ones (`keeps` of the operations) stay open, so the way back up to them needs no name, and nothing that is
    moved or put in their place leads it elsewhere. One further up is closed. The way back to it is `..`, and it must be
    the folder it was: otherwise it is found by the names from `start`, where there is one, or that is an error."""

    class Level:
        def __init__(self, name: str, handle: Any):
            self.name, self.handle, self.identity = name, handle, ()
            self.left: list[str] = []      # names in it that the walk still has to look at

    def __init__(self, ops: _TreeOps, start: str = ""):
        self.ops, self.start = ops, start
        self.levels: list[_Way.Level] = []

    @property
    def here(self) -> Any:
        return self.levels[-1].handle

    def down(self, name: str, handle: Any) -> None:
        self.levels.append(self.Level(name, handle))
        if len(self.levels) > self.ops.keeps + 1:
            far = self.levels[-self.ops.keeps - 2]
            if far.handle is not None:      # it is closed already when the walk only went back up a little
                try:
                    far.identity = self.ops.identity(far.handle)
                except OSError as e:
                    if self.start:      # a walk that measures takes an OSError for one folder that it may leave out
                        raise SizeUnknown from e
                    raise
                self.ops.close(far.handle)
                far.handle = None

    def up(self) -> None:
        below = self.levels.pop()
        try:
            if self.levels and self.levels[-1].handle is None:
                self.levels[-1].handle = self._back(below.handle, self.levels[-1].identity)
        finally:
            self.ops.close(below.handle)

    def _back(self, below: Any, identity: tuple) -> Any:
        if not self.start:
            up = self.ops.open_up(below)
            if self._is(up, identity):
                return up
            raise OSError(errno.EBUSY, "a folder was moved while its tree was removed", self.levels[-1].name)
        def by_names() -> int:
            return _open_long(os.path.join(self.start, *(level.name for level in self.levels[1:])))
        for wait in (0, 0, 0.001, 0.01, 0.05):     # a folder that is moved to and fro is in its place again
            time.sleep(wait)
            for find in (lambda: self.ops.open_up(below), by_names):
                try:
                    up = find()
                    if self._is(up, identity[:2]):
                        return up
                except OSError as e:
                    _enough_handles(e)
        raise SizeUnknown

    def _is(self, up: Any, identity: tuple) -> bool:
        """Whether the open folder `up` is the one with that identity, or a part of it. If not, `up` is closed."""
        same = False
        try:
            same = self.ops.identity(up)[:len(identity)] == identity
        finally:
            if not same:
                self.ops.close(up)
        return same

    def close(self) -> None:
        for level in self.levels:
            if level.handle is not None:
                self.ops.close(level.handle)


def _file_stats(path: str) -> Iterator[os.stat_result]:
    """The stat of each file and link below the folder `path`, however deep. SizeUnknown when the walk can't get back to
    where it has to go on."""
    way = _Way(_FdTreeOps(), path)
    way.down("", _open_long(path))
    fresh = True
    try:
        while way.levels:
            if fresh:
                try:
                    with os.scandir(way.here) as entries:
                        for entry in entries:
                            with contextlib.suppress(OSError):
                                if entry.is_dir(follow_symlinks=False):
                                    way.levels[-1].left.append(entry.name)
                                else:
                                    yield entry.stat(follow_symlinks=False)
                except OSError as e:
                    _enough_handles(e)
            fresh = False
            if not way.levels[-1].left:
                way.up()
                continue
            name = way.levels[-1].left.pop()
            try:
                way.down(name, way.ops.open_dir(name, way.here))
                fresh = True
            except OSError as e:
                _enough_handles(e)
    finally:
        way.close()


def dir_size(path: Path) -> int:
    """The size of all files in `path`, however deep; one with several names there counts once. SizeUnknown when a part of
    a deep tree can't be counted, or this process has too many files open."""
    total = 0
    linked: set[tuple[int, int]] = set()
    by_handle = _DIR_FD and os.scandir in os.supports_fd

    def size(st: os.stat_result) -> int:
        if st.st_nlink > 1:
            if (st.st_dev, st.st_ino) in linked:
                return 0
            linked.add((st.st_dev, st.st_ino))
        return st.st_size
    stack = [str(path)]
    while stack:
        at = stack.pop()
        try:
            if by_handle and len(os.fsencode(at)) > _LONG_PATH:
                for st in _file_stats(at):
                    total += size(st)
                continue
            with os.scandir(at) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += size(entry.stat(follow_symlinks=False))
                    except OSError:
                        pass
        except OSError as e:
            _enough_handles(e)
    return total


_O_PATH = getattr(os, "O_PATH", 0)  # Linux: a descriptor for an entry, which needs no permission on the entry itself
# Without O_PATH (macOS), a directory the owner can't read can't be pinned, so it is changed by name instead. That is
# safe only where chmod can leave a link alone (follow_symlinks=False with dir_fd); elsewhere the directory is left.
_CHMOD_NOFOLLOW = os.chmod in os.supports_dir_fd and os.chmod in os.supports_follow_symlinks


def _is_reparse_point(path: str) -> bool:
    """A symlink, or on Windows a junction or other reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class _FdTreeOps:
    """The operations of the owner-access walk, through descriptors. A handle is an open file descriptor.

    Each entry is pinned with O_NOFOLLOW before it is read or changed, and both happen through the descriptor, so a
    name swapped for a link after the walk listed it can't redirect the change. Used wherever POSIX descriptors work.
    """

    keeps = 32      # of the folders above where a walk is stay open
    stat = staticmethod(os.fstat)
    listdir = staticmethod(os.listdir)
    close = staticmethod(os.close)

    @property
    def chmod_by_name(self) -> bool:
        return _CHMOD_NOFOLLOW

    def open_parent(self, path: Path) -> int:
        return os.open(path.parent, (_O_PATH or os.O_RDONLY) | _O_DIRECTORY)    # it is entered, not listed

    def pin(self, name: str, parent: int) -> int | None:
        """A descriptor for `name` that does not follow a link, or None where it can't be opened.

        O_NONBLOCK keeps a FIFO with no writer from stalling the walk: opening it returns at once.
        """
        with contextlib.suppress(OSError):
            return os.open(name, (_O_PATH or os.O_RDONLY) | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=parent)
        return None

    def chmod(self, pinned: int, mode: int) -> None:
        # An O_PATH descriptor can't be passed to fchmod: its inode is changed through /proc, whatever the name it was
        # opened by has become.
        os.chmod(f"/proc/self/fd/{pinned}" if _O_PATH else pinned, mode)

    def stat_name(self, name: str, parent: int) -> os.stat_result:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)

    def chmod_name(self, name: str, parent: int, mode: int) -> None:
        os.chmod(name, mode, dir_fd=parent, follow_symlinks=False)

    def open_dir(self, name: str, parent: int) -> int:
        return os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=parent)

    def open_up(self, directory: int) -> int:
        return os.open(os.pardir, os.O_RDONLY | _O_DIRECTORY, dir_fd=directory)

    def identity(self, directory: int) -> tuple[int, ...]:
        """With the time of its last change: a number that is free again is given to new folders."""
        st = os.fstat(directory)
        return st.st_dev, st.st_ino, st.st_ctime_ns

    def is_dir(self, name: str, parent: int) -> bool:
        return stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)

    def unlink(self, name: str, parent: int) -> None:
        os.unlink(name, dir_fd=parent)

    def rmdir(self, name: str, parent: int) -> None:
        os.rmdir(name, dir_fd=parent)


class _PinnedPath(NamedTuple):
    path: str
    st: os.stat_result


class _PathTreeOps:
    """The same operations by path, for where descriptors can't do them (Windows). A directory handle is its path.

    An entry is pinned by what lstat saw: a link or junction is refused, and the entry is looked at again, and must be
    the same file and not a link, just before it is changed. Check and change are still two steps, so a swap in
    between is a residual race that descriptors don't have; on Windows chmod only toggles the read-only flag.
    """

    keeps = 0              # a path keeps no folder in its place, so each step back up is checked
    chmod_by_name = True   # what stat_name returned is not a link, so a name is as good as a handle
    listdir = staticmethod(os.listdir)

    def open_parent(self, path: Path) -> str:
        parent = str(path.parent)
        if not os.path.isdir(parent):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), parent)
        return parent

    def pin(self, name: str, parent: str) -> _PinnedPath | None:
        full = os.path.join(parent, name)
        try:
            st = os.lstat(full)
        except OSError:
            return None
        return None if _is_reparse_point(full) else _PinnedPath(full, st)

    def stat(self, pinned: _PinnedPath) -> os.stat_result:
        return pinned.st

    def chmod(self, pinned: _PinnedPath, mode: int) -> None:
        if _is_reparse_point(pinned.path) or not os.path.samestat(pinned.st, os.lstat(pinned.path)):
            raise OSError(errno.EBUSY, "entry changed since it was looked at", pinned.path)
        os.chmod(pinned.path, mode)

    def stat_name(self, name: str, parent: str) -> os.stat_result:
        full = os.path.join(parent, name)
        st = os.lstat(full)
        if _is_reparse_point(full):
            raise OSError(errno.ELOOP, "a link or junction", full)
        return st

    def chmod_name(self, name: str, parent: str, mode: int) -> None:
        os.chmod(os.path.join(parent, name), mode)

    def open_dir(self, name: str, parent: str) -> str:
        full = os.path.join(parent, name)
        if _is_reparse_point(full) or not os.path.isdir(full):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), full)
        return full

    def open_up(self, directory: str) -> str:
        return os.path.dirname(directory)

    def identity(self, directory: str) -> tuple[int, int]:
        st = os.lstat(directory)
        return st.st_dev, st.st_ino

    def is_dir(self, name: str, parent: str) -> bool:
        full = os.path.join(parent, name)
        return stat.S_ISDIR(os.lstat(full).st_mode) and not _is_reparse_point(full)

    def unlink(self, name: str, parent: str) -> None:
        os.unlink(os.path.join(parent, name))   # on Windows this removes a junction too, never what it leads to

    def rmdir(self, name: str, parent: str) -> None:
        os.rmdir(os.path.join(parent, name))

    def close(self, handle: str) -> None:
        pass


# What the walks below need of a tree, which `_FdTreeOps` and `_PathTreeOps` each provide. A handle is a
# descriptor or a path, whichever the implementation works in, so the walk takes the operations as `Any`:
#   open_parent(path) -> handle of the directory `path` is in; raises OSError where there is none
#   pin(name, parent) -> handle for the entry `name` that does not follow a link; None where it can't be had
#   stat(pinned) -> the pinned entry's stat;  chmod(pinned, mode) -> set its mode, raising OSError where it can't
#   stat_name(name, parent) -> the stat of `name` itself, not of what a link points to; raises OSError for a link or a
#       missing name;  chmod_name(name, parent, mode) -> set its mode without following a link
#   chmod_by_name -> whether chmod_name may be used;  open_dir(name, parent) -> handle for the directory `name`,
#       raising OSError for a link or a non-directory;  listdir(directory) -> its names;  close(handle)
# and, for the walks that go back up (`_Way`):
#   keeps -> how many folders above the walk stay open;  open_up(directory) -> handle of the directory that `directory` is
#       in now;  identity(directory) -> equal for one directory only
# and, for the removal alone:
#    is_dir(name, parent) -> whether `name` itself is a directory, not a link to one
#   unlink(name, parent) -> remove a file or a link itself;  rmdir(name, parent) -> remove an empty directory
_TreeOps = Any


def _tree_ops() -> _FdTreeOps | _PathTreeOps:
    """Descriptors where this platform has what the walk needs of them, else paths. POSIX never takes the path route."""
    if _DIR_FD and os.listdir in os.supports_fd and (_O_PATH or os.chmod in os.supports_fd):
        return _FdTreeOps()
    return _PathTreeOps()


def _grant_unpinned_dir(ops: _TreeOps, name: str, parent: Any) -> bool:
    """For an entry that can't be pinned: owner access by name, relative to its parent, without following a link.

    Returns whether `name` is a directory whose entries should be reached. Where chmod can't avoid links, nothing is
    changed and the directory stays as it was.
    """
    try:
        st = ops.stat_name(name, parent)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if ops.chmod_by_name:
        with contextlib.suppress(OSError):
            ops.chmod_name(name, parent, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
    return ops.chmod_by_name


def _grant_one(ops: _TreeOps, name: str, parent: Any) -> bool:
    """Owner access for the entry `name` in `parent` itself. Returns whether it is a directory to go into."""
    pinned = ops.pin(name, parent)
    if pinned is None:
        return _grant_unpinned_dir(ops, name, parent)
    try:
        st = ops.stat(pinned)
        is_dir = stat.S_ISDIR(st.st_mode)
        if not stat.S_ISLNK(st.st_mode):
            with contextlib.suppress(OSError):
                ops.chmod(pinned, stat.S_IMODE(st.st_mode) | (stat.S_IRWXU if is_dir else stat.S_IWUSR))
        return is_dir
    except OSError:
        return False
    finally:
        ops.close(pinned)


def _grant_entry(ops: _TreeOps, name: str, parent: Any) -> None:
    """Owner access for the entry `name` in `parent`, then for everything under it if it is a directory. A handle stays
    open for each level, so what is deeper than the process may open handles for stays as it was."""
    levels: list[tuple[Any, Iterator[str]]] = [(parent, iter([name]))]
    try:
        while levels:
            directory, names = levels[-1]
            entry = next(names, None)
            if entry is None:
                levels.pop()
                if levels:      # `parent` is the caller's
                    ops.close(directory)
            elif _grant_one(ops, entry, directory):
                try:
                    child = ops.open_dir(entry, directory)
                except OSError:
                    continue
                levels.append((child, iter(())))
                levels[-1] = child, iter(ops.listdir(child))
    finally:
        for directory, _ in levels[1:]:
            ops.close(directory)


def _remove_dir(ops: _TreeOps, name: str, parent: Any) -> None:
    """Remove the directory `name` in `parent` with everything in it, however deep, without recursion.

    Each entry gets owner access just before it is entered or removed. The way down never follows a link, and `_Way`
    leads back up. What somebody else removed meanwhile is fine. What refuses to go is left, the rest still goes, and
    the first such error is raised at the end."""
    first: OSError | None = None
    _grant_one(ops, name, parent)
    way = _Way(ops)
    way.down(name, ops.open_dir(name, parent))
    try:
        way.levels[-1].left = ops.listdir(way.here)
        while True:
            try:
                if way.levels[-1].left:
                    entry = way.levels[-1].left.pop()
                    _grant_one(ops, entry, way.here)
                    if ops.is_dir(entry, way.here):
                        way.down(entry, ops.open_dir(entry, way.here))
                        way.levels[-1].left = ops.listdir(way.here)
                    else:
                        ops.unlink(entry, way.here)
                    continue
            except FileNotFoundError:
                continue
            except OSError as e:
                first = first or e
                continue
            if len(way.levels) == 1:
                break
            done = way.levels[-1].name
            way.up()
            try:
                ops.rmdir(done, way.here)
            except FileNotFoundError:
                pass
            except OSError as e:
                first = first or e
    finally:
        way.close()
    try:
        ops.rmdir(name, parent)
    except OSError as e:
        first = first or e
    if first is not None:
        raise first


def grant_tree_owner_access(path: Path) -> None:
    """Owner access for `path` and everything under it, without following a link or a junction.

    Where POSIX descriptors work, the walk goes through them: each entry is pinned with O_NOFOLLOW before it is changed,
    so a link swapped in during the walk is refused rather than followed. Elsewhere it goes by path, checking each name
    for a link or junction (see `_PathTreeOps`). One walk drives both.
    """
    ops: _TreeOps = _tree_ops()
    try:
        parent = ops.open_parent(path)
    except OSError:
        return
    try:
        _grant_entry(ops, path.name, parent)
    finally:
        ops.close(parent)


def grant_owner_access(path: Path) -> None:
    """Owner access for `path` alone, as `remove_tree` gives it to each folder that it goes into: never through a link or a
    junction. Nothing is raised where that can't be done, for example for a folder of another user."""
    ops: _TreeOps = _tree_ops()
    with contextlib.suppress(OSError):
        parent = ops.open_parent(path)
        try:
            _grant_one(ops, path.name, parent)
        finally:
            ops.close(parent)


def remove_tree(path: Path) -> None:
    """Remove the directory `path` with everything in it, however deep, also read-only files and directories with no
    owner access: git objects are read-only, and a failed step can leave a directory that its owner can't list.

    A link in it is removed and never followed (`_remove_dir`). A missing `path` is fine; a link or a file there is
    refused with an OSError. When something can't be removed, the walk goes on, and the first such OSError is raised at
    the end.

    When the walk doesn't find its way back, because a folder was moved or is gone, the removal begins again, a few times.
    So two removals of one tree at once usually both succeed; with many deep branches one can end in an OSError although
    the tree is gone. For a file that is added to a folder already looked through, it doesn't begin again: OSError."""
    ops: _TreeOps = _tree_ops()
    for wait in (0.0, 0.02, 0.05, 0.1, 0.2, None):
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return
        try:
            parent = ops.open_parent(path)
            try:
                return _remove_dir(ops, path.name, parent)
            finally:
                ops.close(parent)
        except OSError as e:
            # A folder was moved, or somebody else is removing the tree too: begin again with what is there now.
            if wait is None or not (isinstance(e, FileNotFoundError) or e.errno == errno.EBUSY):
                raise
            time.sleep(wait)


def _read_at(dfd: int, name: str, shown: str, link: str) -> tuple[bytes | None, os.stat_result | None]:
    """The bytes and stat of the regular file `name` in the directory open on `dfd`, (None, None) when it is
    missing. A link there, another kind of file, or a file with other hard links raises ToolError."""
    try:
        fd = os.open(name, os.O_RDONLY | _O_BINARY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        if e.errno in _LINK_ERRNOS:
            raise ToolError(link) from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ToolError(f"not a file: {shown}")
        if st.st_nlink > 1:
            raise ToolError(f"not written: {shown} has other hard links")
        return _read_all(fd), st
    finally:
        os.close(fd)


def _names(name: str, dfd: int | None, fd: int) -> bool:
    """Whether `name` in the directory open on `dfd` is, as of this look, a regular file (not a link) that is the
    file open on `fd`: the same st_dev and st_ino."""
    try:
        named = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    mine = os.fstat(fd)
    return stat.S_ISREG(named.st_mode) and (named.st_dev, named.st_ino) == (mine.st_dev, mine.st_ino)


def _same_dirs(root: Path, names: tuple[str, ...], opened: list[os.stat_result]) -> bool:
    """Whether `root`, then each of `names` in turn below it, opened again by name without following a link, are
    still the directories `opened` recorded when they were first opened (root's first): the same st_dev and st_ino.

    An open directory stays open when it is moved, so its descriptor alone can't say where it is now. A directory on
    the path moved (out of `root` or within it), replaced, or swapped for a link fails this walk."""
    access = _O_PATH or os.O_RDONLY     # as _open_folders opens them
    try:
        fd = os.open(root, access | _O_DIRECTORY | _O_NOFOLLOW)
    except OSError:
        return False
    try:
        if not os.path.samestat(os.fstat(fd), opened[0]):
            return False
        for i, name in enumerate(names, 1):
            fd, above = os.open(name, access | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=fd), fd
            os.close(above)
            if not os.path.samestat(os.fstat(fd), opened[i]):
                return False
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _copy_beside(dfd: int, beside: str, data: bytes, mode: int | None) -> tuple[str, int, tuple[int, str, int]]:
    """`data` in a new file next to `beside`, in the directory open on `dfd`: created O_EXCL without following a link,
    given permission bits `mode` (None: kept as created), and kept open read-write. Returns its temporary name, that
    descriptor, and what was written (size, sha256, and the permission bits it was given: `mode`, or those it was
    created with, read from that descriptor as soon as it is created) for _intact."""
    name = f".{beside[:32]}.{os.getpid()}-{os.urandom(4).hex()}.tmp"  # beside may be at the length limit
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY, 0o666, dir_fd=dfd)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        kept = mode if mode is not None else stat.S_IMODE(os.fstat(fd).st_mode)
        _write_all(fd, data)
    except BaseException:
        _discard(dfd, name, fd)
        raise
    return name, fd, (len(data), hashlib.sha256(data).hexdigest(), kept)


def _intact(dfd: int, name: str, fd: int, written: tuple[int, str, int]) -> bool:
    """Whether `name`, in the directory open on `dfd`, still holds the very file open on `fd` (_copy_beside's), a
    regular file with no other name, holding exactly the bytes and permission bits `written` records: checked through
    `fd` (fstat, then its bytes read back and hashed)."""
    size, digest, mode = written
    try:
        mine = os.fstat(fd)
        named = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not (os.path.samestat(mine, named) and stat.S_ISREG(mine.st_mode) and mine.st_nlink == 1
            and mine.st_size == size and stat.S_IMODE(mine.st_mode) == mode):
        return False
    sha, offset = hashlib.sha256(), 0
    while chunk := os.pread(fd, 1 << 20, offset):
        sha.update(chunk)
        offset += len(chunk)
    return offset == size and sha.hexdigest() == digest


def _discard(dfd: int, name: str | None, fd: int) -> None:
    """Close `fd`, first removing `name` from the directory open on `dfd` while it still holds the file open on `fd`:
    a file another writer put under the name is left alone. `name` None: nothing to remove (it was renamed in)."""
    try:
        if name is not None and _names(name, dfd, fd):
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=dfd)
    finally:
        os.close(fd)


class _Staged:
    """One file of FileOps.replace_bound: what was read through its pinned directory (open on `dfd`, reached from
    `root` through the directories `dirs`, whose stats `opened` recorded as they were opened, root's first), and the
    new contents waiting beside it in a file this step created (O_EXCL) and keeps open until the rename
    (_copy_beside). A file put back after a later file failed goes through a copy made and checked the same way."""

    def __init__(self, rel: str, shown: str, dfd: int, path: Path, data: bytes | None, st: os.stat_result | None,
                 root: Path, dirs: tuple[str, ...], opened: list[os.stat_result]):
        self.rel, self.shown, self.path, self.data, self.st = rel, shown, path, data, st
        self.root, self.dirs, self.opened = root, dirs, opened
        self.dfd: int | None = dfd
        self.tmp: str | None = None
        self.tmp_fd: int | None = None
        self.staged: tuple[int, str, int] | None = None  # size, sha256 and mode of what was staged

    def in_place(self) -> bool:
        """Whether the directory the file is read and written through is, as of this look, still where the approved
        path names it: walked again from the workspace root without following a link, each directory on the way is
        the very one this step opened (_same_dirs)."""
        return _same_dirs(self.root, self.dirs, self.opened)

    def stage(self, data: bytes) -> None:
        """Write `data` to a new file beside the target, with the target's permission bits (for a target that was
        missing, those the new file is created with), once its directory is shown to be still where the approved path
        names it (in_place). Either way the bits are recorded, and intact checks them."""
        if not self.in_place():
            raise ToolError(FileOps._changed(self.shown))
        assert self.dfd is not None
        self.tmp, self.tmp_fd, self.staged = _copy_beside(self.dfd, self.path.name, data, self._mode())

    def _mode(self) -> int | None:
        """The permission bits a file put in the target's place keeps: those the target had when read, without setuid
        and setgid. Those vouched for the old contents, and the kernel clears them as the new ones are written."""
        if self.st is None or not _KEEP_MODE:
            return None
        return stat.S_IMODE(self.st.st_mode) & ~(stat.S_ISUID | stat.S_ISGID)

    def unchanged(self) -> bool:
        """Whether the target is still the file that was read, as it was read (or is still missing), in a directory
        still where the approved path names it (in_place)."""
        if not self.in_place():
            return False
        try:
            now = os.stat(self.path.name, dir_fd=self.dfd, follow_symlinks=False)
        except FileNotFoundError:
            return self.st is None
        st = self.st
        return st is not None and os.path.samestat(now, st) and (now.st_size, now.st_mtime_ns, now.st_ctime_ns) == (
            st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def intact(self) -> bool:
        """Whether the temporary name still holds the very file this step created, with exactly the bytes and mode
        it staged and no other name (_intact): checked through the descriptor kept open on it."""
        if self.tmp is None or self.tmp_fd is None or self.staged is None or self.dfd is None:
            return False
        return _intact(self.dfd, self.tmp, self.tmp_fd, self.staged)

    def _rename_in(self, tmp: str, fd: int) -> bool:
        """Rename `tmp` over the target if, immediately before, the directory is still where the approved path names it
        (in_place) and `tmp` still holds the very file open on `fd` (_names); False, renaming nothing, otherwise.
        Those last looks narrow the window in which another writer could move the directory or put a different file
        under the name; they do not close it: the names are looked at, then renamed, as separate steps."""
        if not self.in_place() or not _names(tmp, self.dfd, fd):
            return False
        os.replace(tmp, self.path.name, src_dir_fd=self.dfd, dst_dir_fd=self.dfd)
        return True

    def commit(self) -> None:
        """Rename the staged file over the target, once it is shown intact, through _rename_in's last looks."""
        if not self.intact():
            raise ToolError(FileOps._changed(self.shown))
        assert self.tmp is not None and self.tmp_fd is not None
        if not self._rename_in(self.tmp, self.tmp_fd):
            raise ToolError(FileOps._changed(self.shown))
        self.tmp = None

    def restore(self) -> None:
        """Undo commit, after a later file of the same change failed to go in. The bytes and mode that were read go
        to a new file beside the target, made and checked as the staged contents were (_copy_beside, then _intact:
        read back through its own descriptor), then renamed in through _rename_in's last looks. A target that was
        missing is removed again only while its name still holds the file commit renamed in. Nothing is put back
        through a directory no longer where the approved path names it. ToolError, putting nothing back, when another
        writer changed or replaced the copy or the file, or moved the directory."""
        if not self.in_place():
            raise ToolError(f"{self.shown} could not be put back: its directory was moved")
        assert self.dfd is not None
        if self.data is None:
            if self.tmp_fd is None or not _names(self.path.name, self.dfd, self.tmp_fd):
                raise ToolError(f"{self.shown} could not be removed again: another writer replaced it")
            os.unlink(self.path.name, dir_fd=self.dfd)
            return
        tmp, fd, written = _copy_beside(self.dfd, self.path.name, self.data, self._mode())
        try:
            if not _intact(self.dfd, tmp, fd, written):
                raise ToolError(f"{self.shown} could not be put back: another writer changed the copy of what was read")
            if not self._rename_in(tmp, fd):
                raise ToolError(f"{self.shown} could not be put back: its directory was moved or its copy replaced")
            tmp = None  # renamed in: nothing is left under that name
        finally:
            _discard(self.dfd, tmp, fd)

    def close(self) -> None:
        if self.tmp_fd is not None and self.dfd is not None:
            _discard(self.dfd, self.tmp, self.tmp_fd)  # a staged file not renamed in: removed only while it is ours
        self.tmp, self.tmp_fd = None, None
        if self.dfd is not None:
            os.close(self.dfd)
            self.dfd = None


class FileOps:
    def __init__(self, root: Path, context_tokens: int, prefixes: tuple[str, ...] = ("/workspace",),
                 read_lines: int = 400, read_lines_max: int = 2000,
                 search_matches: int = 100, search_matches_max: int = 500,
                 line_search: Callable[[str], Any] = regex_line_search):
        """`line_search(pattern)` makes search's matcher: an object with `lines(lines)`, the indexes of the lines the
        pattern matches, and `close()`, raising re.error for a bad pattern. The Server's (the default) matches with the
        time-limited regex engine; the Mac runner passes ProcessLineSearch."""
        self.root = resolve_path(root)
        self.line_search = line_search
        self.prefixes = prefixes
        self.read_lines = read_lines
        self.read_lines_max = read_lines_max
        self.search_matches = search_matches
        self.search_matches_max = search_matches_max
        # Size reads to the context window: short pages made Qwen answer from page 1 in Phase 0.
        self.read_chars = max(8000, int(context_tokens * 0.25 * 3.5))

    def _page_lines(self, max_lines=None) -> int:
        if max_lines is None:
            return max(1, self.read_lines)
        try:
            requested = int(max_lines)
        except (TypeError, ValueError):
            return max(1, self.read_lines)
        return max(1, min(requested, self.read_lines_max))

    def _match_limit(self, max_matches=None) -> int:
        if max_matches is None:
            return max(1, self.search_matches)
        try:
            requested = int(max_matches)
        except (TypeError, ValueError):
            return max(1, self.search_matches)
        return max(1, min(requested, self.search_matches_max))

    def resolve(self, path: str | None) -> Path:
        rel = normalize_path(path, self.prefixes)
        candidate = _resolved(self.root / rel, str(path))
        if not self.contains(candidate):
            raise ToolError(f"path escapes the workspace: {path}")
        return candidate

    def target(self, path: str | None) -> Path:
        """The file an approved change writes, resolved once: the workspace root joined with the path's own
        components. ToolError when that file, or any directory between it and the root, is a link (or a junction):
        a link could point the name on the card at another file with the same contents."""
        p = self.direct(path, "an approved change is made only to the file it names")
        if p == self.root:
            raise ToolError(f"not a file: {path}")
        return p

    def direct(self, path: str | None, why: str) -> Path:
        """The file or folder `path` names with no link on the way, so its name says where it is. `..` is taken one
        name at a time: a link before it is found too, not collapsed away. ToolError, with `why`, for a link."""
        refuse_nul(str(path))
        p = self.root
        for part in normalize_path(path, self.prefixes).split("/"):
            if part == "..":
                if p == self.root:
                    raise ToolError(f"path escapes the workspace: {path}")
                p = p.parent
            elif part not in ("", "."):
                p = p / part
                if _is_reparse_point(str(p)):
                    raise ToolError(f"{path} is a link or is inside a linked directory. Nothing was written: {why}, "
                                    "so use the real path.")
        return p

    def contains(self, p: Path) -> bool:
        return p == self.root or p.is_relative_to(self.root)

    def rel(self, p: Path) -> str:
        return p.relative_to(self.root).as_posix() or "."

    def _open_checked(self, p: Path, shown: str) -> int:
        """A read descriptor for the resolved path `p`, returned only once the file it opened is shown to be a
        regular file inside the workspace with no other hard link (whose other name could be anywhere)."""
        try:
            fd = os.open(p, os.O_RDONLY | _O_BINARY | _O_NOFOLLOW | _O_NONBLOCK)
        except OSError as e:
            if e.errno in _LINK_ERRNOS:
                raise ToolError(f"path escapes the workspace: {shown}") from None
            if not p.is_file():
                raise ToolError(f"no such file: {shown}") from None
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ToolError(f"no such file: {shown}")
            if not _opened_inside(self.root, fd, p):
                raise ToolError(f"path escapes the workspace: {shown}")
            if st.st_nlink > 1:
                raise ToolError(f"not opened: {shown} has other hard links")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read_checked(self, p: Path, shown: str, errors: str = "strict", *, normalize_newlines: bool = True) -> str:
        """Checked UTF-8 text: CRLF normalized and bare CR preserved, or original text for edit write-back."""
        fd = self._open_checked(p, shown)
        try:
            data = _read_all(fd)
        finally:
            os.close(fd)
        text = data.decode("utf-8", errors)
        return text.replace("\r\n", "\n") if normalize_newlines else text

    def write_replacing(self, p: Path, shown: str, data: bytes) -> None:
        """Replace the file at the resolved path `p` with `data`, making its missing folders (_replace_within)."""
        if p == self.root:
            raise ToolError(f"not a file: {shown}")
        gone = f"{shown} was not written: the workspace is gone"
        if not self.root.is_dir():      # its session was removed meanwhile: don't make it again
            raise ToolError(gone)
        try:
            _replace_within(self.root, p, data, f"path escapes the workspace: {shown}")
        except (FileExistsError, NotADirectoryError):
            raise ToolError(f"{shown} was not written: a file is where one of its folders should be") from None
        except FileNotFoundError:
            if self.root.is_dir():
                raise
            raise ToolError(gone) from None

    def _inside(self, p: Path) -> bool:
        """For entries found while walking: a symlink pointing out of the workspace, or in a circle, is skipped."""
        try:
            return not p.is_symlink() or self.contains(_resolved(p, p.name))
        except ToolError:
            return False

    def _walk(self, d: Path, depth: int, max_depth: int, entries: list[str]) -> None:
        for child in sorted(d.iterdir()):
            if child.name in SKIP_DIRS or len(entries) >= 500 or not self._inside(child):
                continue
            entries.append(self.rel(child) + ("/" if child.is_dir() else ""))
            if child.is_dir() and not child.is_symlink() and depth < max_depth:
                self._walk(child, depth + 1, max_depth, entries)

    def list_files(self, path: str = ".", max_depth: int = 2) -> str:
        base = self.resolve(path)
        if not base.is_dir():
            raise ToolError(f"not a directory: {path}")
        entries: list[str] = []
        self._walk(base, 1, max_depth, entries)
        suffix = "\n... (listing truncated at 500 entries)" if len(entries) >= 500 else ""
        return "\n".join(entries) + suffix if entries else "(empty directory)"

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None, max_lines=None) -> str:
        p = self.resolve(path)
        lines = split_file_lines(self.read_checked(p, path, errors="replace"))
        start = max(1, start_line)
        if lines and start > len(lines):
            return f"start_line={start} is past the end of the file ({len(lines)} lines total)"
        page = self._page_lines(max_lines)
        end = min(len(lines), end_line or len(lines), start + page - 1)
        body, shown_end, cut = [], start - 1, ""
        size = 0
        for n in range(start, end + 1):
            line = f"{n}\t{lines[n - 1]}"
            if size + len(line) > self.read_chars:
                if body:
                    break
                shown = self.read_chars - len(f"{n}\t")
                cut = f"\n... (line {n} is cut: {shown} of {len(lines[n - 1])} characters shown)"
                line = line[:self.read_chars]
            body.append(line)
            size += len(line) + 1
            shown_end = n
        text = "\n".join(body) + cut
        if shown_end < len(lines):
            text += f"\n... ({len(lines)} lines total; continue with start_line={shown_end + 1})"
        return text or "(empty file)"

    def _walk_files(self, base: Path) -> list[Path]:
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(base):  # doesn't follow directory symlinks
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if self._inside(p):
                    found.append(p)
        return found

    def search(self, pattern: str, path: str = ".", offset: int = 0, max_matches=None) -> str:
        try:
            matcher = self.line_search(pattern)  # a pattern re itself refuses is searched as literal text
        except re.error as e:  # too long, or re accepts it but it can't be matched with its standard meaning here
            raise ToolError(f"bad search pattern: {e}") from e
        try:
            return self._search(matcher, path, offset, max_matches)
        finally:
            matcher.close()

    def _search(self, matcher, path: str, offset, max_matches) -> str:
        try:
            skip = max(0, int(offset))
        except (TypeError, ValueError):
            skip = 0
        limit = self._match_limit(max_matches)
        base = self.resolve(path)
        files = [base] if base.is_file() else self._walk_files(base)
        matches: list[str] = []
        seen = 0
        stopped = False
        for f in files:
            try:
                text = self.read_checked(_resolved(f, f.name) if f.is_symlink() else f, str(f))
            except (UnicodeDecodeError, OSError, ToolError):
                continue
            lines = split_file_lines(text)
            for i in matcher.lines(lines):
                n, line = i + 1, lines[i]
                if seen < skip:
                    seen += 1
                    continue
                matches.append(f"{self.rel(f)}:{n}: {line[:300]}")
                seen += 1
                if len(matches) >= limit:
                    stopped = True
                    break
            if stopped:
                break
        if not matches:
            return "no matches"
        text = "\n".join(matches)
        if stopped:
            start = skip + 1
            end = skip + len(matches)
            text += f"\n... (showing matches {start}-{end} of at least {end}; continue with offset={end})"
        return text

    def write_file(self, path: str, content: str) -> str:
        p = self.resolve(path)
        self.write_replacing(p, path, content.encode("utf-8"))
        size = len(content.replace("\r\n", "\n"))
        return f"wrote {size} characters to {self.rel(p)}"

    def write_bytes(self, path: str, data: bytes) -> str:
        if len(data) > MAX_PUT_BYTES:
            raise ToolError(f"file is {len(data)} bytes; limit is {MAX_PUT_BYTES}")
        p = self.resolve(path)
        self.write_replacing(p, path, data)
        return f"wrote {len(data)} bytes to {self.rel(p)}"

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        """Match the CRLF-normalized read view; retain original text outside the replacement span."""
        p = self.resolve(path)
        new = self._edited(self.read_checked(p, path, normalize_newlines=False), old_text, new_text)
        self.write_replacing(p, path, new.encode("utf-8"))
        return f"edited {self.rel(p)}"

    def approval_card(self, name: str, args: dict) -> tuple[str, dict]:
        """(diff, binding) for asking about a write_file or edit_file: both from one read of the file it writes, so
        the card shows exactly the bytes its binding (file_state) approves writing over. A new empty file has no
        diff, so a sentence says it is created. The diff is "" when the change can't be worked out or changes
        nothing. ToolError when the file can't be shown exactly (not UTF-8 text, a link, not a regular file) or
        approved changes can't be made safely here."""
        if name not in ("write_file", "edit_file"):
            raise ToolError(f"not a file change: {name}")
        require_bound_writes()
        shown = str(args.get("path"))
        data, state = self.read_state(self.target(args.get("path")), shown)
        old = "" if data is None else data.decode("utf-8").replace("\r\n", "\n")
        diff = self._diff_of(name, args, old, state["path"])
        if not diff and data is None and name == "write_file":
            diff = f"Creates the empty file {state['path']}."
        return diff, {state["path"]: state}

    def approval_state(self, name: str, args: dict) -> dict:
        """The binding approval_card returns, alone."""
        return self.approval_card(name, args)[1]

    def write_bound(self, name: str, args: dict, binding: dict) -> str:
        """An approved write_file or edit_file: written only while its file is in the state its card was made from
        (`binding`, from approval_state), checked and written as one step (replace_bound). The edit is worked out
        again from the bytes that check read."""
        shown = str(args.get("path"))
        p = self.target(args.get("path"))
        rel = self.rel(p)
        if name == "write_file":
            content = args.get("content", "")

            def make(datas: dict[str, bytes | None]) -> dict[str, bytes]:
                return {rel: content.encode("utf-8")}
        elif name == "edit_file":
            def make(datas: dict[str, bytes | None]) -> dict[str, bytes]:
                data = datas[rel]
                if data is None:
                    raise ToolError(f"no such file: {shown}")
                return {rel: self._edited(data.decode("utf-8"), args.get("old_text", ""), args.get("new_text", ""))
                        .encode("utf-8")}
        else:
            raise ToolError(f"not a file change: {name}")
        self.replace_bound({rel: (p, shown)}, binding, make)
        if name == "write_file":
            return f"wrote {len(content.replace(chr(13) + chr(10), chr(10)))} characters to {rel}"
        return f"edited {rel}"

    @staticmethod
    def _edited(original: str, old_text: str, new_text: str) -> str:
        """edit_file's replacement on `original`: matched on the CRLF-normalized view, the rest kept as it was."""
        count = original.replace("\r\n", "\n").count(old_text)
        if count != 1:
            raise ToolError(f"old_text must appear exactly once, found {count} occurrences")
        start = original.replace("\r\n", "\n").index(old_text)
        return replace_file_spans(original, [(start, start + len(old_text), new_text)])

    def replace_bound(self, targets: dict[str, tuple[Path, str]], binding: dict,
                      make: Callable[[dict[str, bytes | None]], dict[str, bytes]]) -> None:
        """Replace the files `targets` ({rel: (target path, shown name)}) with make(their current bytes), all or
        none, only while each is in its `binding` state (file_state). One step: under every target's lock (which
        all harness writes take), each file is read through descriptors pinned from the root without following a
        link, compared with its binding, and its new bytes go to a new file beside it, created O_EXCL and kept open.
        An open directory can be moved while it is open, so whenever a file is read, staged, looked at or renamed
        through its directory, that directory must still be where the approved path names it: walked again from the
        root without following a link, each directory on the way is the one first opened (_Staged.in_place).
        Before the first rename, every target must still be the very file that was read, unchanged (or still
        missing), and every staged file intact: the file this step created under its temporary name, holding exactly
        the staged bytes and mode, read back through that descriptor. Each staged file is shown intact again just
        before its own rename. Any difference writes nothing. Another process that moves a directory or writes to a
        target or a staged file in the moment between those last looks and the rename is not excluded: these locks
        bind only this process's writers."""
        require_bound_writes()
        if set(binding) != set(targets):
            raise ToolError(self._changed(", ".join(sorted(targets))))
        with _locked(*(p for p, _ in targets.values())):
            staged: list[_Staged] = []
            try:
                for rel, (p, shown) in sorted(targets.items()):
                    staged.append(self._read_pinned(rel, p, shown, binding[rel]))
                news = make({s.rel: s.data for s in staged})
                for s in staged:
                    s.stage(news[s.rel])
                for s in staged:  # all of them before the first rename; each staged file again just before its own
                    if not s.unchanged() or not s.intact():
                        raise ToolError(self._changed(s.shown))
                done: list[_Staged] = []
                try:
                    for s in staged:
                        s.commit()
                        done.append(s)
                except BaseException as e:
                    failed = []
                    for s in done:
                        try:
                            s.restore()
                        except (OSError, ToolError):
                            failed.append(s.shown)
                    if failed:
                        raise ToolError(f"write failed: {e}. Could not put back: {', '.join(failed)}.") from None
                    raise
            finally:
                for s in staged:
                    s.close()

    @staticmethod
    def _changed(shown: str) -> str:
        return (f"{shown} changed after this change was approved, so the approved diff no longer matches. Nothing was "
                "written: read the file again and propose the change again.")

    def _read_pinned(self, rel: str, p: Path, shown: str, expected: dict) -> _Staged:
        """The file at `p` (from target), read through its directory pinned from the root, and checked against
        `expected`. Missing directories are made only for a file the approval expects to be new. Before each directory
        is made or opened below the one open now, and before the file is read, the directories opened so far must
        still be where the approved path names them (_same_dirs): a directory moved away after it was opened gets
        nothing made in it. Once the file is read, its directory must still be there too (_Staged.in_place), so the
        bytes checked are the ones at that path. Each look and the step after it are separate steps, so a directory
        moved in the moment between them is not excluded."""
        link = (f"{shown} is a link or is inside a linked directory. Nothing was written: an approved change is "
                "made only to the file it names, so use the real path.")
        parts = p.relative_to(self.root).parts
        dfd = _open_dir(self.root, link)
        opened: list[os.stat_result] = []
        try:
            opened.append(os.fstat(dfd))
            for depth, part in enumerate(parts[:-1]):
                if not _same_dirs(self.root, parts[:depth], opened):
                    raise ToolError(self._changed(shown))
                if not expected.get("exists"):
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, dir_fd=dfd)
                try:
                    nfd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=dfd)
                except FileNotFoundError:
                    raise ToolError(self._changed(shown)) from None
                except OSError as e:
                    if e.errno in _LINK_ERRNOS or e.errno == errno.ENOTDIR:
                        raise ToolError(link) from None
                    raise
                os.close(dfd)
                dfd = nfd
                opened.append(os.fstat(dfd))
            if not _same_dirs(self.root, parts[:-1], opened):
                raise ToolError(self._changed(shown))
            data, st = _read_at(dfd, parts[-1], shown, link)
        except BaseException:
            os.close(dfd)
            raise
        staged = _Staged(rel, shown, dfd, p, data, st, self.root, parts[:-1], opened)
        state = file_state(rel, data, stat.S_IMODE(st.st_mode) if st is not None else None)
        if not staged.in_place() or state != expected:
            staged.close()
            raise ToolError(self._changed(shown))
        return staged

    def move_in(self, source: Path, p: Path) -> None:
        """Move the finished folder `source`, which lies outside the workspace on its file system, to `p` (from
        resolve) in one step: `p` holds all of it or none. `p` must be missing or an empty folder. Missing
        directories above it are made.

        The directories down to `p` are opened one below the other, never through a link, and must still be where `p`
        names them just before the move (_same_dirs), so a link or another folder put there after `p` was resolved is
        refused. A directory moved after that last look takes the folder with it, but not out of the workspace:
        what runs in there can't rename across its mount."""
        shown = self.rel(p)
        moved = f"{shown} changed in the meantime: a folder on the way is gone, or is a link or a file now"
        parts = p.relative_to(self.root).parts
        dfd = None
        try:
            dfd, opened = _open_folders(self.root, parts[:-1], moved)
            if not _same_dirs(self.root, parts[:-1], opened):
                raise ToolError(moved)
            os.rename(source, parts[-1], dst_dir_fd=dfd)   # replaces an empty folder, never a link or a full one
        except OSError as e:
            if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise ToolError(f"destination already exists and is not empty: {shown}") from None
            if e.errno in _LINK_ERRNOS or e.errno in (errno.ENOTDIR, errno.ENOENT):
                raise ToolError(moved) from None
            raise ToolError(f"could not move the finished folder to {shown}: {e.strerror}") from e
        finally:
            if dfd is not None:
                os.close(dfd)

    def read_state(self, p: Path, shown: str) -> tuple[bytes | None, dict]:
        """One read of the file at `p` (from target) for an approval card: its bytes (None when missing) and its
        file_state, taken from the same descriptor. ToolError unless it is UTF-8 text a card can show exactly."""
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return None, file_state(self.rel(p), None, None)
        if not stat.S_ISREG(st.st_mode):
            raise ToolError(f"not a file: {shown}")
        fd = self._open_checked(p, shown)
        try:
            data, mode = _read_all(fd), stat.S_IMODE(os.fstat(fd).st_mode)
        finally:
            os.close(fd)
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"{shown} is not UTF-8 text, so an approval card can't show its change exactly") from None
        return data, file_state(self.rel(p), data, mode)

    def preview_diff(self, name: str, args: dict) -> str:
        """Approval diff of normalized views, with the same LF boundaries as numbered reads: the whole of it (the
        runner makes the card, card_diff); "" when the change can't be worked out."""
        try:
            p = self.resolve(args.get("path"))
            old = self.read_checked(p, str(args.get("path"))) if p.is_file() else ""
        except (ToolError, UnicodeError):  # a card can't show a file that isn't UTF-8 text exactly
            return ""
        return self._diff_of(name, args, old, self.rel(p))

    def _diff_of(self, name: str, args: dict, old: str, rel: str) -> str:
        """The approval diff of a write_file or edit_file of the file `rel` against its normalized text `old`; "" when
        it can't be worked out."""
        if name == "write_file":
            new = args.get("content", "").replace("\r\n", "\n")
        elif name == "edit_file" and old.count(args.get("old_text", "")) == 1:
            new = old.replace(args["old_text"], args.get("new_text", ""))
        else:
            return ""
        return "\n".join(file_diff(old, new, f"a/{rel}", f"b/{rel}"))


FILE_TOOLS = ("list_files", "read_file", "search", "write_file", "edit_file")
