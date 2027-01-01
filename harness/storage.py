"""Per-account filesystem roots, canonical containment, and quota measurement.

Owner data stays at the historical paths under `data_dir` (workspaces, transcripts) and `repos_dir`.
Member data is rooted at `data_dir/users/<opaque-user-id>/` with separate managed-repository and
workspace/artifact trees. An App's sessions keep their workspaces, transcripts, artifacts and checkpoints in the
App's own folder, `data_dir/apps/<app_id>/`, next to its store (#330): pass the session's `app_id`. Paths are never
derived from a login or display name.

Containment rejects symlinks, Windows junctions/reparse points, traversal, and case/Unicode tricks
that would resolve outside the account root. Quota measurement never follows links.
"""

from __future__ import annotations

import errno
import functools
import logging
import os
import stat
import time
import unicodedata
from pathlib import Path

from .fileops import _CANT_RESOLVE_FILENAME, SizeUnknown, ToolError, dir_size, grant_owner_access, resolve_path
from .principal import OWNER_USER_ID

log = logging.getLogger(__name__)

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND, ERROR_INVALID_NAME = 2, 3, 123
USAGE_RETRY_SECONDS = 0.5  # before a failed measurement of an account is tried once more
MAX_PATH = 260  # UTF-16 units with the closing NUL, where Windows' long paths are off
# Bytes with the closing NUL: a longer path is refused whatever its names are, elsewhere than on Windows.
_PATH_MAX = os.pathconf("/", "PC_PATH_MAX") if hasattr(os, "pathconf") else 4096
APP_FOLDERS = ("workspaces", "transcripts", "artifacts", "checkpoints")     # in an App's folder, for its sessions' files


class ContainmentError(ValueError):
    """A path is outside the allowed account root, or is a link that could escape it."""


class AccountUsageError(ToolError):
    """An account's folder can't be looked at or counted, so nobody knows how much of its disk quota is used. The text goes to
    the account's own person, so it names no path."""

    def __init__(self) -> None:
        super().__init__("this account's disk use can't be measured, because the server can't open or count "
                         "the account's folder. Ask the owner of the server to check it")


def user_root(cfg, user_id: str) -> Path:
    if user_id == OWNER_USER_ID:
        return Path(cfg.data_dir)
    if not user_id or user_id != _safe_id(user_id):
        raise ContainmentError("invalid account id")
    return Path(cfg.data_dir) / "users" / user_id


def app_root(cfg, app_id: str) -> Path:
    """App `app_id`'s folder: its store and its sessions' files."""
    from .app_stores import app_dir
    try:
        return app_dir(cfg.data_dir, app_id)
    except ValueError as e:
        raise ContainmentError("invalid App id") from e


def repos_dir(cfg, user_id: str) -> Path:
    if user_id == OWNER_USER_ID:
        return Path(cfg.repos_dir)
    return user_root(cfg, user_id) / "repos"


def workspaces_dir(cfg, user_id: str, app_id: str = "") -> Path:
    if app_id:
        return app_root(cfg, app_id) / "workspaces"
    if user_id == OWNER_USER_ID:
        return Path(cfg.workspaces_dir)
    return user_root(cfg, user_id) / "workspaces"


def transcripts_dir(cfg, user_id: str, app_id: str = "") -> Path:
    if app_id:
        return app_root(cfg, app_id) / "transcripts"
    if user_id == OWNER_USER_ID:
        return Path(cfg.transcripts_dir)
    return user_root(cfg, user_id) / "transcripts"


def checkpoints_dir(cfg, user_id: str, app_id: str = "") -> Path:
    """Host-side checkpoint stores, one directory per session. Never mounted into a sandbox."""
    if app_id:
        return app_root(cfg, app_id) / "checkpoints"
    if user_id == OWNER_USER_ID:
        return Path(cfg.data_dir) / "checkpoints"
    return user_root(cfg, user_id) / "checkpoints"


def checkpoint_roots(cfg) -> list[Path]:
    """Every `checkpoints_dir` there can be on this host: the owner's, each member's and each App's."""
    data = Path(cfg.data_dir)
    return [data / "checkpoints", *sorted(data.glob("users/*/checkpoints")), *sorted(data.glob("apps/*/checkpoints"))]


