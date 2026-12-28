"""The paths a tool call names, as the call uses them: what the policy's path rules compare (harness/policy.py).

A model can spell one file many ways (`./a`, `x/../a`, `/workspace/a`, a link that lands on it). Each path is located
as the tool itself does it: a file tool of the harness through FileOps.resolve, the function its reads and writes go
through, and a hosted CLI's own tool by following links as its container does. Every location is written as an absolute
path in the session's view, where the workspace is /workspace.

An ask or deny rule is compared with every form of the path: as it was spelled, with `.` and `..` collapsed, and where
it lands. An allow rule is compared only with where it lands. Collapsing `..` as text would hide a link before it
(`link/../x` is beside the link's target), so where links can't be followed (a session on a runner, a module's own
folder, an MCP server) a path with `..` in it has no known location: no allow rule covers it, and an ask or deny rule
that would have to know refuses it.

The policy is a usability gate: a command can still write the file, or change a link between the decision and the use.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
import sys
import unicodedata
from functools import cached_property
from pathlib import Path

from .fileops import FileOps, ToolError, normalize_path, resolve_path, unshown, with_png_ending
from .storage import is_reparse_point
from .tools import clone_dest

WORKSPACE = "/workspace"
# The argument that names a file or folder of the workspace, for the harness's own tools and the hosted CLIs' tools.
# Any other tool (a module's, an App's, an MCP server's) names one in `path`, in a folder not known here.
NATIVE_PATHS = {"list_files": "path", "read_file": "path", "search": "path", "write_file": "path",
                "edit_file": "path", "git_clone": "dest", "delegate_edit": "paths", "generate_image": "filename"}
HOSTED_PATHS = {"Read": "file_path", "Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path",
                "NotebookEdit": "notebook_path", "Glob": "path", "Grep": "path", "LS": "path",
                "apply_patch": "file_paths"}
PATH_ARGUMENTS = frozenset({"path", *NATIVE_PATHS.values(), *HOSTED_PATHS.values()})
_FOLDER_TOOLS = {"list_files", "search", "Glob", "Grep", "LS", "git_clone"}  # `protected` is what is in protected/
_DEFAULT_HERE = _FOLDER_TOOLS - {"git_clone"}  # no path means the workspace root
CHANGES = {"write_file", "edit_file", "git_clone", "generate_image", "memory_edit", "memory_write", "Edit", "Write",
           "MultiEdit", "NotebookEdit", "apply_patch"}
MAX_LINKS = 40
# Names that a Linux container takes as they are and Windows does not: a drive or stream, a character or an ending it
# doesn't keep, a device, a short (8.3) name.
_WINDOWS_READS_OTHERWISE = re.compile(
    r'[<>:"|?*\x00-\x1f]|[. ]$|~\d|^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[\d\u00b9\u00b2\u00b3]) *(\.|$)', re.I)
_LINK_FILE = b"XSym\n"  # how a file starts that holds a container's link on some shared disks of a Windows host
MAX_PATH = 4096  # characters; Linux takes no longer path
OUTSIDE = "the path is outside the workspace, where it can't be followed from here: it may lead back into the workspace"
PADDED = "the path has spaces or line breaks around it, which are part of the name for the tool"
TOO_LONG = f"a path is longer than {MAX_PATH} characters"
NOT_FOLLOWED = ("the path can't be followed from here to the file it names; use the file's direct path in the "
                "workspace, without '..', '~', a backslash or a link")


def path_argument(name: str) -> str:
    return NATIVE_PATHS.get(name) or HOSTED_PATHS.get(name) or "path"


def _collapse(path: str) -> str:
    return "/" + posixpath.normpath(path).lstrip("/")


def relative(path: str | None) -> str | None:
    """The workspace-relative form of a location, None when it is outside the workspace (or not known)."""
    if path == WORKSPACE:
        return "."
    return path[len(WORKSPACE) + 1:] if path is not None and path.startswith(WORKSPACE + "/") else None


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _link_target(link: Path, root: Path) -> str | None:
    """Where a link in the workspace points, with a target given as this host's own path under `root` put under
    /workspace. None when it can't be read."""
    try:
        target = os.readlink(link)
    except OSError:
        return None
    if os.path.isabs(target):
        host = Path(target[4:] if target.startswith("\\\\?\\") else target)
        for base in (root, resolve_path(root)):
            if host.is_relative_to(base):
                return posixpath.join(WORKSPACE, host.relative_to(base).as_posix())
    return target.replace("\\", "/") if os.name == "nt" else target


def _a_file_on_the_way(host: Path, more: bool) -> bool:
    """Whether a Windows host shows a file at `host` where the container may see a link: a file that holds one
    (_LINK_FILE), or any file with `more` of the path behind it. True where that can't be told."""
    try:
        mode = host.stat().st_mode
        if stat.S_ISDIR(mode) or more:
            return not stat.S_ISDIR(mode)
        with host.open("rb") as f:
            return f.read(len(_LINK_FILE)) == _LINK_FILE
    except FileNotFoundError:
        return False
    except OSError:
        return True


