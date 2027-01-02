"""What a session changed in its workspace, for the diff viewer.

Git repositories in the workspace (the root or up to two levels down) are diffed against the commit the branch
started from (its upstream), so both commits the agent made and uncommitted edits show, including untracked files. Files outside any repository are listed without a diff: there's nothing to compare against.

Text stored as UTF-16 or UTF-32 (with a byte order mark) is shown decoded, and the content changed inside each
checked-out submodule is shown with its parent repository, under its path from there (see `_diff` and `_submodules`).
"""

from __future__ import annotations

import difflib
import errno
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .projects import (FilesLimit, GitError, ObjectsLimit, _readable, cannot_read, git, git_could_not, named, read_files,
                       reading_time, scratch_index, shared_reads, time_to_read, work_tree_index, yes_or_no)
from .review_comments import parse_diff

MAX_DIFF_CHARS = 400_000
MAX_SCAN_COMMITS = 1_000
MAX_SUBMODULE_DEPTH = 8
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # the parent of a root commit
SKIP = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}
GITLINK = "160000"
# Every diff reads content as text, runs no workspace driver, and never starts git inside a submodule: submodule
# content is read through its own isolated git below. Explicit prefixes beat any diff.noprefix/mnemonicPrefix.
DIFF_FLAGS = ("--text", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short",
              "--ignore-submodules=dirty")
WHOLE_FILE = "-U2147483647"
# FF FE (UTF-16LE, and the start of UTF-32LE's FF FE 00 00), FE FF and 00 00 FE FF, as lossless reads give them
# (surrogate escapes).
BOMS = ("\udcff\udcfe", "\udcfe\udcff", "\x00\x00\udcfe\udcff")
# Longest first: FF FE 00 00 also starts with the UTF-16LE mark.
CODECS = ((b"\xff\xfe\x00\x00", "utf-32-le", 4), (b"\x00\x00\xfe\xff", "utf-32-be", 4),
          (b"\xff\xfe", "utf-16-le", 2), (b"\xfe\xff", "utf-16-be", 2))
# What `repo_diffs` reads beyond plain diffs. A runner's scan input lists it, so the tower can tell its build: one
# that doesn't list "merge-head-tree" may leave out `net` when a Merge asks for it, so its input is not scanned.
# Each repository of a Merge's input also states its net diff, as `net` or as `net_same: True`; the tower refuses a
# Merge whose input states neither.
SCAN_COVERS = ("submodules", "utf-16", "utf-32", "submodule-pointers", "merge-head-tree")
SECTION = re.compile(r"(?m)^(?=diff --git )")
# Untracked files are read in one run for each batch of private copies: added with intent to add (`add -N`) to an index
# that holds nothing else, then diffed against the copies, which gives each the text `git diff --no-index /dev/null
# <file>` gives. The executable bit and links come from the copies, as with --no-index, whatever the workspace's config
# says.
UNTRACKED = ("-c", "core.filemode=true", "-c", "core.symlinks=true", "--literal-pathspecs")
# The history since the base is read in one `git log` (#1165): every commit in base..head, oldest first, each diffed
# against its first parent as `git diff <parent> <commit>` would, under a line that names it and its parents. A diff
# line never starts with \x01 (content lines start with a sign, and git quotes a file name with control characters).
HISTORY = ("--root", "--no-show-signature", "--diff-merges=first-parent")
COMMIT_LINE = "--format=%x01commit %H %P"
# A batched read does the work of many single ones, each of which had a minute.
BATCH_TIMEOUT = 600
# A root commit has no parents: its line ends in the space before them. Each parent follows its own space, so the
# pattern can match a line one way only.
COMMIT = re.compile(r"(?m)^\x01commit ([0-9a-f]+)((?: [0-9a-f]+)* ?)\n")
# The submodule pointer changes of a diff, one `:<modes> <ids> <status>` field and one path field per file.
RAW = ("--raw", "-z", "--no-abbrev", "--no-renames", "--ignore-submodules=dirty")
# SequenceMatcher without autojunk finds the minimal diff but is quadratic on long, repetitive files.
EXACT_DIFF_LINES = 5_000


@dataclass
class Diff:
    """A diff for the viewer and the scan. `raw` holds, for the scan only, the as-written lines of each file shown
    decoded in `text`; `undecoded` names files that claim UTF-16 or UTF-32 but don't decode (shown raw; `raw` also
    holds a lenient decode of them). `unread`: the files, or submodules, whose content could not be read and is missing
    here; `.` stands for all changes of tracked files."""
    text: str = ""
    raw: str = ""
    undecoded: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)

    def add(self, other: Diff) -> Diff:
        self.text += other.text
        self.raw += other.raw
        self.undecoded += other.undecoded
        self.unread += other.unread
        return self