def artifacts_dir(cfg, user_id: str, app_id: str = "") -> Path:
    if app_id:
        return app_root(cfg, app_id) / "artifacts"
    if user_id == OWNER_USER_ID:
        return Path(cfg.data_dir) / "artifacts"
    return user_root(cfg, user_id) / "artifacts"


def _safe_id(user_id: str) -> str:
    text = unicodedata.normalize("NFC", (user_id or "").strip())
    if not text or text in (".", "..") or "/" in text or "\\" in text or "\x00" in text:
        return ""
    if any(ord(ch) < 32 for ch in text):
        return ""
    return text


@functools.lru_cache(maxsize=None)
def _get_file_attributes():
    assert os.name == "nt"  # the only caller has checked; it tells the type checker
    import ctypes
    from ctypes import wintypes
    fn = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
    fn.argtypes = (wintypes.LPCWSTR,)
    fn.restype = wintypes.DWORD  # ctypes' default is a signed int, which never equals INVALID_FILE_ATTRIBUTES
    return fn


def _is_link(path: Path) -> bool:
    """`is_reparse_point`, raising OSError where the look at the path fails."""
    if path.is_symlink():
        return True
    if os.name != "nt":
        return False
    try:
        import ctypes
        text = str(path)
        attrs = _get_file_attributes()(text)
        error = ctypes.get_last_error() if attrs == INVALID_FILE_ATTRIBUTES else 0
    except (AttributeError, OSError, ValueError):
        return False  # no way to look at all: as links, all folders would count as empty in account_usage_bytes
    if attrs != INVALID_FILE_ATTRIBUTES:
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    if (error in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND)
            and len(text.encode("utf-16-le", "surrogatepass")) // 2 < MAX_PATH):
        return False
    raise OSError(f"the look at {text} failed (Windows error {error})")


def is_reparse_point(path: Path) -> bool:
    """True for symlinks and Windows junctions / mount points / other reparse points, and where the look at the path
    fails. A missing file is none; a path too long for Windows may be reported as missing, so it doesn't count as that."""
    try:
        return _is_link(path)
    except OSError:
        return True


def _norm_key(path: Path) -> str:
    text = unicodedata.normalize("NFC", str(resolve_path(path)))
    return text.casefold() if os.name == "nt" else text


def _is_within(candidate: Path, root_r: Path) -> bool:
    try:
        return candidate == root_r or candidate.is_relative_to(root_r)
    except (ValueError, OSError):
        return False


def _link_leaves_root(cur: Path, root_r: Path) -> bool:
    """A reparse point whose canonical target is a different path escapes unless that target is still inside root."""
    try:
        if _norm_key(resolve_path(cur)) != _norm_key(cur):
            return not _is_within(resolve_path(cur), root_r)
    except (OSError, RuntimeError, ValueError):
        return True
    return False


def contained(path: Path, root: Path, *, allow_missing: bool = False) -> bool:
    """Whether `path` resolves strictly inside `root` without following a link out."""
    try:
        if not allow_missing and not path.exists() and not path.parent.exists():
            return False
        root_r = resolve_path(root)
        candidate = resolve_path(path)
    except (OSError, RuntimeError):
        return False
    if not _is_within(candidate, root_r):
        return False
    # Walk from candidate up to root: a reparse point anywhere in the chain can escape.
    cur = candidate
    root_key = _norm_key(root_r)
    while True:
        if is_reparse_point(cur) and _norm_key(cur) != root_key and _link_leaves_root(cur, root_r):
            return False
        if _norm_key(cur) == root_key:
            break
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent
    return _norm_key(candidate).startswith(root_key)