def follow(root: Path, path: str) -> str | None:
    """The absolute path `path` lands on for a process in the session's container, where the host folder `root` is
    /workspace: links are followed one name at a time, and `..` leaves the folder a link led to. None when it can't be
    told: too many links, `..` below a folder of the container that isn't visible here, or on a Windows host a name that
    it would look up as another, or a file that may be a link in the container."""
    todo, at, links = path.split("/")[::-1], [], 0
    while todo:
        part = todo.pop()
        if part in ("", "."):
            continue
        visible = at[:1] == [WORKSPACE[1:]]
        if part == "..":
            if at and not visible:
                return None
            at = at[:-1]
            continue
        if visible and os.name == "nt" and _WINDOWS_READS_OTHERWISE.search(part):
            return None
        host = root.joinpath(*at[1:], part)
        if not visible or not is_reparse_point(host):
            if visible and os.name == "nt" and _a_file_on_the_way(host, any(p not in ("", ".") for p in todo)):
                return None
            at.append(part)
            continue
        links += 1
        target = _link_target(host, root)
        if target is None or links > MAX_LINKS:
            return None
        if target.startswith("/"):
            at = []
        todo.extend(target.split("/")[::-1])
    return "/" + "/".join(at)


class CallPath:
    """One path of a call. `root`: the host folder of the workspace, None where the path can't be followed. `remote`:
    the session's workspace is on a runner."""

    def __init__(self, name: str, value, root: Path | None, remote: bool):
        self.name, self.value, self.root, self.remote = name, value, root, remote
        self.hosted = name in HOSTED_PATHS
        text = value if isinstance(value, str) else ""
        self.text = text.strip().replace("\\", "/")
        # A hosted CLI takes white space around a path as part of it, so this path and the one in `text` may be two.
        self.padded = self.hosted and text != text.strip()
        self.absolute = self.text.startswith("/")
        self.spelled = normalize_path(text)  # workspace-relative, as the file tools read it, `.` and `..` kept
        if self.hosted and self.absolute:
            self.full = self.text
        else:
            self.full = f"{WORKSPACE}/{self.spelled}"
        self.collapsed = _collapse(self.full)
        self.as_given = posixpath.join(WORKSPACE, text)  # with its white space, for a padded path

    @property
    def lands(self) -> str | None:
        """The absolute path of the file or folder the call uses; None when it is not known, or the tool refuses it.
        Never known for a padded path, so that no allow rule covers it."""
        return None if self.padded else self._landing

    @cached_property
    def _landing(self) -> str | None:
        """Where the path without the white space around it lands."""
        if not isinstance(self.value, str) or "\0" in self.value:
            return None
        if self.hosted and (self.text[:1] in ("~", "$") or "\\" in self.value):  # a backslash is part of a name there
            return None
        if self.root is None:
            unplaced = self.remote and self.absolute and relative(self.text) is None  # the runner's own path
            return None if unplaced or ".." in self.full.split("/") else self.collapsed
        try:
            if self.hosted:
                return follow(self.root, self.full)
            files = FileOps(self.root, 0)
            return posixpath.normpath(f"{WORKSPACE}/{files.rel(files.resolve(self.value))}")
        except (ToolError, OSError, RuntimeError, ValueError):
            return None

    @cached_property
    def _landing_as_given(self) -> str | None:
        """Where a padded path lands with its white space."""
        if "\0" in self.as_given:
            return None
        if self.root is not None:
            return follow(self.root, self.as_given)
        return None if ".." in self.as_given.split("/") else _collapse(self.as_given)

    @cached_property
    def unknown(self) -> bool:
        """Whether the call may use a file that none of `forms` names: the location isn't known, and the tool would not
        refuse the path itself (as the harness's file tools do on this host)."""
        if self.padded:
            return self._landing is None or self._landing_as_given is None
        if self.lands is not None or (self.root is not None and not self.hosted and isinstance(self.value, str)):
            return False
        return self.hosted or not isinstance(self.value, str) or ".." in self.full.split("/")

    @property
    def outside(self) -> bool:
        """Whether a hosted CLI's path leaves the workspace. The rest of its container isn't visible here, and
        /proc/self/cwd, say, leads back in: a rule on paths can't tell, so the owner decides. So does the owner for a
        padded path."""
        return self.padded or (self.hosted and self.lands is not None and relative(self.lands) is None)

    @cached_property
    def forms(self) -> list[str]:
        """The locations an ask or deny rule is compared with. A runner also takes its workspace's own absolute path,
        which is not known here, so each end of such a path may be the file's."""
        found = [self.collapsed, *([self._landing] if self._landing else [])]
        if self.padded:
            found += [_collapse(self.as_given), *([self._landing_as_given] if self._landing_as_given else [])]
        if self.remote and not self.hosted and self.absolute and relative(self.text) is None:
            parts = self.collapsed[len(WORKSPACE) + 1:].split("/")
            found += [f"{WORKSPACE}/{'/'.join(parts[i:])}" for i in range(1, len(parts))]
        return list(dict.fromkeys(found))

    @property
    def folds(self) -> bool:
        """Whether the disk may take two spellings that differ in case for one file (macOS; Windows' matching ignores
        case by itself)."""
        return self.remote or sys.platform == "darwin"

    def _with_folder(self, path: str) -> list[str]:
        folder = self.name in _FOLDER_TOOLS or self.spelled.endswith("/")
        return [path, path + "/"] if folder else [path]

    def globbed(self) -> list[str]:
        """What a `path` rule that asks or denies is matched against."""
        paths = [r for form in self.forms if (r := relative(form)) is not None]
        return list(dict.fromkeys([self.spelled, *(p for path in paths for p in self._with_folder(path))]))

    def globbed_landing(self) -> list[str]:
        """What a `path` rule that allows is matched against; empty when no allow rule can cover the call."""
        path = relative(self.lands)
        return self._with_folder(path) if path is not None else []

    def written(self, path: str, pattern: str) -> str:
        """A location as an argument rule writes it: a hosted CLI's in full, a file tool's workspace-relative unless the
        rule's `pattern` itself starts from /workspace."""
        short = relative(path)
        if self.elsewhere and short is not None:
            return "/" + short
        return path if self.hosted or short is None or WORKSPACE in pattern else short

    @property
    def elsewhere(self) -> bool:
        """An absolute path given to a tool whose folder isn't known here (a module's, an App's, an MCP server's)."""
        return (self.absolute and relative(self.text) is None
                and self.name not in NATIVE_PATHS and self.name not in HOSTED_PATHS)

    def argument_forms(self, pattern: str) -> list[str]:
        """What an argument rule that asks or denies is matched against: the path as spelled, and each form in full
        and relative to the workspace. An absolute path stays absolute for a pattern that names /workspace itself:
        `^(?!/workspace/docs/)` would match every relative form."""
        found = [str(self.value), *(self.written(form, pattern) for form in self.forms)]
        if not self.absolute or self.elsewhere or WORKSPACE not in pattern:
            found += [r for form in self.forms if (r := relative(form)) is not None]
        return list(dict.fromkeys(found))

    def inside(self) -> bool:
        """An absolute path that lands in the workspace, for the built-in rules on hosted writes."""
        return self.absolute and relative(self.collapsed) is not None and relative(self.lands) is not None