@dataclass
class Submodules:
    """What reading a repository's submodules found: paths from the outer repository. `moved` holds the
    repository's own submodules whose pointer differs between the base and its index, or changes in any commit
    since the base, checked out or not (Merge refuses them)."""
    unavailable: list[str] = field(default_factory=list)
    not_checked_out: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)

    def note(self, names: list[str], path: str) -> None:
        if path not in names:
            names.append(path)


def _git(repo: Path, *args: str, strict: bool = False, within: Path | None = None) -> str:
    # Isolated host Git: workspace config/hooks/filters must not run. See harness.projects.
    return git(repo, *args, timeout=60, check=strict, within=within, read_only=True).out


def find_repos(root: Path, depth: int = 2, closed: list[Path] | None = None) -> list[Path]:
    """The repositories in the folder `root`: itself, or those in its folders. A folder that can't be opened goes to
    `closed`, since nobody can say whether it is one or holds any."""
    found: list[Path] = []
    try:
        entries = list(root.iterdir())
        try:
            os.stat(root / ".git")
            return [root]
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
        children = sorted(p for p in entries if p.is_dir() and not p.is_symlink() and p.name not in SKIP)
    except OSError as e:
        if closed is not None and e.errno not in (errno.ENOENT, errno.ENOTDIR):     # it is gone by now
            closed.append(root)
        return found
    for child in children if depth else ():
        found += find_repos(child, depth - 1, closed)
    return found


def _status_files(repo: Path, strict: bool = False, within: Path | None = None) -> list[dict]:
    # -z: paths come raw, never C-quoted (a quoted name would not resolve for the untracked-file diff).
    entries = iter(_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=dirty",
                        strict=strict, within=within).split("\0"))
    files = []
    for entry in entries:
        if not entry:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            next(entries, None)  # a rename or copy is followed by its source path
        files.append({"path": path, "status": code.strip() or "?"})
    return files


def _base_commit(repo: Path, workspace: Path, base_commit: str | None) -> str:
    # Compare against where the branch started (its upstream), so commits the agent made show up too.
    base = base_commit if base_commit and repo == workspace else ""
    for ref in () if base else ("@{upstream}", "refs/remotes/origin/HEAD"):
        base = _git(repo, "merge-base", "HEAD", ref).strip()
        if base:
            break
    return base or _git(repo, "rev-parse", "--verify", "-q", "HEAD").strip()


# ---------------------------------------------------------------- reading a diff (UTF-16 and UTF-32 text decoded)

def _run_diff(repo: Path, args: tuple[str, ...], prefix: str, within: Path | None, *, whole: bool = False,
              command: tuple[str, ...] = ("diff",), index: Path | None = None, timeout: float = 60):
    extra = (f"--src-prefix=a/{prefix}", f"--dst-prefix=b/{prefix}") + ((WHOLE_FILE,) if whole else ())
    return git(repo, *command, *DIFF_FLAGS, *extra, *args, timeout=timeout, check=False, within=within,
               lossless=True, read_only=True, index=index)


def _diff(repo: Path, *args: str, prefix: str = "", within: Path | None = None, strict: bool = False,
          ok: tuple[int, ...] = (0,), what: str = "", command: tuple[str, ...] = ("diff",),
          index: Path | None = None, timeout: float = 60, timed: bool = False) -> Diff:
    """One `git diff`, with each UTF-16 or UTF-32 file (byte order mark on either side) replaced by a diff of its
    decoded text. `timed`: it reads copies of a workspace's files, in the time that all of them have (`time_to_read`).

    The output is read losslessly (surrogate escapes) so the files' bytes can be rebuilt, and turned into the usual
    text at the end (`_text`)."""
    left = time_to_read if timed else lambda most: most
    result = _run_diff(repo, args, prefix, within, command=command, index=index, timeout=left(timeout))
    if result.code not in ok:
        if strict:
            raise git_could_not(what or "could not read the changes for the secret scan", result)
        return Diff()

    def whole() -> list[str]:  # one more run with every line as context, only when some file needs it
        again = _run_diff(repo, args, prefix, within, whole=True, command=command, index=index,
                          timeout=left(timeout))
        return SECTION.split(again.out) if again.code in ok else []
    return _decoded_diff(result.out, whole, lambda: left(1))