def require_contained(path: Path, root: Path, *, allow_missing: bool = True) -> Path:
    """Resolve `path` and raise if it is not inside `root`.

    Symlinks and Windows junctions that resolve outside `root` are refused. Cloud/volume reparse
    points (for example OneDrive) that still resolve inside `root` are allowed. When it can't be looked at, the
    ContainmentError's cause is that OSError.
    """
    try:
        root_r = resolve_path(root)
        candidate = resolve_path(path)
    except (OSError, RuntimeError) as e:
        raise ContainmentError(f"path is not usable: {e}") from e
    if _escapes_via_link(path, root_r) or _escapes_via_link(candidate, root_r):
        raise ContainmentError("linked paths are not allowed outside a checked-in owner tree")
    if not contained(candidate, root_r, allow_missing=allow_missing):
        raise ContainmentError("path escapes the account root")
    return candidate


def own_workspace(root: Path, sid: str) -> Path:
    """The workspace of session `sid` in the workspaces folder `root`, where each one is made. An erase removes no other
    session's. ContainmentError for an id that isn't the plain name of a folder in there."""
    if _safe_id(sid) != sid or not sid or Path(sid).name != sid or sid.endswith((".", " ")):
        raise ContainmentError("a session id that names no folder of its own")
    return root / sid


def is_own_workspace(path: Path, root: Path, sid: str) -> bool:
    """Whether `path` is `own_workspace(root, sid)` itself, not only a link that leads there."""
    try:
        return resolve_path(path.parent) / path.name == resolve_path(root) / own_workspace(root, sid).name
    except (OSError, RuntimeError, ValueError):     # ValueError: also for a path that no file can have
        return False


def require_own_workspace(path: Path, root: Path, sid: str) -> None:
    """Refuse to remove `path`, the workspace in the record of session `sid`, unless it is the session's own and no link out
    of `root`. The ContainmentError says why, for the log."""
    if not is_own_workspace(path, root, sid):
        raise ContainmentError("its record names another folder")
    require_contained(path, root)


def is_there(path: Path) -> bool:
    """Whether something is at `path`, a link that leads nowhere included. Nothing is where a name in it is one that no
    file there can have. OSError when it can't be told."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        if _no_such_name(e):
            return False
        if e.errno != errno.ENAMETOOLONG:
            raise
        # A name in it is too long, or only the path as a whole, whose folders can be there all the same. The part of it
        # that is short enough to be asked for tells which.
        askable = next(p for p in (path, *path.parents) if len(os.fsencode(p)) < _PATH_MAX)
        if askable == path or not is_there(askable):
            return False
        raise
    return True


def _no_such_name(e: OSError) -> bool:
    """Whether Windows refused a path since no file can have such a name."""
    return getattr(e, "winerror", None) == ERROR_INVALID_NAME


def readable(path: str | Path) -> str:
    """`path` for the log: a name in it can be no text, for example bytes that aren't UTF-8 on Linux."""
    return str(path).encode("utf-8", "backslashreplace").decode()


def read_link(path: Path) -> str:
    """Where the link `path` leads, for a person to read. '' when that can't be read: then it may be no link at all, for
    example a folder whose files are in a cloud, which Windows marks as it marks a link."""
    try:
        return readable(os.readlink(path))
    except (OSError, ValueError):       # ValueError: on Windows, for one that is neither a symlink nor a junction
        return ""


def link_target(link: Path) -> str:
    """`read_link`, with words for a place that can't be read."""
    return read_link(link) or "a place that can't be read"


def leads_to_files(path: Path) -> bool:
    """Whether `path` is a link, or may be one, to something other than an empty folder, or to nothing. False for a folder
    and where nothing is, and for a plain file that only has the mark of a link, as Windows gives one to a file that is kept
    in a cloud. OSError when it can't be told."""
    if not is_reparse_point(path):
        return False
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is not None
    except (FileNotFoundError, NotADirectoryError):
        return is_there(path) and not stat.S_ISREG(os.lstat(path).st_mode)
    except PermissionError:
        if read_link(path):     # a link all the same, to something that can't be looked at
            return True
        raise


def link_in(folder: Path) -> Path | None:
    """The first entry right in `folder` that `leads_to_files`, None where there is none, or no folder. What its owner can't
    look into gets the owner's access first, as `remove_tree` gives it. OSError when it can't be told."""
    try:
        return _link_in(folder)
    except PermissionError:
        grant_owner_access(folder)
        return _link_in(folder)


