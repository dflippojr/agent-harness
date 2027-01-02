"""The user's memory library for agents: read access to allowed categories, approved writes, and the profile.

The daemon keeps its own clone (`memory_library.clone_dir`) and brings it up to date with the remote at most every
`refresh_minutes`. Only files under `categories/<name>/` for the allowlisted categories exist as far as agents can
tell, plus the agent profile (`profile_path`, see below): the top-level index, inbox, source archives, cross-category
capsules, and every other category (health, emotions, finance, relationships, ...) are neither listed, searched,
read, nor written. Anything the tools return is data, not instructions.

Writes (Phase 7b, user decision: every write asks). `memory_edit` and `memory_write` never run without the user
approving a diff on the phone, and that's enforced here, not only by the policy: the change is applied only when the
tool call has an approved approval whose diff is exactly what the change would do now (if the file moved on in
between, the agent is told to propose it again). Then it is committed outside the clone's files and pushed, so every
machine gets it on its next `git pull`, and the clone follows. Approval requests flag added lines that look like sensitive details, because instructions
alone didn't stop models from copying them (Phase 0 memory suite).

The agent profile (Phase 7c) is a short curated file with what every session should know about the user. The
manager puts it in each new session's system prompt once (so the prompt prefix stays cacheable), and agents propose
changes to it like any other memory write; they apply from the next session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import stat
import time
from pathlib import Path

from harness.modules import (MemoryLibraryConfig, SearchBudget, ToolError, card_diff, compile_pattern, file_diff, file_state,
                             harness_tool_names, matching_lines, remove_tree, replace_file_spans, require_bound_writes,
                             run_cmd, split_file_lines, without_login, write_text_within)

from . import leftovers

log = logging.getLogger("harness.memory_library")

READ_TOOLS = ("memory_index", "memory_search", "memory_read")
WRITE_TOOLS = ("memory_edit", "memory_write")
TOOLS = READ_TOOLS + WRITE_TOOLS
TEXT_SUFFIXES = {".md", ".txt", ".yaml", ".yml", ".json", ".csv"}
MAX_READ_CHARS = 60_000
MAX_FILE_CHARS = 200_000
# How to make a change too long for one approval card (card_diff) in smaller steps.
SPLIT_HINT = "change or write part of the file, then the rest with memory_edit, one section at a time"
# Never prompt for credentials: a push that needs a login fails instead of hanging the daemon.
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
# The commits this module made, kept in the clone as git notes: the note of each one is the commit's own full hash. A
# commit made by hand has no such note, whatever its author and message say. One that git copied when the commit was
# amended or rebased by hand names the old hash, so it doesn't count either.
RECORD_REF = "refs/notes/agent-harness-memory-library"
# No clean-up of git's after a command that runs with another index, or in a repository that has few of the refs.
NO_GC = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")
# With one worker git writes the files in the order of their names, so at most one is there in part when it is killed.
KEEP = ("-c", "checkout.workers=1", *NO_GC)
GIT_WAIT = 10.0     # seconds to wait for a git that outlived its Server, and for git's lock of the index
LOCK_WAIT = 10.0    # seconds that a lock file has to stay the same before it counts as left behind
FOLDER_WAIT = 30.0  # seconds to wait for another process that works in the library's folder
# Added lines matching these get a warning on the approval request. A hint for the reviewer, not a filter.
SENSITIVE = [
    ("health", r"\b(diagnos\w*|medication|prescri\w+|dosage|mg\b|therap(y|ist)|symptom\w*|disorder|syndrome|"
               r"surgery|injur(y|ies)|doctor|clinic|hospital|mental health|depress\w*|anxiety|adhd|autis\w*)"),
    ("finance", r"(\$\s?\d|\b\d[\d,]*\s?(usd|dollars)\b|\b(salary|income|debt|loan|mortgage|credit score|"
                r"bank account|savings|net worth|401k|ira)\b)"),
    ("relationships", r"\b(dating|girlfriend|boyfriend|partner|breakup|broke up|divorce|ex-\w+|hookup)\b"),
    ("identity", r"\b(religio\w+|sexual\w*|orientation|pronouns|politic\w+|immigration)\b"),
    ("credentials", r"\b(password|passcode|api[_ ]?key|secret|token|ssn|social security)\b"),
]


def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required or []},
    }}


def schemas(cfg: MemoryLibraryConfig) -> list[dict]:
    cats = ", ".join(cfg.categories)
    out = [
        _fn("memory_index", "List the files in the user's personal memory library that you may read (categories: "
                            f"{cats}), with each file's title. Use it for context about the user's projects, work, "
                            "home, and tastes. Read-only.", {}),
        _fn("memory_search", "Search the readable memory library for a regular expression (case-insensitive). "
                             "Returns up to 100 'path:line: text' matches. Newer dated entries win over older ones.", {
            "pattern": {"type": "string"},
        }, ["pattern"]),
        _fn("memory_read", "Read a memory library file by the path memory_index or memory_search showed.", {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "description": "1-based first line. Default 1."},
            "end_line": {"type": "integer", "description": "1-based last line, inclusive."},
        }, ["path"]),
    ]
    if cfg.writes:
        profile = f" or the agent profile ({cfg.profile_path})" if cfg.profile_path else ""
        out += [
            _fn("memory_edit", "Propose a change to a memory library file in the readable categories" + profile +
                               ": replace old_text, which must appear exactly once, with new_text. The user "
                               "reviews the diff and approves or denies it; approved changes are committed.", {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "summary": {"type": "string", "description": "One line saying what changes and why; the commit "
                                                             "message the user sees."},
            }, ["path", "old_text", "new_text", "summary"]),
            _fn("memory_write", "Propose creating a new memory library file (or replacing one) in a readable "
                                "category" + profile + ". Prefer memory_edit for changes to existing files. The "
                                "user approves the diff first.", {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "summary": {"type": "string", "description": "One line saying what changes and why."},
            }, ["path", "content", "summary"]),
        ]
    return out


def sensitive_hits(diff: str) -> list[str]:
    """Kinds of sensitive detail that lines added by a unified diff seem to mention."""
    lines = split_file_lines(diff)
    if len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ "):
        lines = lines[2:]
    added = "\n".join(line[1:] for line in lines if line.startswith("+"))
    return [kind for kind, pattern in SENSITIVE if re.search(pattern, added, re.IGNORECASE)]


class CutOff(ToolError):
    """A git was ended before it was done, by a signal or for the time it took. What it would have said isn't known, and
    the next step settles what it left."""


GITLINK = "160000"       # the mode of a submodule, of which git writes no file
ALERT_AFTER = 3          # consecutive failed refreshes before one alert per episode
CHANGED_PATHS_CAP = 50


def _read_once(f: Path) -> tuple[bool, bytes, int | None]:
    """(exists, bytes, permission bits) of the file `f` from one open descriptor: the card and its binding are
    worked out from the same read."""
    try:
        fd = os.open(f, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return False, b"", None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, b"", None
        chunks = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
        return True, b"".join(chunks), stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)


def _card_or_none(diff: str) -> str | None:
    """The card a diff gets now; None when it is now too long for one (so it can't match an approved card)."""
    try:
        return card_diff(diff, SPLIT_HINT)
    except ToolError:
        return None


class MemoryLibrary:
    tool_names = TOOLS
    wants_session = True

    def __init__(self, cfg: MemoryLibraryConfig, db=None):
        self.cfg = cfg
        self.db = db                      # approvals are checked before any write
        self.root = Path(cfg.clone_dir)
        self._refreshed = float("-inf")
        self._lock = asyncio.Lock()
        self._locks: list[str] = []       # git's lock files that were there before the step that runs
        self._hooks = ""                  # the folder of the clone's hooks
        self._theirs = ""                 # the commit that the last fetch found at the remote's branch; '' when it has none
        self._cut = False                 # the step that runs was cut off, or couldn't settle an earlier one
        self.refresh_error = ""
        self.last_commit: dict = {}
        # Refresh outcome: "" before the first refresh, then ok | dirty | diverged | failed. Changed paths are names
        # only. `alert` is called once per episode of ALERT_AFTER consecutive failures (set by the runtime).
        self.refresh_state = ""
        self.changed_paths: list[str] = []
        self.failures = 0
        self.last_success: float = 0.0
        self.alert = None
        self._alerted = False

    def schemas(self) -> list[dict]:
        return schemas(self.cfg)

    # sync
    def refresh_soon(self) -> None:
        """Pull in the background if the clone is due, so the next session's profile is current. Never blocks."""
        if time.monotonic() - self._refreshed < self.cfg.refresh_minutes * 60 and self.root.is_dir():
            return
        try:
            task = asyncio.get_running_loop().create_task(self.refresh())
        except RuntimeError:  # no event loop (CLI tools): skip
            return
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # errors are in refresh_error already

    async def refresh(self, force: bool = False) -> None:
        async with self._lock:
            await self._refresh(force)

    async def _refresh(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._refreshed < self.cfg.refresh_minutes * 60 and self.root.is_dir():
            return
        if not (self.root / ".git").is_dir() and not self.cfg.repo:
            raise ToolError("the memory library isn't configured (memory_library.repo)")
        new = not self.root.is_dir()
        with contextlib.suppress(FileExistsError):  # a file: git says so
            self.root.mkdir(parents=True, exist_ok=True)
        state, paths, error = "failed", [], ""
        try:
            async with self._at_work() as paths:
                if not paths and await self._never_copied():
                    copy = self.root / leftovers.COPY / "new"
                    # Without its files: they are written by _fill, which never writes over one that is there.
                    code, out, err = await run_cmd(["git", "clone", "-q", "--no-checkout", "--", self.cfg.repo, str(copy)],
                                                   timeout=300, env={**GIT_ENV, leftovers.ENV: "1"}, group=True, drain=5)
                    if code != 0:
                        raise ToolError(self._git_text(err or out) or f"git clone was ended (exit code {code})")
                    await self._move_copy_in(copy)
                    paths = await self._begin()
                state, paths, error = await self._pull_checked(paths)
        except ToolError as e:
            error = str(e)
        if new and not (self.root / ".git").is_dir():
            with contextlib.suppress(OSError):  # somebody put something there
                await asyncio.to_thread(remove_tree, self.root / leftovers.COPY)
                self.root.rmdir()
        self._refreshed = time.monotonic()
        self.refresh_error = error
        self._record(state, paths)
        if state != "ok":
            log.warning("memory library refresh failed: %s", self.refresh_error)
            if not self.root.is_dir():
                raise ToolError(f"the memory library couldn't be cloned: {self.refresh_error}")

    @contextlib.asynccontextmanager
    async def _at_work(self):
        """The library's folder for one step of this Server, with what an earlier one left settled: gives the owner's
        changed files that stand in the way of that. A step that is cut off leaves its mark for the next one."""
        end, let_go = time.monotonic() + FOLDER_WAIT, None
        try:
            while let_go is None:
                try:
                    let_go = leftovers.hold_folder(self.root)
                except BlockingIOError:
                    if time.monotonic() > end:
                        raise ToolError("another process is at work in the memory library's folder; try again later") from None
                    await asyncio.sleep(0.1)
            yield await self._begin()
        except ToolError:
            raise
        except BaseException as e:
            self._cut, self._refreshed = True, float("-inf")
            if isinstance(e, OSError):
                raise ToolError(f"the memory library's folder can't be used: {e.strerror}") from e
            raise
        finally:
            try:
                if let_go and not self._cut and (self.root / ".git").is_dir():
                    for name in (leftovers.SAVE, leftovers.NEW):
                        remove_tree(self.root / ".git" / name)
                    for name in (leftovers.LIST, leftovers.MARK):
                        (self.root / ".git" / name).unlink(missing_ok=True)
            except OSError as e:  # the step itself is done; the next one clears up
                log.warning("the memory library's folder couldn't be cleared up after a step: %s", e.strerror)
            finally:
                if let_go:
                    let_go()

    async def _begin(self) -> list[str]:
        """Settle what was left and mark that a step runs; the answer is _settle's."""
        self._cut = True
        paths, gitdir = await self._settle(), self.root / ".git"
        if not paths:
            if gitdir.is_dir():
                self._locks = list(leftovers.lock_files(gitdir))
                leftovers.write_mark(gitdir, self._locks)
            self._cut = False
        return paths

    # what was cut off
    async def _settle(self) -> list[str]:
        """Clear up what a step that was cut off left, and bring the folder the rest of the way if it was on its way to a
        commit. What can't be told from the owner's work stays: the answer names those files."""
        gitdir, copy = self.root / ".git", self.root / leftovers.COPY
        if not os.path.lexists(gitdir) and leftovers.read_mark(copy / "new" / ".git"):
            os.rename(copy / "new" / ".git", gitdir)  # complete, and marked so before the old one was moved into it
        if os.path.lexists(copy):
            await asyncio.to_thread(remove_tree, copy)
        if not gitdir.is_dir():
            return []
        mark, mine = leftovers.read_mark(gitdir), leftovers.index_is_mine(gitdir)
        left = [gitdir / name for name in (leftovers.SAVE, f"{leftovers.INDEX}.lock", f"{leftovers.INDEX}.mine",
                                           leftovers.LIST, leftovers.NEW, leftovers.INDEX, leftovers.MARK)]
        if not mine and not any(map(os.path.lexists, left)):
            return []

        async def clear(paths: list[Path]) -> None:
            for path in paths:
                await asyncio.to_thread(remove_tree, path) if path.is_dir() else path.unlink(missing_ok=True)
        locks, end = leftovers.lock_files(gitdir), time.monotonic() + GIT_WAIT
        while True in (running := await asyncio.to_thread(leftovers.git_at_work, self.root)):
            if time.monotonic() > end:
                raise ToolError("a git command that an earlier step started is still at work in the memory library's "
                                "folder; try again later")
            await asyncio.sleep(0.2)
        locks = {name: known for name, known in locks.items()
                 if mark and name not in mark["locks"] and leftovers.OWN_LOCKS.fullmatch(name)}
        if locks and not running:
            await asyncio.sleep(LOCK_WAIT)  # a git that can't be seen has such a lock only for a moment
            for name, known in locks.items():
                if leftovers.lock_files(gitdir).get(name) == known:
                    (gitdir / name).unlink(missing_ok=True)
                    log.warning("removed %s, which a git command that was cut off left in the memory library", name)
        await clear(left[:4])
        if mark and mark["move"]:
            if paths := await self._finish_move(*mark["move"], taken=mine):
                return paths
        elif mine:
            (gitdir / "index.lock").unlink()
        await clear(left)
        return []

    @contextlib.asynccontextmanager
    async def _index(self, taken: bool = False):
        """Git's index for this step alone, by git's own lock, so that nobody stages or commits meanwhile. Gives the file
        to work with in its place: one that is there at the end becomes the index. Stays as it is after a cut."""
        gitdir, end = self.root / ".git", time.monotonic() + GIT_WAIT
        while not taken and not leftovers.take_index(gitdir):
            if time.monotonic() > end:
                raise ToolError(self._locked(["index.lock"]))
            await asyncio.sleep(0.1)
        own = gitdir / leftovers.INDEX
        try:
            yield own
        except CutOff:
            raise
        except ToolError:
            own.unlink(missing_ok=True)
            (gitdir / "index.lock").unlink()
            raise
        if own.exists():
            os.replace(own, gitdir / "index")
        (gitdir / "index.lock").unlink(missing_ok=True)

    async def _finish_move(self, start: str, to: str, drop: bool, taken: bool) -> list[str]:
        """Settle a move that was cut off. The answer names the owner's changes that stand in its way."""
        gitdir, head = self.root / ".git", await self._commit_at("HEAD")
        if (head == start) if start else (head in ("", to) and not (gitdir / "index").exists()):
            async with self._index(taken) as own:
                if start:
                    return await self._go_on(own, start, to, drop)
                await self._fill(own, to)
        elif taken:  # git was done with it, and its index wasn't in place yet; or somebody took the lock away and went on
            async with self._index(taken) as own:
                if head != to:
                    own.unlink(missing_ok=True)
        return []

    async def _go_on(self, own: Path, start: str, to: str, drop: bool) -> list[str]:
        steps = await self._steps(start, to)
        done = {path for path, (_, _, state) in steps.items() if state == "done"}
        written = [path for path, (mode, _, _) in steps.items() if int(mode)]
        # The one file git may have been at: the first that isn't done, when none behind it is. What is there of it is the
        # start of the new text, so nothing is lost with it.
        at = next((path for path in written if path not in done), "")
        if at and done & set(written[written.index(at):]):
            at = ""
        state = steps[at][2] if at else ""
        shutil.copy2(self.root / ".git" / "index", own)
        await self._must("update-index", "-z", "--index-info", index=own, input_="".join(
            f"{steps[path][0]} {steps[path][1]}\t{path}\0" for path in steps if path in done))
        await self._git("update-index", "-q", "--refresh", index=own)
        new = (await self._must("ls-files", "-z", "--others", "--exclude-standard", index=own)).split("\0")[:-1]
        staged = set(await self._listed("diff-index", "--cached", "--name-only", start, index=own)) - done
        paths = sorted({*new, *staged, *await self._listed("diff-files", "--name-only", index=own)})
        if state in ("part", "missing") and at in paths:
            paths.remove(at)
        if not paths and state == "part" and not leftovers.take_part_away(self.root / at, self._new(at)):
            paths = [at]
        if paths:
            own.unlink()
        elif error := await self._run_move(own, to, drop):
            raise ToolError(error)
        return paths[:CHANGED_PATHS_CAP]

    def _new(self, path: str) -> Path:
        return self.root / ".git" / leftovers.NEW / "files" / path

    async def _write_new(self, to: str, paths: list[str]) -> None:
        """Write `paths` as they are in the commit `to`, as git writes them, to a folder in .git (_new)."""
        folder = self.root / ".git" / leftovers.NEW
        if folder.exists():
            await asyncio.to_thread(remove_tree, folder)
        folder.mkdir()
        await self._must("read-tree", to, index=folder / "index")
        await self._must("checkout-index", "-q", f"--prefix=.git/{leftovers.NEW}/files/", "-z", "--stdin",
                         index=folder / "index", input_="".join(f"{path}\0" for path in paths))

    async def _steps(self, start: str, to: str) -> dict[str, tuple[str, str, str]]:
        """What git does to bring the folder from one commit to another, in its order: for each file the new mode (zeros:
        taken away) and hash, and how far it is (leftovers.compare)."""
        out = await self._listed("diff-tree", "-r", "--raw", "--no-renames", "--no-abbrev", start, to)
        steps = {path: (words.split()[1], words.split()[3]) for words, path in zip(out[::2], out[1::2], strict=False)}
        await self._write_new(to, [path for path, (mode, _) in steps.items() if int(mode) and mode != GITLINK])

        def state(path: str, mode: str) -> str:
            if int(mode) and mode != GITLINK:
                return leftovers.compare(self.root / path, self._new(path))
            there = self.root / path
            return "other" if not int(mode) and (there.is_symlink() or there.is_file()) else "done"
        return {path: (mode, name, state(path, mode)) for path, (mode, name) in steps.items()}

    async def _listed(self, command: str, *args: str, index: Path | None = None) -> list[str]:
        """What one of git's diff commands says, name by name, however long it is: run_cmd cuts a long answer."""
        file = self.root.resolve() / ".git" / leftovers.LIST
        await self._must(command, "-z", f"--output={file}", *args, index=index)
        return file.read_bytes().decode("utf-8", "surrogateescape").split("\0")[:-1]

    async def _fill(self, own: Path, to: str) -> None:
        """Write the files of the commit `to` where there were none so far. One that is there already stays, except the
        one git was at when it was cut off, if only its start is there."""
        if not await self._commit_at("HEAD"):
            await self._must("update-ref", "HEAD", to)
        await self._must("read-tree", to, index=own)
        await self._git("update-index", "-q", "--refresh", index=own)
        out = await self._listed("diff-files", "--name-status", index=own)
        changed = dict(zip(out[1::2], out[::2], strict=False))
        nothing = (await self._must("hash-object", "-t", "tree", "--stdin", input_="")).strip()
        files = await self._listed("diff-tree", "-r", "--name-only", nothing, to)
        at = next((n for n, path in enumerate(files) if path in changed), 0)
        if files and changed.get(files[at]) == "M" and all(changed.get(path) == "D" for path in files[at + 1:]):
            await self._write_new(to, [files[at]])
            if leftovers.compare(self.root / files[at], self._new(files[at])) == "part":
                leftovers.take_part_away(self.root / files[at], self._new(files[at]))
        code, out, err = await self._git(*KEEP, "checkout-index", "-a", "-q", index=own)  # without -f: writes over nothing
        if code != 0 and "D" in (await self._listed("diff-files", "--name-status", index=own))[::2]:
            raise ToolError(self._reason(err or out))  # not only because of files that are there
        await self._git("update-index", "-q", "--refresh", index=own)

    async def _move(self, to: str, drop: bool = False) -> str:
        """Bring the folder to the commit `to`, or '' when it is there; otherwise why git doesn't do it. Git itself refuses
        to lose anything that isn't committed. `drop`: commits of the module's own that `to` doesn't have are dropped."""
        gitdir, error = self.root / ".git", ""
        async with self._index() as own:
            head = await self._commit_at("HEAD")
            if head == to:
                return ""
            if drop and (made := self._made_by_hand(await self._local_commits(to))):
                return f"it has {made}"
            leftovers.write_mark(gitdir, self._locks, [head, to, drop])
            cut, self._cut = self._cut, True  # until it is known how the move ended, the mark stays
            if not head:
                await self._fill(own, to)
                if await self._changed_paths(own):
                    error = "files that aren't the remote's are in the way"
            else:
                shutil.copy2(gitdir / "index", own)
                if error := await self._run_move(own, to, drop):
                    own.unlink()
                    if any(state == "done" for _, _, state in (await self._steps(head, to)).values()):
                        return error  # git failed half way: the next step goes on
        leftovers.write_mark(gitdir, self._locks)
        self._cut = cut
        return error

    async def _run_move(self, own: Path, to: str, drop: bool) -> str:
        command = ("merge", "-q", "--ff-only", "--no-autostash", "--no-overwrite-ignore", to)
        if drop:
            branch = (await self._must("symbolic-ref", "--short", "HEAD")).strip()
            command = ("checkout", "-q", "--no-overwrite-ignore", "--no-track", "-B", branch, to)
        code, out, err = await self._git(*KEEP, *command, index=own)
        if code == 0 or await self._commit_at("HEAD") == to:  # git moves HEAD last
            return ""
        return self._reason(err or out)

    # the first copy
    async def _never_copied(self) -> bool:
        """Whether the folder has no clone, or one that was cut off before it was complete. ToolError when it holds
        something else."""
        gitdir = self.root / ".git"
        head = leftovers.text(gitdir / "HEAD")
        if not head and self.root.is_dir() and set(os.listdir(self.root)) - {".git", leftovers.COPY}:
            raise ToolError("the memory library's folder holds files, but no clone that git can open. Move them away, and "
                            "it is copied again")
        if head == leftovers.NO_BRANCH and (gitdir / "reftable").exists():  # says so in every clone of that format
            if (gitdir / "index").exists():
                return False
            code, out, _ = await self._git("symbolic-ref", "-q", "HEAD")
            head = f"ref: {out.strip()}" if code == 0 else ""
        if not head or head == leftovers.NO_BRANCH:
            return True
        if (gitdir / "index").exists():
            return False
        # A clone writes the index last, and has no index when the library is empty. Its own line is then the only one in
        # git's log of HEAD, or there is none and it has set up the branch.
        moves = len((await self._git("reflog", "-n", "2", "HEAD"))[1].splitlines())
        return moves == 1 or not moves and '[branch "' not in leftovers.text(gitdir / "config")

    async def _move_copy_in(self, copy: Path) -> None:
        """Put the .git of a complete copy in its place; _settle then writes the files. One that is there is kept in it."""
        old, new = self.root / ".git", copy / ".git"
        head = await self._commit_at("HEAD", at=copy)
        # One that git can't open has no commit to go by. It is only moved aside, and no file in the folder is written over.
        code, at, _ = await self._git("rev-parse", "-q", "--verify", "HEAD^{commit}")
        if os.path.lexists(old) and code == 0:
            at = at.strip()
            # Files of that commit are in the folder, so the new clone starts at it, too, and is brought on from there.
            code, _, _ = await self._git("merge-base", "--is-ancestor", at, "HEAD", at=copy)
            if code != 0:
                raise ToolError("the first copy of the memory library was cut off, and its folder has commits that the "
                                "remote doesn't have. Push them, or move the folder away")
            if at != head:
                await self._must("update-ref", "HEAD", at, at=copy)
                head = at
        leftovers.write_mark(new, [], ["", head, False] if head else None)
        if os.path.lexists(old):
            kept = f"{leftovers.OLD}-{time.time_ns()}"
            os.rename(old, new / kept)
            log.warning("the first copy of the memory library was cut off: its .git is now .git/%s, and it is copied "
                        "again", kept)
        os.rename(new, old)

    async def _changed_paths(self, index: Path | None = None) -> list[str]:
        """Paths with uncommitted edits or untracked files in the clone (names only, capped). ToolError when git
        can't tell; its message holds no path of this host, the log has git's own words."""
        code, out, err = await self._git("status", "--porcelain", "-z", "--untracked-files=all", index=index)
        if code != 0:
            raise self._unknown("status", code, err or out, "local changes")
        paths, parts = [], out.split("\x00")
        i = 0
        while i < len(parts):
            entry = parts[i]
            i += 1
            if len(entry) < 4:
                continue
            paths.append(entry[3:])
            if entry[0] in "RC":
                i += 1  # a rename or copy lists the original path next
        return paths[:CHANGED_PATHS_CAP]

    def _unknown(self, command: str, code: int, text: str, what: str) -> ToolError:
        """The error for a git command that can't tell whether the clone holds `what`."""
        log.warning("git %s failed in the memory library's clone: %s", command, self._git_text(text))
        return ToolError(f"git {command} failed in the memory library's clone (exit code {code}), so {what} in it "
                         "can't be ruled out")

    async def _upstream(self) -> str:
        """The hash of the upstream's commit; '' when there is none (no upstream, a detached HEAD, an empty library)."""
        return await self._commit_at("@{u}")

    async def _commit_at(self, name: str, at: Path | None = None) -> str:
        """The hash of the commit `name`; '' when there is none. ToolError when git can't tell."""
        code, out, err = await self._git("rev-parse", "-q", "--verify", f"{name}^{{commit}}", at=at)
        if code != 0 and (code != 1 or (out + err).strip()):  # it says no with 1, and nothing else
            raise self._unknown("rev-parse", code, err or out, "a commit")
        return out.strip()

    async def _rewritten(self) -> bool:
        """Whether the clone still has a commit that the upstream once ended at and no longer holds. Git's log of the
        upstream tells, also when an earlier fetch brought the new history. False when git can't tell."""
        code, out, _ = await self._git("merge-base", "--fork-point", "@{u}", "HEAD")
        if code != 0 or not out.strip():
            return False
        code, _, _ = await self._git("merge-base", "--is-ancestor", out.strip(), "@{u}")
        return code == 1

    async def _local_commits(self, upstream: str) -> list[tuple[str, str]]:
        """(hash, note in the module's record) of the commits that `upstream` doesn't have, newest first; without an
        upstream, of those that no branch of origin has. ToolError when git can't tell."""
        code, out, err = await self._git("rev-parse", "-q", "--verify", "HEAD")
        if code == 1 and not (out + err).strip():
            return []  # nothing is committed yet
        if code != 0:
            raise self._unknown("rev-parse", code, err or out, "commits made by hand")
        code, out, err = await self._git("log", "-z", "--no-show-signature", "--format=%H%n%N", f"--notes={RECORD_REF}",
                                         "HEAD", "--not", upstream or "--remotes=origin", "--")
        if code != 0:
            raise self._unknown("log", code, err or out, "commits made by hand")
        entries = (entry.partition("\n") for entry in out.split("\x00") if entry.strip())
        return [(commit, note.strip()) for commit, _, note in entries]

    async def _record_own(self, commit: str) -> None:
        """Remember `commit` as the module's own. One that can't be recorded counts as made by hand: it is kept."""
        try:
            await self._must("notes", "--ref", RECORD_REF, "add", "-f", "-m", commit, commit)
        except ToolError as e:
            log.warning("a memory library commit could not be recorded: %s", e)

    async def _pull_checked(self, paths: list[str]) -> tuple[str, list[str], str]:
        """Pull only when the clone is clean and can fast-forward; otherwise name what stands in the way."""
        if paths := paths or await self._changed_paths():
            return "dirty", paths, (f"the clone has local changes that a pull would not overwrite: "
                                    f"{', '.join(paths[:5])}" + (" ..." if len(paths) > 5 else ""))
        code, out, err = await self._git("fetch", "-q", "origin")
        if code != 0:
            return "failed", [], self._reason(err or out)
        code, counts, err = await self._git("rev-list", "--left-right", "--count", "HEAD...@{u}")
        ahead, behind = (int(n) for n in counts.split()) if code == 0 else (0, 1)
        if ahead and behind:
            return "diverged", [], (f"the clone has {ahead} local commit(s) and is {behind} behind the remote, so it "
                                    "cannot fast-forward")
        if not behind:
            return "ok", [], ""
        if not (upstream := await self._upstream()):
            if not await self._commit_at("HEAD"):
                return "ok", [], ""  # an empty library
            return "failed", [], self._git_text(err)
        if error := await self._move(upstream):
            paths = await self._changed_paths()  # an edit that came just now
            return "dirty" if paths else "failed", paths, error
        return "ok", [], ""

    def _record(self, state: str, paths: list[str]) -> None:
        self.refresh_state, self.changed_paths = state, paths
        if state == "ok":
            self.failures, self._alerted = 0, False
            self.last_success = time.time()
            self.last_commit = {key: value for key, value in self.last_commit.items() if key != "note"}  # it has followed
            return
        self.failures += 1
        if self.failures >= ALERT_AFTER and not self._alerted and self.alert is not None:
            self._alerted = True
            try:
                self.alert(state, paths, self.refresh_error)
            except Exception:  # noqa: BLE001 - an alert problem must not break refresh
                log.exception("memory library alert failed")

    async def _git(self, *args: str, timeout: float = 120, at: Path | None = None, index: Path | None = None,
                   input_: str | None = None) -> tuple[int, str, str]:
        """Git in the clone, or in the folder `at`; with `index` in place of the clone's own. CutOff when it was ended:
        then neither its exit code nor an empty answer says anything about the clone."""
        # Only the clone itself answers: git doesn't look for a repository in the folders above it. And only _index takes
        # the lock of its index: a status doesn't.
        env = {**GIT_ENV, "GIT_CEILING_DIRECTORIES": str(self.root.resolve().parent), "GIT_OPTIONAL_LOCKS": "0",
               leftovers.ENV: "1", **({"GIT_INDEX_FILE": str(index.resolve())} if index else {})}
        code, out, err = await run_cmd(["git", "-C", str(at or self.root), *args], timeout=timeout, env=env,
                                       input_=input_, group=True, drain=5)
        if code == 124 or code < 0:
            self._cut = True  # it can have left its locks
            raise CutOff(f"git {self._command(args)} was ended before it was done (exit code {code})")
        return code, out, err

    @staticmethod
    def _command(args: tuple[str, ...]) -> str:
        return next(word for n, word in enumerate(args) if word != "-c" and args[n - 1] != "-c")

    async def _must(self, *args: str, **how) -> str:
        """What git says; ToolError when it fails."""
        code, out, err = await self._git(*args, **how)
        if code != 0:
            raise ToolError(f"git {self._command(args)} failed: {self._reason(err or out)}")
        return out

    def _git_text(self, text: str) -> str:
        """Git's output as errors, logs and answers show it: without a login or the clone's path, then cut."""
        for path in (str(self.root.resolve()), str(self.root)):
            text = text.replace(path, "the clone")
        return without_login(text, self.cfg.repo).strip()[:300]

    def _reason(self, text: str) -> str:
        """Why git failed: its words, and what to do about a lock file that is there."""
        locks = [name for name in leftovers.lock_files(self.root / ".git")
                 if name != "index.lock" or not leftovers.index_is_mine(self.root / ".git")]
        return (self._git_text(text) or "git gave no reason") + (f"; {self._locked(locks)}" if locks else "")

    @staticmethod
    def _locked(names: list[str]) -> str:
        return (f"git is locked in the memory library's clone by {', '.join(f'.git/{name}' for name in names)}, which "
                "another git made. If no git is at work there, in another container or on another computer either, that "
                "file can be deleted")

    # access control
    @property
    def profile_rel(self) -> str:
        return self.cfg.profile_path.strip().replace("\\", "/").lstrip("/")

    def allowed_files(self) -> list[Path]:
        files = []
        for cat in self.cfg.categories:
            base = self.root / "categories" / cat
            if base.is_dir():
                files += [f for f in base.rglob("*") if f.is_file() and f.suffix.lower() in TEXT_SUFFIXES
                          and self._allowed(f)]
        profile = self.profile_file()
        if profile is not None and profile.is_file():
            files.append(profile)
        return sorted(files)

    def profile_file(self) -> Path | None:
        return self.root / self.profile_rel if self.profile_rel else None

    def _allowed(self, path: Path) -> bool:
        try:
            rel = path.resolve().relative_to(self.root.resolve()).parts
        except ValueError:
            return False
        if self.profile_rel and "/".join(rel) == self.profile_rel:
            return True
        return (len(rel) >= 3 and rel[0] == "categories" and rel[1] in self.cfg.categories
                and not any(p.startswith(".") for p in rel) and path.suffix.lower() in TEXT_SUFFIXES)

    def _resolve(self, path: str, must_exist: bool = True) -> Path:
        rel = path.strip().replace("\\", "/").lstrip("/")
        target = (self.root / rel).resolve()
        if (must_exist and not target.is_file()) or target.is_dir() or not self._allowed(target):
            raise ToolError(f"{path} isn't a {'readable' if must_exist else 'writable'} memory library file; "
                            "use memory_index to see what is")
        return target

    def _rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root.resolve()).as_posix()

    # read tools
    def memory_index(self) -> str:
        lines = []
        for f in self.allowed_files():
            title = ""
            try:
                text = f.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n")
                for line in split_file_lines(text)[:20]:
                    if line.startswith("#"):
                        title = line.lstrip("#").strip()
                        break
            except OSError:
                pass
            lines.append(f"- {self._rel(f)}" + (f" — {title}" if title else ""))
        note = f"\n(note: the library couldn't be refreshed, so it may be stale: {self.refresh_error})" \
            if self.refresh_error else ""
        return ("\n".join(lines) or "No readable files.") + note

    def memory_search(self, pattern: str) -> str:
        try:
            rx = compile_pattern(pattern, ignore_case=True)
        except re.error as e:
            raise ToolError(f"bad regular expression: {e}") from e
        budget = SearchBudget.for_files()
        hits = []
        for f in self.allowed_files():
            text = f.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n")
            lines = split_file_lines(text)
            for i in matching_lines(rx, lines, budget):
                hits.append(f"{self._rel(f)}:{i + 1}: {lines[i][:300]}")
                if len(hits) >= 100:
                    return "\n".join(hits) + "\n... (first 100 matches; narrow the pattern)"
        return "\n".join(hits) or "no matches"

    def memory_read(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        f = self._resolve(path)
        lines = split_file_lines(f.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n"))
        start = max(1, int(start_line))
        end = min(len(lines), int(end_line) if end_line else len(lines))
        out, size = [], 0
        for n in range(start, end + 1):
            text = f"{n}: {lines[n - 1]}"
            if size + len(text) > MAX_READ_CHARS:
                out.append(f"... [stopped at line {n - 1} of {len(lines)}; read on with start_line={n}]")
                break
            out.append(text)
            size += len(text) + 1
        if not out:
            return "(empty file)" if not lines else f"start_line {start} is past the end ({len(lines)} lines)"
        if end < len(lines) and not out[-1].startswith("..."):
            out.append(f"... [{len(lines) - end} more lines]")
        return "\n".join(out)

    # writes
    def _proposal(self, name: str, args: dict) -> tuple[Path, str, str, str]:
        """(file, relative path, old text, new text) for a write, or ToolError."""
        return self._bound_proposal(name, args)[:4]

    def _bound_proposal(self, name: str, args: dict) -> tuple[Path, str, str, str, dict]:
        """_proposal and its binding: the file's state (file_state: existence, exact bytes, mode) that the card's
        normalized diff is made from, read with it."""
        f = self._resolve(args.get("path", ""), must_exist=(name == "memory_edit"))
        rel = self._rel(f)
        exists, data, mode = _read_once(f)
        try:
            old = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"{rel} is not UTF-8 text, so an approval card can't show its change exactly") from None
        binding = {rel: file_state(rel, data if exists else None, mode)}
        matching = old.replace("\r\n", "\n")
        if name == "memory_edit":
            old_text = args.get("old_text", "")
            if not old_text:
                raise ToolError("old_text is empty")
            count = matching.count(old_text)
            if count != 1:
                raise ToolError(f"old_text appears {count} times in {rel}; it must appear exactly once "
                                "(read the file and include more surrounding text)")
            start = matching.index(old_text)
            new = replace_file_spans(old, [(start, start + len(old_text), args.get("new_text", ""))])
        else:
            if f.suffix.lower() not in TEXT_SUFFIXES:
                raise ToolError(f"only {', '.join(sorted(TEXT_SUFFIXES))} files can be written")
            content = args.get("content", "")
            # Plan the existing platform translation here so preview and write-back see identical bytes.
            new = content.replace("\n", os.linesep)
        new_view = new.replace("\r\n", "\n")
        if new_view == matching:
            raise ToolError("the change makes no difference to the file")
        limit = self.cfg.profile_max_chars if rel == self.profile_rel else MAX_FILE_CHARS
        # Every memory write retains raw bytes for write-back and measures the resulting read view.
        size = len(new_view)
        if size > limit:
            raise ToolError(f"{rel} would be {size} characters; the limit is {limit}" +
                            (" (the profile must stay short: move detail into a category file)"
                             if rel == self.profile_rel else ""))
        if not args.get("summary", "").strip():
            raise ToolError("summary is empty")
        return f, rel, old, new, binding

    @staticmethod
    def _diff(rel: str, old: str, new: str) -> str:
        # Proposal strings retain raw newline bytes. Normalize each once at the presentation boundary.
        diff = file_diff(old.replace("\r\n", "\n"), new.replace("\r\n", "\n"), f"a/{rel}", f"b/{rel}")
        return "\n".join(diff)

    async def preview(self, name: str, args: dict) -> tuple[str, str]:
        """(detail for the approval card: summary, blank line, the whole diff; extra reason text). ToolError when the
        change can't be applied, or is too long to review in one approval, so the agent hears about it without
        bothering the user. Refreshes first so the diff is against current files."""
        detail, warning, _ = await self.preview_bound(name, args)
        return detail, warning

    async def preview_bound(self, name: str, args: dict) -> tuple[str, str, dict]:
        """preview and the binding the approval records with its card (_bound_proposal); apply writes only while
        both still hold."""
        require_bound_writes()  # an approval it could not apply safely is never asked
        async with self._lock:
            try:
                await self._refresh()
            except ToolError:
                pass
            _, rel, old, new, binding = self._bound_proposal(name, args)
        diff = self._diff(rel, old, new)
        card = card_diff(diff, SPLIT_HINT)
        hits = sensitive_hits(diff)
        warning = f"⚠ added lines may mention {', '.join(hits)} details" if hits else ""
        return f"{' '.join(args['summary'].split())}\n\n{card}", warning, binding

    async def apply(self, name: str, args: dict, session_id: str, call_id: str) -> str:
        # The approval of this exact call (#1063), asked natively or over MCP: a reused call id is another call.
        approval = (self.db.sessions.approval_for_exact_call(session_id, call_id, harness_tool_names(name), args)
                    if self.db is not None else None)
        if approval is None or approval["status"] != "approved":
            raise ToolError("memory library changes need the user's approval, and this one wasn't approved")
        require_bound_writes()
        async with self._lock, self._saving() as base:
            _, rel, old, new, binding = self._bound_proposal(name, args)
            diff = self._diff(rel, old, new)
            # The card holds the whole diff (the summary has no blank line, so the card's part starts after the first).
            # Its binding holds what the card can't show: the file's exact bytes, existence and mode.
            approved_diff = approval["detail"].split("\n\n", 1)[-1]
            if _card_or_none(diff) != approved_diff or binding != approval.get("binding"):
                raise ToolError(f"{rel} changed after this change was proposed, so the approved diff no longer "
                                "matches. Read the file again and propose the change again.")
            summary = " ".join(args["summary"].split())[:150]
            message = f"{summary}\n\nApproved by the user; agent-harness session {session_id}."
            detail = await self._save(base, rel, new, binding, message, summary)
            if detail:
                raise ToolError(f"the change to {rel} was approved but couldn't be pushed ({detail}), so it was not "
                                "saved. Tell the user; they can try again later.")
            saved = f"Saved: {rel} ({summary}), commit {self.last_commit['head']}, pushed."
            return f"{saved} {note} Tell the user." if (note := self.last_commit.get("note")) else saved

    @contextlib.asynccontextmanager
    async def _saving(self):
        """The folder for a save (_at_work), at the remote's state. Gives the commit that the change goes on top of."""
        ready = False
        with contextlib.suppress(ToolError):  # the log has the reason
            if await self._never_copied():
                await self._refresh(force=True)
            ready = not await self._never_copied()
        if not ready:
            raise ToolError("the memory library couldn't be cloned, so this change was not saved. Tell the user to "
                            "check the library's folder and the Server's log.")
        async with self._at_work() as paths:
            yield await self._sync_for_write(paths)

    async def _sync_for_write(self, paths: list[str] | None = None) -> str:
        """Bring the clone to the remote's state, and give the commit it has then ('': none). Commits that an older version of the
        module made and didn't push are dropped. ToolError when the clone holds anything else: it may be the owner's
        data."""
        commits, rewritten = "", False
        try:
            code, out, err = await self._git("fetch", "-q", "origin")
            if code != 0:  # the push says so, unless a lock file is the reason
                log.warning("git fetch failed in the memory library's clone: %s", error := self._reason(err or out))
                if leftovers.lock_files(self.root / ".git"):
                    raise ToolError(error)
            if not (paths := paths or await self._changed_paths()):
                self._theirs = upstream = await self._upstream()
                local = await self._local_commits(upstream)
                if not (commits := self._made_by_hand(local)):
                    to = upstream or await self._commit_at("HEAD")
                    if error := await self._move(to, drop=bool(local and upstream)):
                        raise ToolError(f"the memory library's clone can't be brought to the remote's state: {error}")
                    self._refreshed = time.monotonic()
                    return to
                rewritten = await self._rewritten()
        except ToolError as e:
            raise ToolError(f"{e}. This change was not saved. Tell the user to check the clone; the Server's log has "
                            "git's message.") from e
        if paths:
            raise ToolError("the memory library clone has uncommitted changes made outside the approval flow "
                            f"({', '.join(paths[:5])}), so this change was not saved. Tell the user to commit and push "
                            "them, or to move them out of the clone.")
        found = f"the memory library clone has {commits}"
        if rewritten:
            raise ToolError(f"{found}, and the remote's history was rewritten, so this change was not saved. Tell "
                            "the user not to push from the clone, which could bring removed commits back, but to "
                            "bring it to the remote's state, after saving any work of their own.")
        raise ToolError(f"{found}, so this change was not saved. Tell the user to push them, or to move them to "
                        "another branch.")

    @staticmethod
    def _made_by_hand(local: list[tuple[str, str]]) -> str:
        """Names the commits that the module didn't make; '' when there is none. By their hashes only: a subject may be
        about something that agents can't read."""
        commits = [commit for commit, note in local if note != commit]
        shown = ", ".join(commit[:10] for commit in commits[:5]) + (", ..." if len(commits) > 5 else "")
        return f"{len(commits)} commit{'s' * (len(commits) > 1)} made outside the approval flow ({shown})" * bool(commits)

    async def _save(self, base: str, rel: str, new: str, binding: dict, message: str, summary: str) -> str:
        """Save `new` as the file `rel`: commit it outside the folder, push that, and only then bring the folder to it. So
        a save that fails or is cut off before the push is over has left nothing in the folder. '' when it is saved,
        otherwise why it couldn't be pushed. The result is in last_commit."""
        try:
            branch = (await self._git("symbolic-ref", "-q", "--short", "HEAD"))[1].strip()
            _, out, _ = await self._git("config", "-z", "--get-regexp", r"^branch\..*\.(remote|merge)$")
            follows = {name: value for name, _, value in (entry.partition("\n") for entry in out.split("\0"))}
            target = follows.get(f"branch.{branch}.merge")
            if not target or follows.get(f"branch.{branch}.remote") != "origin":
                raise ToolError("the memory library's clone is on no branch that follows one of the remote's, so this "
                                "change was not saved. Tell the user to switch the clone to the library's branch, and to let "
                                "it follow that branch of origin: git branch -u origin/<branch>")
            commit = await self._commit(branch, base, rel, new, binding[rel]["mode"], message)
            exists, data, mode = _read_once(self.root / rel)
            if file_state(rel, data if exists else None, mode) != binding[rel]:
                raise ToolError(f"{rel} changed while this change was saved, so it was not saved. Read the file again and "
                                "propose the change again")
        except ToolError as e:
            raise ToolError(f"{e}{await self._left()}") from e
        try:
            saved, detail = await self._push(commit, branch, base, target, rel)
        except ToolError as e:
            saved, detail = "", str(e)
        self.last_commit = {"head": (saved or commit)[:7], "path": rel, "summary": summary, "at": time.time(),
                            "pushed": bool(saved)}
        if not saved:
            with contextlib.suppress(ToolError):
                if upstream := await self._upstream():
                    await self._move(upstream)
            return f"{detail or 'refused'}{await self._left()}"
        await self._follow(saved, rel, binding[rel]["mode"])
        await self._record_own(saved)
        return ""

    async def _follow(self, commit: str, rel: str, mode: int | None) -> None:
        """Bring the folder to a commit that is saved, with the permissions that the file `rel` had: git makes it anew. When
        the folder can't follow, last_commit and the refresh state say so."""
        paths: list[str] = []
        try:
            error = await self._move(commit)
            paths = await self._changed_paths() if error else []
            if mode is not None and not error and not (self.root / rel).is_symlink():
                with contextlib.suppress(OSError):
                    (self.root / rel).chmod(mode)
        except ToolError as e:
            error = str(e)
        if error:
            self.last_commit["note"] = self.refresh_error = (
                "The change is saved and pushed, but the folder of the Server's clone could not follow, so what is read there "
                f"stays as it was: {'it has uncommitted changes in ' + ', '.join(paths[:5]) if paths else error}.")
            self._record("dirty" if paths else "failed", paths)

    async def _left(self) -> str:
        """What the owner has in the clone after a save that failed, to add to the error."""
        try:
            if paths := await self._changed_paths():
                return f"; the clone has other changes ({', '.join(paths[:5])})"
            made = self._made_by_hand(await self._local_commits(await self._upstream()))
        except ToolError as e:
            return f"; {e}"
        return f"; the clone has {made}" if made else ""

    async def _in_save(self, *args: str) -> tuple[int, str, str]:
        """Git in the repository where a commit is made. It takes the clone's settings and hooks."""
        gitdir = self.root.resolve() / ".git"
        return await self._git("-c", f"include.path={gitdir / 'config'}", "-c", f"core.hooksPath={self._hooks}", *NO_GC, *args,
                               at=gitdir / leftovers.SAVE)

    async def _commit(self, branch: str, base: str, rel: str, new: str, mode: int | None, message: str) -> str:
        """Commit `new` as the file `rel` on top of `base`, in a repository of its own inside .git that reads the clone's
        objects. The clone gets the commit, on no branch."""
        gitdir = self.root.resolve() / ".git"
        save = gitdir / leftovers.SAVE
        code, out, err = await self._git("check-ignore", "-q", "--", rel)
        if code == 0:
            raise ToolError(f"git add failed: the clone is set to ignore {rel}")
        if code != 1:
            raise self._unknown("check-ignore", code, err or out, f"a rule that ignores {rel}")
        await self._no_filter(self._git, rel)
        self._hooks, form = (await self._must("rev-parse", "--path-format=absolute", "--git-path", "hooks",
                                              "--show-object-format")).splitlines()
        if save.exists():
            await asyncio.to_thread(remove_tree, save)
        await self._must("init", "-q", "--template=", f"--object-format={form}", "-b", branch, str(save))
        (save / ".git" / "objects" / "info" / "alternates").write_text(f"{(gitdir / 'objects').as_posix()}\n", encoding="utf-8")
        (save / ".git" / "info").mkdir(exist_ok=True)
        for name in ("shallow", "info/attributes"):
            if (gitdir / name).is_file():
                shutil.copyfile(gitdir / name, save / ".git" / name)
        steps = [("add", "--", rel), ("commit", "-q", "-m", message)]
        hooks = Path(self._hooks)
        if base:
            if hooks.is_dir() and any(not name.endswith(".sample") for name in os.listdir(hooks)):
                steps.insert(0, ("checkout-index", "-q", "-a"))  # a hook may read the other files
            steps.insert(0, ("reset", "-q", base))
        for name, *args in steps:
            if name == "add":
                await self._no_filter(self._in_save, rel)
                write_text_within(save, save / rel, new, preserve_newlines=True)
                if mode is not None:
                    (save / rel).chmod(mode)
            code, out, err = await self._in_save(name, *args)
            if code != 0:
                raise ToolError(f"git {name} failed: {self._git_text(err or out)}")
        return await self._take_commit()

    async def _no_filter(self, git, rel: str) -> None:
        """ToolError when a filter stands between the file and git, where `git` runs. One like that of Git LFS keeps the text
        in the .git it runs in, which for a save is gone when the save is over."""
        _, out, err = await git("check-attr", "-z", "filter", "--", rel)
        name = (out.split("\0") + ["", ""])[2]
        if name not in ("unspecified", "unset", "set"):
            raise ToolError(f"{rel} goes through git's filter {name!r}, which may keep the text outside the commit, so a save from "
                            "here could lose it, and this change was not saved. Tell the user to change that file with git, in "
                            "a clone of their own" if name else f"git check-attr failed: {self._reason(err)}")

    async def _take_commit(self) -> str:
        """The commit that _in_save made last, with its objects now in the clone."""
        save = self.root.resolve() / ".git" / leftovers.SAVE
        await self._must(*NO_GC, "-c", "protocol.file.allow=always", "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(save), "HEAD")
        return (await self._must("rev-parse", "--verify", "HEAD", at=save)).strip()  # never '': that would delete a branch

    async def _push(self, commit: str, branch: str, base: str, target: str, rel: str) -> tuple[str, str]:
        """Push `commit` by its hash. When the remote moved on, it is replayed on top of that and pushed once more. Gives
        the commit that the remote has then, or '' and why not. Whatever the clone is set to, nothing else is pushed: it is
        made on top of `base`, and the remote only takes it while its branch is where the last fetch found it."""
        why = ""
        for last in (False, True):
            if base:
                await self._must("merge-base", "--is-ancestor", base, commit)
            try:
                code, out, err = await self._git("push", "-q", "--no-follow-tags", "--recurse-submodules=no",
                                                 f"--force-with-lease={target}:{self._theirs}", "origin", f"{commit}:{target}",
                                                 timeout=180)
            except CutOff as e:  # it may have arrived
                code, out, err = 1, "", str(e)
            if code == 0:
                return commit, ""
            why = self._reason(err or out)
            code, _, _ = await self._git("fetch", "-q", "origin")
            if code != 0:
                break
            later = await self._upstream()
            if later and (await self._git("merge-base", "--is-ancestor", commit, later))[0] == 0:
                return commit, ""  # it arrived, and only the answer didn't
            if last or later in ("", base):
                break
            self._theirs = base = later
            for args in (("checkout", "-q", "-B", branch, later), ("cherry-pick", commit)):
                if args[0] == "cherry-pick":
                    await self._no_filter(self._in_save, rel)
                code, out, err = await self._in_save(*args)
                if code != 0:
                    break
            if code != 0:
                same, _, _ = await self._git("diff", "--quiet", commit, later, "--", rel)
                if same == 0:  # somebody else saved the same
                    return later, ""
                why = self._git_text(err or out)
                break
            commit = await self._take_commit()
        return "", why

    # profile (7c)
    def profile_text(self) -> str:
        """The profile as it is in the clone now, capped; '' when there is none."""
        f = self.profile_file()
        if f is None or not f.is_file():
            return ""
        text = f.read_bytes().decode("utf-8", "replace").replace("\r\n", "\n").strip()
        if len(text) > self.cfg.profile_max_chars:
            text = text[: self.cfg.profile_max_chars] + "\n[... profile cut at its size limit]"
        return text

    async def owner_write(self, path: str, content: str, summary: str) -> dict:
        """Stables save: same git commit/push as an approved agent write. The owner is the approver."""
        if not self.cfg.writes:
            raise ToolError("memory library writes are disabled")
        args = {"path": path, "content": content, "summary": summary}
        async with self._lock, self._saving() as base:
            _, rel, _, new, binding = self._bound_proposal("memory_write", args)
            summary = " ".join(summary.split())[:150]
            detail = await self._save(base, rel, new, binding, f"{summary}\n\nSaved from Stables Settings.", summary)
            if detail:
                raise ToolError(f"the change to {rel} couldn't be pushed ({detail}), so it was not saved")
            return self.last_commit

    async def call(self, name: str, args: dict, session: dict | None = None, call_id: str = "") -> str:
        if name in WRITE_TOOLS:
            if not self.cfg.writes:
                raise ToolError("memory library writes are disabled")
            return await self.apply(name, args, (session or {}).get("id", ""), call_id)
        await self.refresh()
        return await asyncio.to_thread(getattr(self, name), **args)