def _decoded_diff(output: str, read_whole: Callable[[], list[str]], go_on: Callable[[], object] = lambda: None) -> Diff:
    """Lossless `git diff` output `output` with each UTF-16 or UTF-32 file replaced by a diff of its decoded text.
    `read_whole` gives the same diff's sections with every line as context, for a file whose sections don't hold it
    all; it is called at most once. `go_on` is called for each file, and can stop it by raising."""
    sections, candidates = SECTION.split(output), []
    for i, section in enumerate(sections):
        go_on()
        if _maybe_encoded(section):
            candidates.append(i)
    if not candidates:
        return Diff(_text(output))
    whole: list[str] | None = None
    out = Diff()
    for i, section in enumerate(sections):
        go_on()
        if i not in candidates:
            out.text += _text(section)
            continue
        complete = section if _one_side(section) else None
        if complete is None:
            if whole is None:
                whole = read_whole()
            complete = whole[i] if i < len(whole) and _header(whole[i]) == _header(section) else None
        decoded = _decoded(section, complete)
        if decoded is not None:
            out.text += decoded
            out.raw += _text(section)
        elif complete is None or _claims_bom(complete):
            # Its new side doesn't decode: show as much of it as does (masked like any text), and scan the
            # as-written lines too.
            out.undecoded.append(_name(section))
            shown = _decoded(section, complete, lenient=True)
            out.text += _text(section) if shown is None else shown
            out.raw += "" if shown is None else _text(section)
        else:
            out.text += _text(section)
    return out


def _text(raw: str) -> str:
    """Lossless git output as every other git read gives it: invalid UTF-8 replaced, newlines translated."""
    text = raw.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _header(section: str) -> str:
    return section.split("\n", 1)[0]


def _hunk_lines(section: str) -> list[str]:
    lines = section.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.startswith("@@")), len(lines))
    return lines[start:]


def _maybe_encoded(section: str) -> bool:
    # Text in UTF-16 or UTF-32 has a NUL beside every ASCII character, and any second line starts with one; a
    # one-line file without either shows its byte order mark, since its only hunk starts at line 1.
    return any("\x00" in ln or ln[1:].startswith(BOMS) for ln in _hunk_lines(section))


def _claims_bom(section: str) -> bool:
    """Whether the new side of a whole-file section starts with a UTF-16 or UTF-32 byte order mark (a mark after a
    newline inside a binary file doesn't count). A section whose sides can't be rebuilt counts, so it is named."""
    sides = _sides(section)
    return sides is None or (sides[1] is not None and sides[1].startswith(tuple(c[0] for c in CODECS)))


def _one_side(section: str) -> bool:
    """An added or deleted file: its only hunk already holds the whole file."""
    head = section.split("\n@@", 1)[0].split("\n")
    return "--- /dev/null" in head or "+++ /dev/null" in head


def _name(section: str) -> str:
    head = section.split("\n@@", 1)[0].split("\n")
    for marker in ("+++ b/", "--- a/"):
        for ln in head:
            if ln.startswith(marker):
                return _text(ln[len(marker):].split("\t", 1)[0])
    return _text(_header(section).removeprefix("diff --git "))


def _sides(section: str) -> tuple[bytes | None, bytes | None] | None:
    """Both files' bytes from a section whose single hunk holds every line, or None."""
    head = section.split("\n@@", 1)[0].split("\n")
    lines = _hunk_lines(section)
    if sum(ln.startswith("@@") for ln in lines) > 1:
        return None
    old: list[str] = []
    new: list[str] = []
    old_eol = new_eol = True
    last = ""
    for ln in lines[1:]:
        sign, body = ln[:1], ln[1:]
        if sign in (" ", "-"):
            old.append(body)
        if sign in (" ", "+"):
            new.append(body)
        if sign == "\\":  # "\ No newline at end of file" follows the line it is about
            old_eol = old_eol and last == "+"
            new_eol = new_eol and last == "-"
        elif sign:
            last = sign

    def joined(parts: list[str], eol: bool, missing: bool) -> bytes | None:
        if missing:
            return None
        text = "\n".join(parts) + ("\n" if parts and eol else "")
        return text.encode("utf-8", "surrogateescape")
    return joined(old, old_eol, "--- /dev/null" in head), joined(new, new_eol, "+++ /dev/null" in head)


def _decode(data: bytes | None, lenient: bool = False) -> tuple[str | None, bool]:
    """(text, whether it had a UTF-16 or UTF-32 byte order mark). Raises UnicodeDecodeError for such text that
    doesn't decode, unless `lenient`: then a trailing partial character is dropped and bad ones are replaced."""
    if data is None:
        return None, False
    for bom, codec, width in CODECS:
        if data.startswith(bom):
            body = data[len(bom):]
            if lenient:
                return body[:len(body) - len(body) % width].decode(codec, "replace"), True
            return body.decode(codec), True
    return data.decode("utf-8", "replace"), False