class CallPaths:
    """The paths of one call, located once, when a rule first needs them."""

    def __init__(self, name: str, args: dict, root: Path | None = None, remote: bool = False):
        self.name, self.args, self.remote, self.key = name, args, remote, path_argument(name)
        self.root = root  # the host folder of the workspace, for the rules that look at it themselves
        self._followed = root if not remote and (name in NATIVE_PATHS or name in HOSTED_PATHS) else None

    def at(self, value) -> CallPath:
        return CallPath(self.name, value, self._followed, self.remote and self.name in NATIVE_PATHS)

    @cached_property
    def all(self) -> list[CallPath]:
        value = self.args.get(self.key)
        if self.name == "generate_image":
            value = with_png_ending(str(value or ""))
        elif value is None or value == "":
            if self.name in _DEFAULT_HERE:
                value = "."
            elif self.name == "git_clone":
                value = clone_dest(str(self.args.get("url") or ""))
            elif self.key not in self.args or self.name in HOSTED_PATHS:
                return []
            else:
                value = "."
        return [self.at(item) for item in (value if isinstance(value, list) else [value])]

    @property
    def padded(self) -> bool:
        return any(path.padded for path in self.all)

    @property
    def why_asked(self) -> str:
        """The reason on the card where a rule can't tell because a path is `outside`."""
        return PADDED if self.padded else OUTSIDE

    def too_long(self) -> bool:
        """Whether a path given to a file tool is longer than any path can be."""
        value = self.args.get(self.key) if self.name in NATIVE_PATHS or self.name in HOSTED_PATHS else None
        return any(isinstance(item, str) and len(item) > MAX_PATH
                   for item in (value if isinstance(value, list) else [value]))

    def into(self, folder: str) -> bool:
        """Whether a path is in the workspace folder `folder` (or is it), by its name or where it lands. The host may
        ignore case, so case doesn't count; `folder` may itself be a link."""
        named = f"{WORKSPACE}/{folder}"
        folders = {_fold(p) for p in (named, self.at(named).lands) if p}
        return any(f == t or f.startswith(t + "/") for path in self.all for f in map(_fold, path.forms)
                   for t in folders)


def folded(texts: list[str]) -> list[str]:
    return [_fold(text) for text in texts]


def unshown_change(name: str, args: dict) -> str | None:
    """Why a change can't be asked about: its path has a character that a card can't show as it is, or that could start
    a line of its own there. None when it has none, or the call changes no file."""
    bare = name.removeprefix("mcp__harness__")
    if bare not in CHANGES:
        return None
    value = args.get(path_argument(bare))
    return next((why for item in (value if isinstance(value, list) else [value])
                 if isinstance(item, str) and (why := unshown(item))), None)