def _link_in(folder: Path) -> Path | None:
    try:
        with os.scandir(folder) as found:
            names = sorted(entry.name for entry in found)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return next((folder / name for name in names if leads_to_files(folder / name)), None)


def _in_a_circle(e: OSError) -> bool:
    return e.errno == errno.ELOOP or getattr(e, "winerror", None) == _CANT_RESOLVE_FILENAME


def lost_link(root: Path) -> str:
    """Where the link `root` leads when nothing is there, or when links lead in a circle: what is in `root` can't be told
    then, though each name in it looks missing. '' for any other `root`, also a missing one: that is an empty folder.
    OSError when it can't be looked at."""
    try:
        os.stat(root)
    except FileNotFoundError:
        return link_target(root) if is_there(root) else ""
    except OSError as e:
        if not _in_a_circle(e):
            raise
        return link_target(root)
    return ""


def _followed(path: Path) -> Path:
    """`path` without the links on the way as far as those can be read."""
    try:
        return resolve_path(path)
    except (OSError, RuntimeError):     # links in a circle, up to Python 3.12
        return path.absolute()


def places_inside(path: Path, root: Path) -> list[tuple[Path, str]]:
    """The places in the folder `root` that `path` names: its own and the one that it leads to, `_followed`. Each with the
    name of the entry of `root` that it is or is in. None when both are outside, `root` itself or a folder above it."""
    root_r = _followed(root)
    places = dict.fromkeys((_followed(path) if path.name == ".." else _followed(path.parent) / path.name, _followed(path)))
    return [(place, place.relative_to(root_r).parts[0]) for place in places
            if place != root_r and _is_within(place, root_r)]


def holds(path: Path, root: Path) -> bool:
    """Whether `path` leads to the folder `root` itself or to one above it."""
    return _is_within(_followed(root), _followed(path))


def folder_led_to(link: Path, root: Path) -> str:
    """The name of the entry of `root` that `link` leads to or into, '' when it leads out of `root`, to `root` itself or
    nowhere. OSError when that can't be told."""
    try:
        os.stat(link)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as e:
        if _in_a_circle(e) or _no_such_name(e) or e.errno == errno.ENAMETOOLONG:    # the last: a name in its target
            return ""
        # Something is there that can't be looked at: its name still says where.
    root_r, target = resolve_path(root), resolve_path(link)
    return "" if target == root_r or not _is_within(target, root_r) else target.relative_to(root_r).parts[0]


def _escapes_via_link(path: Path, root: Path) -> bool:
    """True when `path` is a symlink/junction whose target is outside `root`."""
    try:
        if not path.exists():
            return False
        redirecting = path.is_symlink()
        if not redirecting and is_reparse_point(path):
            # Junctions/mount points redirect; cloud placeholders usually resolve in place.
            redirecting = resolve_path(path) != path and not str(resolve_path(path)).casefold().startswith(
                str(path).casefold())
        if not redirecting:
            return False
        target = resolve_path(path)
        return not (target == root or target.is_relative_to(root))
    except (OSError, RuntimeError, ValueError) as e:
        raise ContainmentError(f"path is not usable: {e}") from e


def session_dirs(cfg, s: dict) -> dict[str, Path]:
    """Where session `s` keeps its files: its account's folders, or its App's for an App session. A missing row has
    no folders: guessing the owner's would put an erased App session's files there."""
    from .principal import session_user_id
    if not s:
        raise ValueError("no such session, so no session folders")
    user_id, app_id = session_user_id(s), s.get("app_id") or ""
    return {"workspaces": workspaces_dir(cfg, user_id, app_id), "transcripts": transcripts_dir(cfg, user_id, app_id),
            "checkpoints": checkpoints_dir(cfg, user_id, app_id), "artifacts": artifacts_dir(cfg, user_id, app_id)}