def _decoded(section: str, complete: str | None, lenient: bool = False) -> str | None:
    """The section with its hunks replaced by a diff of the decoded text, or None to keep it as written."""
    sides = _sides(complete) if complete is not None else None
    if sides is None:
        return None
    try:  # only the new side has to decode: the old one is read as far as it does
        (old, old16), (new, new16) = _decode(sides[0], True), _decode(sides[1], lenient)
    except UnicodeDecodeError:
        return None
    if not (old16 or new16):
        return None
    head = _text(section.split("\n@@", 1)[0])
    hunks = _hunks(_items(old), _items(new))
    return head + "\n" + "".join(f"{ln}\n" for ln in hunks) if hunks else head + "\n"


def _items(text: str | None) -> list[tuple[str, bool]]:
    """Lines split on LF only, as git does, each with whether it ends in a newline."""
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        return [(ln, True) for ln in lines[:-1]]
    return [(ln, True) for ln in lines[:-1]] + [(lines[-1], False)]


def _range(start: int, stop: int) -> str:
    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start if length == 0 else start + 1},{length}"


def _hunks(old: list[tuple[str, bool]], new: list[tuple[str, bool]]) -> list[str]:
    exact = max(len(old), len(new)) <= EXACT_DIFF_LINES
    out: list[str] = []
    for group in difflib.SequenceMatcher(None, old, new, autojunk=not exact).get_grouped_opcodes(3):
        out.append(f"@@ -{_range(group[0][1], group[-1][2])} +{_range(group[0][3], group[-1][4])} @@")
        for tag, a0, a1, b0, b1 in group:
            rows = ([(" ", item) for item in old[a0:a1]] if tag == "equal"
                    else [("-", item) for item in old[a0:a1]] + [("+", item) for item in new[b0:b1]])
            for sign, (line, eol) in rows:
                out.append(sign + line.removesuffix("\r"))  # CRLF shows as LF, as for any other file
                if not eol:
                    out.append("\\ No newline at end of file")
    return out


# ---------------------------------------------------------------- repositories and their submodules

def _repo_diff(repo: Path, base: str, untracked: list[str], strict: bool = False, *, prefix: str = "",
               within: Path | None = None) -> Diff:
    """`base` to the work tree. The text comes from private copies and from what is stored of them, since a folder in the
    work tree can become a link at any time. Git goes through the work tree by name only to find which files differ."""
    diff, unread = Diff(), None if strict else []
    if base:
        try:
            with work_tree_index(repo, untracked, within, BATCH_TIMEOUT, unread) as (index, options):
                diff = _diff(repo, "--cached", base, prefix=prefix, within=within, strict=True,
                             command=(*options, "diff"), index=index, timed=True)
                diff.unread += unread or []
        except GitError:
            if strict:
                raise
            diff = Diff(unread=["."])
    return diff.add(_untracked_diff(repo, untracked, strict, prefix, within))


def _untracked_diff(repo: Path, untracked: list[str], strict: bool, prefix: str, within: Path | None) -> Diff:
    """Each untracked file as a new file (`UNTRACKED`). A nested repository (listed as `dir/`) and a path gone since the
    listing add nothing, as `git diff --no-index` gives nothing for them. One that can't be read fails a strict read and
    is named in `unread` otherwise."""
    diff = Diff()
    paths = sorted((path for path in untracked if not path.endswith("/")), key=os.fsencode)

    def read(options: tuple[str, ...], some: list[str]) -> None:
        diff.add(_untracked_batch(repo, options, some, strict, prefix, within))
    if paths:
        read_files(repo, paths, read, within, None if strict else diff.unread)
    return diff


def _untracked_batch(repo: Path, options: tuple[str, ...], paths: list[str], strict: bool, prefix: str,
                     within: Path | None) -> Diff:
    """If the one run for `paths` fails, each file is read on its own."""
    with scratch_index() as index:
        added = git(repo, *options, *UNTRACKED, "add", "--intent-to-add", "--pathspec-from-file=-",
                    "--pathspec-file-nul", input_="\0".join(paths), timeout=time_to_read(BATCH_TIMEOUT), check=False,
                    within=within, read_only=True, index=index)
        if added.code == 0:
            try:
                return _diff(repo, prefix=prefix, within=within, strict=True, command=(*options, *UNTRACKED, "diff"),
                             index=index, timeout=BATCH_TIMEOUT, timed=True)
            except FilesLimit:
                raise
            except GitError:
                pass
    diff = Diff()
    for path in paths:
        try:
            # Git for Windows maps /dev/null for --no-index too.
            diff.add(_diff(repo, "--no-index", "--", "/dev/null", path, prefix=prefix, within=within, strict=True,
                           ok=(0, 1), command=(*options, "diff"), timed=True,
                           what=f"could not read {named(prefix + path)}"))
        except FilesLimit:
            raise
        except GitError:
            if strict:
                raise
            diff.unread.append(path)
    return diff


def _gitlinks(repo: Path, treeish: str | None, within: Path | None) -> dict[str, str]:
    """{path: commit} of the submodules recorded in `treeish`, or in the index for None."""
    if treeish is None:  # "<mode> <object> <stage>\t<path>"
        listed, column = _git(repo, "ls-files", "--stage", "-z", strict=True, within=within), 1
    elif treeish and treeish != EMPTY_TREE:  # "<mode> <type> <object>\t<path>"
        listed, column = _git(repo, "ls-tree", "-r", "-z", "--full-tree", treeish, strict=True, within=within), 2
    else:
        return {}
    out = {}
    for entry in listed.split("\0"):
        meta, _, path = entry.partition("\t")
        fields = meta.split()
        if path and len(fields) > column and fields[0] == GITLINK:
            out[path] = fields[column]
    return out


def _gitlink_changes(repo: Path, old: str, new: str, within: Path | None) -> list[tuple[str, str, str]]:
    """(path, old commit or '', new commit or '') for each submodule pointer that differs between two trees."""
    raw = _git(repo, "diff", *RAW, old, new, strict=True, within=within)
    return _gitlinks_in(raw.split("\0"))


def _gitlinks_in(fields: list[str]) -> list[tuple[str, str, str]]:
    """The submodule pointer changes in `--raw -z` fields: a `:<modes> <ids> <status>` field, then its path."""
    out = []
    for meta, path in zip(fields[::2], fields[1::2]):  # noqa: B905 - not in Python 3.9
        parts = meta.lstrip(":").split()
        if len(parts) < 4 or GITLINK not in parts[:2]:
            continue
        out.append((path, parts[2] if parts[0] == GITLINK else "", parts[3] if parts[1] == GITLINK else ""))
    return out


def _history_gitlinks(repo: Path, revisions: str, strict: bool) -> dict[str, list[tuple[str, str, str]]]:
    """{commit: its submodule pointer changes against its first parent} for the commits in `revisions`, in one run.
    Read field by field: a path is always the field after its `:` field, so no file name is read as a commit line."""
    raw = git(repo, "log", *RAW, "--reverse", *HISTORY, "--format=%x01commit %H", revisions,
              timeout=BATCH_TIMEOUT, check=strict, read_only=True).out
    by_commit: dict[str, list[str]] = {}
    current: list[str] = []
    fields = iter(raw.split("\0"))
    for item in fields:
        item = item.lstrip("\n")
        if item.startswith("\x01commit "):
            current = by_commit.setdefault(item.removeprefix("\x01commit ").strip(), [])
        elif item.startswith(":"):
            current += [item, next(fields, "")]
    return {sha: _gitlinks_in(commit_fields) for sha, commit_fields in by_commit.items()}


def _checked_out(repo: Path, path: str) -> bool:
    return (repo / path / ".git").exists()


def _has_commit(repo: Path, sha: str, within: Path) -> bool:
    return git(repo, "cat-file", "-e", f"{sha}^{{commit}}", timeout=60, check=False, within=within,
               read_only=True).code == 0


@dataclass
class _Walk:
    outer: Path
    found: Submodules
    files: list[dict] | None = None  # the outer repository's file list, when submodule files belong in it
    strict: bool = False    # whether a submodule that has no room or time now (`ObjectsLimit`) is an error


def _submodule(walk: _Walk, repo: Path, path: str, prefix: str, depth: int, needs: tuple[str, ...]) -> Path | None:
    """The checked-out submodule at `path` in `repo` when it can be read with every commit in `needs`, else None
    (noted as not checked out, or unavailable)."""
    name = prefix + path
    if not _checked_out(repo, path):
        walk.found.note(walk.found.not_checked_out, name)
        return None
    sub = repo / path
    if depth >= MAX_SUBMODULE_DEPTH or not all(_has_commit(sub, sha, walk.outer) for sha in needs if sha):
        walk.found.note(walk.found.unavailable, name)
        return None
    return sub