def ensure_app_dirs(cfg, app_id: str) -> Path:
    """Create App `app_id`'s session folders. Never follows a link out of the App's folder."""
    root = app_root(cfg, app_id)
    root.mkdir(parents=True, exist_ok=True)
    if is_reparse_point(root):
        raise ContainmentError("App storage must not be a link")
    for sub in APP_FOLDERS:
        path = root / sub
        if path.exists() and (path.is_symlink() or _escapes_via_link(path, root)):
            raise ContainmentError("App storage must not be a link")
        path.mkdir(exist_ok=True)
    return root


def ensure_user_dirs(cfg, user_id: str) -> Path:
    """Create the member (or owner) storage tree. Never follows an existing link at the root."""
    root = user_root(cfg, user_id)
    if root.exists() and (root.is_symlink() or _escapes_via_link(root, root.parent if root.parent != root else root)):
        raise ContainmentError("account root must not be a link")
    root.mkdir(parents=True, exist_ok=True)
    for sub in (repos_dir(cfg, user_id), workspaces_dir(cfg, user_id), transcripts_dir(cfg, user_id),
                artifacts_dir(cfg, user_id)):
        if sub.exists() and (sub.is_symlink() or _escapes_via_link(sub, root)):
            raise ContainmentError("account storage must not be a link")
        sub.mkdir(parents=True, exist_ok=True)
    return root


def _is_open(path: Path) -> bool:
    """Whether there is a folder at `path`: not for a missing one or a link. AccountUsageError for one that can't be
    looked at, listed or entered, which dir_size takes for an empty one."""
    try:
        if _is_link(path):
            return False
        with os.scandir(path):
            pass
        os.stat(os.path.join(path, os.curdir))  # one that is listed can still refuse a look at what is in it
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        raise AccountUsageError() from e
    return True


def _tree_bytes(path: Path) -> int:
    """Size of the folder `path` that the server keeps for an account. A folder inside it that can't be read is left
    out: the account's own programs can make one."""
    try:
        return dir_size(path) if _is_open(path) else 0
    except SizeUnknown as e:
        raise AccountUsageError() from e


def account_usage_bytes(cfg, user_id: str) -> int:
    """Aggregate size of the member root (or owner data dir trees that count toward a quota). AccountUsageError when
    a folder can't be looked at: its size is unknown, not 0.

    Does not follow symlinks/junctions. Owner accounts are not quota-capped in v1; this still
    reports the measured size for display.
    """
    if user_id == OWNER_USER_ID:
        return sum(_tree_bytes(path) for path in (
            workspaces_dir(cfg, user_id), transcripts_dir(cfg, user_id), artifacts_dir(cfg, user_id),
            repos_dir(cfg, user_id), checkpoints_dir(cfg, user_id)))
    root = user_root(cfg, user_id)
    if not _is_open(root):
        return 0
    for path in (workspaces_dir(cfg, user_id), transcripts_dir(cfg, user_id), artifacts_dir(cfg, user_id),
                 repos_dir(cfg, user_id), checkpoints_dir(cfg, user_id)):
        _is_open(path)
    return _tree_bytes(root)


def settled_usage_bytes(cfg, user_id: str) -> int:
    """`account_usage_bytes` for where a failure stops or removes something: one that passes on its own must not, so it
    is tried once more after a short wait. Blocking: run it in a thread."""
    try:
        return account_usage_bytes(cfg, user_id)
    except AccountUsageError:
        time.sleep(USAGE_RETRY_SECONDS)
        return account_usage_bytes(cfg, user_id)


def usage_view(cfg, user_id: str, limit: int) -> tuple[int, str]:
    """An account's disk use and the note on it, to show: (0, why) when it can't be measured, since a page that shows
    the account must open all the same."""
    try:
        used = account_usage_bytes(cfg, user_id)
    except AccountUsageError as e:
        log.warning("account %s: %s (%s)", user_id, e, e.__cause__)
        return 0, str(e)
    return used, quota_message(used, limit)


def quota_message(used: int, limit: int) -> str:
    def fmt(n: int) -> str:
        if n >= 2**30:
            return f"{n / 2**30:.1f} GiB"
        if n >= 2**20:
            return f"{n / 2**20:.1f} MiB"
        return f"{n} B"
    return f"this account is using {fmt(used)} of its {fmt(limit)} disk quota"