def _worktree_submodules(walk: _Walk, repo: Path, base: str, prefix: str, depth: int) -> Diff:
    """Base-to-working-tree content of each checked-out submodule in `repo`: from the commit `base` records (all
    of it for a new submodule) to the submodule's working tree, its untracked files included. When the commit the
    parent records (its index) or the submodule's HEAD differs from that working tree, the content up to that commit
    is scanned too (`raw`): it is what committing the parent would carry."""
    out = Diff()
    within = walk.outer if repo != walk.outer else None
    try:
        now = _gitlinks(repo, None, within)
        then = _gitlinks(repo, base, within)
    except GitError:
        walk.found.note(walk.found.unavailable, prefix.rstrip("/") or ".")
        return out
    if not prefix:
        for path in sorted(set(now) | set(then)):
            if now.get(path, "") != then.get(path, ""):
                walk.found.note(walk.found.moved, path)
    for path, recorded in sorted(now.items()):
        old = then.get(path, "")
        if not _checked_out(repo, path):
            if old != recorded:
                walk.found.note(walk.found.not_checked_out, prefix + path)
            continue
        here = f"{prefix}{path}/"
        try:
            sub = _submodule(walk, repo, path, prefix, depth, (old, recorded))
            if sub is None:
                if prefix + path in walk.found.unavailable:
                    out.unread.append(prefix + path)
                continue
            files = _status_files(sub, True, walk.outer)
            untracked = [f["path"] for f in files if f["status"] == "??" and "__pycache__/" not in f["path"]]
            diff = _repo_diff(sub, old or EMPTY_TREE, untracked, True, prefix=here, within=walk.outer)
            head = _git(sub, "rev-parse", "--verify", "HEAD", strict=True, within=walk.outer).strip()
            for commit in sorted({recorded, head} - {old, ""}):
                upto = _diff(sub, old or EMPTY_TREE, commit, prefix=here, within=walk.outer, strict=True)
                diff.raw += upto.text + upto.raw
                diff.undecoded += [name for name in upto.undecoded if name not in diff.undecoded]
        except ObjectsLimit:    # its commits may all be there
            if walk.strict:
                raise
            out.unread.append(prefix + path)
            continue
        except GitError:
            walk.found.note(walk.found.unavailable, prefix + path)
            out.unread.append(prefix + path)
            continue
        if walk.files is not None:
            walk.files += [{**f, "path": here + f["path"]} for f in files]
        out.add(diff).add(_worktree_submodules(walk, sub, old or EMPTY_TREE, here, depth + 1))
    return out


def _range_submodules(walk: _Walk, repo: Path, old: str, new: str, prefix: str, depth: int,
                      changes: list[tuple[str, str, str]] | None = None) -> Diff:
    """Content added inside each submodule whose pointer moves between trees `old` and `new` of `repo` (`changes`
    when the caller has read them)."""
    out = Diff()
    within = walk.outer if repo != walk.outer else None
    try:
        if changes is None:
            changes = _gitlink_changes(repo, old, new, within)
    except GitError:
        walk.found.note(walk.found.unavailable, prefix.rstrip("/") or ".")
        return out
    for path, before, after in changes:
        if not prefix:
            walk.found.note(walk.found.moved, path)
        if not after:
            continue  # removed, or no longer a submodule: nothing added inside it
        sub = _submodule(walk, repo, path, prefix, depth, (before, after))
        if sub is None:
            continue
        here = f"{prefix}{path}/"
        try:
            diff = _diff(sub, before or EMPTY_TREE, after, prefix=here, within=walk.outer, strict=True)
        except GitError:
            walk.found.note(walk.found.unavailable, prefix + path)
            continue
        out.add(diff).add(_range_submodules(walk, sub, before or EMPTY_TREE, after, here, depth + 1))
    return out


def commit_diffs(repo: Path, base: str, strict: bool = False, head: str = "HEAD", *,
                 found: Submodules | None = None) -> list[dict]:
    """Each commit in base..head, oldest first, with its own diff against its first parent: what a push sends.

    A commit that moves a checked-out submodule's pointer also carries what the submodule's commits added. The
    history is read in two `git log` runs, whatever its length (`HISTORY`, `_history_gitlinks`)."""
    walk = _Walk(repo, found if found is not None else Submodules())
    out = []
    if not base:
        return out
    with shared_reads():
        revisions = f"{base}..{head}"
        history = _history(repo, revisions, strict)
        moves = _history_gitlinks(repo, revisions, strict) if history else {}
        for sha, parent, diff in history:
            # A commit the second run didn't list (it failed, outside a strict read) is read on its own.
            diff.add(_range_submodules(walk, repo, parent, sha, "", 0, moves.get(sha)))
            commit: dict = {"sha": sha, "diff": diff.text}
            if diff.raw:
                commit["raw"] = diff.raw
            if diff.undecoded:
                commit["undecoded"] = diff.undecoded
            out.append(commit)
    return out


def _history(repo: Path, revisions: str, strict: bool) -> list[tuple[str, str, Diff]]:
    """(commit, first parent or the empty tree, its diff) for each commit in `revisions`, oldest first."""
    result = _run_diff(repo, ("--reverse", *HISTORY, COMMIT_LINE, revisions), "", None, command=("log", "-p"),
                       timeout=BATCH_TIMEOUT)
    if result.code != 0:
        if strict:
            raise git_could_not("could not read the branch's commits for the secret scan", result)
        return []
    commits = _commits(result.out)
    # The commits with a UTF-16 or UTF-32 file whose sections don't hold it all are read once more, together, with
    # every line as context.
    again = [sha for sha, _, body in commits
             if any(_maybe_encoded(s) and not _one_side(s) for s in SECTION.split(body))]
    whole: dict[str, list[str]] = {}
    if again:
        reread = _run_diff(repo, ("--no-walk=unsorted", *HISTORY, COMMIT_LINE, *again), "", None, whole=True,
                           command=("log", "-p"), timeout=BATCH_TIMEOUT)
        if reread.code == 0:
            whole = {sha: SECTION.split(body) for sha, _, body in _commits(reread.out)}
    return [(sha, (parents.split() or [EMPTY_TREE])[0],
             _decoded_diff(body, lambda sha=sha: whole.get(sha, [])))
            for sha, parents, body in commits]


def _commits(out: str) -> list[tuple[str, str, str]]:
    """(commit, parents, diff) for each commit in `git log -p` output written with `COMMIT_LINE`."""
    parts = COMMIT.split(out)  # [before, sha, parents, body, sha, parents, body, ...]
    return [(sha, parents, body.removeprefix("\n"))   # three parts for each commit: the pattern has two groups
            for sha, parents, body in zip(parts[1::3], parts[2::3], parts[3::3])]  # noqa: B905 - not in Python 3.9


def published(repo: Path, commit: str, tips: list[str]) -> bool:
    """Whether `commit` is at or before one of `tips` (remote-tracking refs, pushed heads): already on the remote,
    so rewriting it would need a force-push. So does a tip that git can't compare it with: a pushed head that no
    longer resolves, or a damaged history. Only a tracking ref that doesn't exist covers nothing."""
    for tip in tips:
        if tip.startswith("refs/") and yes_or_no(repo, "rev-parse", "--verify", "-q", tip) is False:
            continue  # no such remote branch
        if yes_or_no(repo, "merge-base", "--is-ancestor", commit, tip) is not False:
            return True
    return False


def repo_diffs(workspace: Path, base_commit: str | None = None, *, strict: bool = False,
               net: bool = False) -> list[dict]:
    """Each repository's full (untruncated) diff from its base to the working tree, untracked files included,
    and each commit since the base with its own diff (`commits`).

    The changed files of all repositories are read within one `reading_time`. When one can't be read, or there is no time
    or room for it, a strict read fails, and any other names it in the optional key `unread` (`Diff`). So it is with a
    repository, or a folder that may hold some, that can't be opened: its `unread` is `.`.

    Checked-out submodules add their changed content under their paths (`files` too). Optional keys: `raw` (as
    written, for the scan, of files shown decoded), `undecoded`, `submodules_unavailable` (could not be read, so
    the scan can't pass), `submodules_not_checked_out` (only their pointer is known) and `submodule_pointers` (the
    repository's submodules whose pointer changed since the base, and with `net` also those whose pointer differs
    between the base and the head commit: Merge refuses them). With `net` (a Merge's gate),
    also the diff from the base to the head commit (`net`, with `net_raw` and `net_undecoded` read as for the
    working diff) where it differs from the repository's own working-tree diff, and `net_same: True` where it
    doesn't, so each entry states its net diff one way or the other."""
    workspace = workspace.resolve()
    out, closed = [], []
    refused: Counter[str] = Counter()
    with reading_time():
        for repo in find_repos(workspace, closed=closed):
            try:
                with shared_reads(exact=True, refused=refused):  # one throwaway git dir for each repository's reads (#1165)
                    out.append(_repo_entry(workspace, repo, base_commit, strict, net))
            except PermissionError:
                closed.append(repo)
    names = [repo.relative_to(workspace).as_posix() for repo in closed]
    if names and strict:
        raise cannot_read(names[0], "it can't be opened")
    out += [{"repo": repo, "path": name, "files": [], "base": "", "diff": "", "head": "", "commits": [], "branch": "",
             "subjects": [], "unread": ["."]} for repo, name in zip(closed, names)]  # noqa: B905 - not in Python 3.9
    return out


def _repo_entry(workspace: Path, repo: Path, base_commit: str | None, strict: bool, net: bool) -> dict:
    """`repo_diffs`' entry for one repository."""
    unread: list[str] = []
    try:
        files = _status_files(repo, strict=True)
    except ObjectsLimit:
        raise
    except GitError:
        if strict:
            raise
        files, unread = [], ["."]
    # Show untracked files in the diff too, without staging anything for real.
    untracked = [f["path"] for f in files if f["status"] == "??" and "__pycache__/" not in f["path"]]
    base = _base_commit(repo, workspace, base_commit)
    if strict:
        _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}", strict=True)
    # The head is resolved once; every history read below uses that commit.
    head = _git(repo, "rev-parse", "--verify", "-q", "HEAD", strict=strict).strip()
    found = Submodules()
    diff = _repo_diff(repo, base, untracked, strict)
    diff.unread += [path for path in unread if path not in diff.unread]
    own = Diff(diff.text, diff.raw, list(diff.undecoded))  # the repository's own files, before its submodules
    diff.add(_worktree_submodules(_Walk(repo, found, files, strict), repo, base, "", 0))
    entry: dict = {"repo": repo, "path": repo.relative_to(workspace).as_posix() or ".", "files": files,
                   "base": base, "diff": diff.text, "head": head,
                   "commits": commit_diffs(repo, base, strict, head or "HEAD", found=found),
                   "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                   "subjects": _git(repo, "log", "--oneline", "--no-color",
                                    f"{base}..{head or 'HEAD'}").splitlines() if base else []}
    # Merge squashes the head commit: where its tree differs from the working tree, Merge scans that too. A
    # submodule pointer it would move is refused by Merge whatever its content, so only the repository's own
    # files are compared and scanned here.
    squashed = _net_diff(repo, base, head, strict) if net else own
    if net and base and head:  # every pointer that differs between the base and the commit Merge applies
        for path, _, _ in _gitlink_changes(repo, base, head, None):
            found.note(found.moved, path)
    for key, value in (("raw", diff.raw), ("undecoded", diff.undecoded), ("unread", [_readable(path) for path in diff.unread]),
                       ("submodules_unavailable", found.unavailable),
                       ("submodules_not_checked_out", found.not_checked_out),
                       ("submodule_pointers", found.moved)):
        if value:
            entry[key] = value
    if net and squashed == own:  # stated, so the tower can tell it from a build that doesn't send `net`
        entry["net_same"] = True
    elif squashed != own:
        entry["net"] = squashed.text
        for key, value in (("net_raw", squashed.raw), ("net_undecoded", squashed.undecoded)):
            if value:
                entry[key] = value
    return entry


def _net_diff(repo: Path, base: str, head: str, strict: bool = False) -> Diff:
    """The diff from `base` to the commit `head`, tree to tree: what a squash merge of `head` applies. UTF-16 and
    UTF-32 text is decoded as in the working diff."""
    if not base or not head:
        return Diff()
    return _diff(repo, base, head, strict=strict)


def workspace_changes(workspace: Path, base_commit: str | None = None, scan=None) -> dict:
    """`base_commit` is where a git project's session branch started; it applies to the repo at the root.

    `scan(diffs) -> (public result, [diff per repo])` is the secret scan (issue #263): it sees the full diffs and
    returns them with flagged values masked, before truncation and parsing."""
    diffs = repo_diffs(workspace, base_commit)
    return changes_from_diffs(diffs, scan)


def changes_from_diffs(diffs: list[dict], scan=None) -> dict:
    """Render the same snapshot locally or from a runner, masking before parsing."""
    secret = None
    if scan is not None:
        secret, masked = scan(diffs)
        for d, text in zip(diffs, masked):  # noqa: B905 - not in Python 3.9
            d["diff"] = text
    repos = []
    budget = MAX_DIFF_CHARS
    for d in diffs:
        base, diff = d["base"], d["diff"]
        truncated = len(diff) > budget
        diff = diff[:max(0, budget)]
        budget -= len(diff)
        repos.append({"path": d["path"], "branch": d["branch"], "files": d["files"], "diff": diff,
                      "truncated": truncated, "base": base[:12], "head": d["head"][:12],
                      "parsed": parse_diff(diff),
                      "commits": d["subjects"], "unread": list(d.get("unread", ())),
                      "submodules_not_checked_out": list(d.get("submodules_not_checked_out", ()))})
    return {"repos": repos} if secret is None else {"repos": repos, "secret_scan": secret}
