"""The Changes view, the secret scan and the gate of a merge read a workspace's files from inside the workspace, whatever
changes there meanwhile, and say about an ordinary workspace what `git diff` says."""

from __future__ import annotations

import array
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git

from harness import changes, projects, secret_scan

pytestmark = needs_host_git
OUTSIDE = "kept outside the workspace"
IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}
CALLS = {
    "view": changes.workspace_changes,
    "scan": lambda ws, base: changes.repo_diffs(ws, base, strict=True),
    "merge": lambda ws, base: changes.repo_diffs(ws, base, strict=True, net=True),
}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(key, "@1700000000 +0000")


def sh(cwd: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", "-c", "protocol.file.allow=always", *args], cwd=cwd, check=check, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


def repository(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    write(path, files)
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", "one")
    return path


def write(path: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- something changes while the files are read

LARGE = "".join(f"{number}\n" for number in range(40_000))     # several times what a pipe holds, and the view shows it all


def prepared(root: Path, where: str, large: bool = True, upper: bool = False) -> SimpleNamespace:
    """A workspace with changed or new files `a/0`, large, and `a/zz`, and `outside` with files of the same names."""
    first = LARGE if large else "0\n"
    kind, _, place = where.partition(" in ")
    files = {"a/0": "", "a/zz": "old\n"} if kind == "changed" else {"b": "b\n"}
    ws = root / "ws"
    if place == "a submodule":
        library = repository(root / "library", files)
        repository(ws, {"f": "1\n"})
        sh(ws, "submodule", "add", "-q", str(library), "lib")
        sh(ws, "commit", "-q", "-m", "a submodule")
    elif place == "a nested repository":
        repository(ws / "lib", files)
    else:
        repository(ws, files)
    at = ws / "lib" if place else ws
    write(at, {"a/0": first, "a/zz": "mine\n"})
    outside = root / "outside"
    if upper:       # the folder above the repository, or the repository's own, and one like it outside
        repository(outside, files)
    write(outside / "a", {"0": first, "zz": f"{OUTSIDE}\n"})
    if not large:       # a new one beside the changed one
        write(at, {"a/new": "mine\n"})
        write(outside / "a", {"new": f"{OUTSIDE}\n"})
    base = sh(ws, "rev-parse", "HEAD", check=False) if (ws / ".git").exists() else None
    if upper:
        return SimpleNamespace(root=root, ws=ws, folder=at, outside=outside, base=base)
    return SimpleNamespace(root=root, ws=ws, folder=at / "a", outside=outside / "a", base=base)


def swap(case) -> None:
    os.rename(case.folder, case.root / "held")
    case.folder.symlink_to(case.outside)


WHERE = [f"{kind}{place}" for kind in ("changed", "untracked")
         for place in ("", " in a submodule", " in a nested repository")]


class WhileGitPrints:
    """Calls `act` once, while a git of the host's waits for its output to be read: it has printed as much as the pipe
    holds, so what comes after that isn't read yet."""

    def __init__(self, patch, act):
        self.act, self.real, self.done = act, subprocess.run, False
        patch.setattr(projects.subprocess, "run", self.run)

    def run(self, args, **kwargs):
        import fcntl      # not on Windows, where these tests are skipped
        import termios
        if self.done or kwargs.get("input") is not None:
            return self.real(args, **kwargs)
        for key in ("capture_output", "timeout", "input"):
            kwargs.pop(key, None)
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as git:
            size, before = array.array("i", [0]), -1
            while git.poll() is None and not self.done:
                fcntl.ioctl(git.stdout.fileno(), termios.FIONREAD, size)
                if size[0] >= 1 << 15 and size[0] == before:
                    self.done = True
                    self.act()
                before = size[0]
                time.sleep(0.05)
            out, err = git.communicate(timeout=60)
        return subprocess.CompletedProcess(args, git.returncode, out, err)


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("call", CALLS)
def test_a_folder_that_becomes_a_link_while_git_prints(tmp_path, monkeypatch, call, where):
    case = prepared(tmp_path, where)
    during = WhileGitPrints(monkeypatch, lambda: swap(case))
    said = json.dumps(CALLS[call](case.ws, case.base), default=str)
    assert during.done and case.folder.is_symlink()
    assert OUTSIDE not in said
    assert "+mine" in said


class Steps:
    """Counts the starts of git, and what the harness opens or looks at in the work tree by a handle; calls `act` before
    number `at`."""

    def __init__(self, patch, at: int, act):
        self.count, self.at, self.act, self.busy, self.readlink = 0, at, act, False, os.readlink
        for name in ("open", "stat", "readlink"):
            patch.setattr(os, name, self.counted(getattr(os, name)))
        patch.setattr(projects, "_run", self.counted(projects._run))

    def counted(self, real):
        def step(*args, **kwargs):
            if not self.busy and (real.__name__ == "_run" or self.in_the_work_tree(kwargs.get("dir_fd"))):
                self.count += 1
                if self.count == self.at:
                    self.busy = True
                    try:
                        self.act()
                    finally:
                        self.busy = False
            return real(*args, **kwargs)
        return step

    def in_the_work_tree(self, folder: int | None) -> bool:
        try:
            path = "" if folder is None else f"{self.readlink(f'/proc/self/fd/{folder}')}/"
        except OSError:
            return False
        return "/ws/" in path and "/.git/" not in path


@pytest.mark.parametrize(("where", "upper"), [
    *((where, False) for where in WHERE[:3]), *((where, True) for where in WHERE[1:3])])
def test_a_folder_that_becomes_a_link_before_any_step(tmp_path, where, upper):
    """With a changed and a new file. `upper`: the whole folder of the submodule or nested repository does."""
    def said(case) -> str:
        try:
            return json.dumps(CALLS["merge"](case.ws, case.base), default=str)
        except projects.GitError as e:
            return str(e)
    with pytest.MonkeyPatch.context() as patch:
        steps = Steps(patch, 0, None)
        assert "+mine" in said(prepared(tmp_path / "whole", where, False, upper))
    assert steps.count > 10
    for at in range(1, steps.count + 1):
        case = prepared(tmp_path / str(at), where, False, upper)
        with pytest.MonkeyPatch.context() as patch:
            Steps(patch, at, lambda case=case: swap(case))
            assert OUTSIDE not in said(case), at


# ---------------------------------------------------------------- what `git diff` says

def as_git_says(ws: Path, base: str) -> str:
    return sh(ws, "diff", "--text", base)


def in_conflict(ws: Path) -> None:
    sh(ws, "config", "core.filemode", "false")
    sh(ws, "update-index", "--chmod=+x", "f")
    sh(ws, "commit", "-q", "-m", "executable")
    sh(ws, "checkout", "-q", "-b", "other")
    write(ws, {"f": "theirs\n"})
    sh(ws, "commit", "-qam", "theirs")
    sh(ws, "checkout", "-q", "main")
    write(ws, {"f": "ours\n"})
    sh(ws, "commit", "-qam", "ours")
    sh(ws, "merge", "-q", "other", check=False)
    os.chmod(ws / "f", 0o644)


def staged(ws: Path, *entries: tuple[str, str, int, str]) -> None:
    """Conflicts, as `git ls-files -u` lists them."""
    for path in {entry[3] for entry in entries}:
        sh(ws, "update-index", "--force-remove", path)
    subprocess.run(["git", "update-index", "--index-info"], cwd=ws, check=True, text=True,
                   input="".join(f"{mode} {blob} {stage}\t{path}\n" for mode, blob, stage, path in entries))


def link_in_conflict(ws: Path) -> None:
    """On a system without links; the file is as on our side."""
    sh(ws, "config", "core.symlinks", "false")
    ours = sh(ws, "hash-object", "-w", "g")
    staged(ws, ("100644", sh(ws, "rev-parse", "HEAD:f"), 1, "f"), ("120000", ours, 2, "f"))
    write(ws, {"f": "1\n"})


def executable_in_conflict(ws: Path) -> None:
    """The file is as on our side."""
    sh(ws, "config", "core.filemode", "false")
    blob = sh(ws, "rev-parse", "HEAD:f")
    staged(ws, ("100755", blob, 2, "f"), ("100644", sh(ws, "rev-parse", "HEAD:g"), 3, "f"))
    os.chmod(ws / "f", 0o644)


def submodule_in_conflict(ws: Path) -> None:
    """One that isn't checked out, and one that is."""
    os.unlink(ws / "f")
    (ws / "f").mkdir()
    inner = repository(ws / "checked", {"a": "1\n"})
    staged(ws, ("160000", "1" * 40, 3, "f"), ("160000", "2" * 40, 2, "checked"),
           ("160000", sh(inner, "rev-parse", "HEAD"), 3, "checked"))


def not_convertible(ws: Path) -> None:
    write(ws, {".gitattributes": "f working-tree-encoding=UTF-16\n"})


def odd_names(ws: Path) -> None:
    sh(ws, "config", "core.protectNTFS", "false")
    write(ws, {"back\\slash": "1\n", "git~1": "1\n"})
    sh(ws, "add", "-A")
    write(ws, {"back\\slash": "2\n", "git~1": "2\n"})


def attributes_of_its_own(ws: Path) -> None:
    write(ws, {"d/f.py": "".join(f"def g{n}():\n    x = {n}\n    y = {n}\n    z = {n}\n    a = {n}\n" for n in range(9))})
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "python")
    write(ws, {"d/.gitattributes": "*.py diff=python\n"})
    text = (ws / "d" / "f.py").read_text(encoding="utf-8")
    write(ws, {"d/f.py": text.replace("a = 7", "a = 8")})


def intended(ws: Path) -> None:
    write(ws, {"later": "1\n", "gone": "1\n"})
    sh(ws, "add", "-N", "later", "gone")
    os.unlink(ws / "gone")


def another_kind(ws: Path) -> None:
    os.unlink(ws / "f")
    (ws / "f").symlink_to("g")
    os.unlink(ws / "g")
    write(ws, {"g/inside": "1\n"})


@pytest.mark.parametrize("change", [in_conflict, link_in_conflict, executable_in_conflict, submodule_in_conflict,
                                    not_convertible, odd_names, attributes_of_its_own, intended,
                                    another_kind], ids=lambda change: change.__name__)
def test_the_view_says_what_git_diff_says(tmp_path, change):
    ws = repository(tmp_path / "ws", {"f": "1\n2\n", "g": "1\n", "same": "1\n"})
    change(ws)
    base = sh(ws, "rev-parse", "HEAD")
    write(ws, {"changed": "1\n"})
    sh(ws, "add", "-N", "changed")
    said = changes.repo_diffs(ws, base, strict=True)[0]["diff"]
    tracked = as_git_says(ws, base)
    assert tracked and said.startswith(f"{tracked}\n")


@pytest.mark.parametrize("files", [1, 2, 3])
def test_the_view_is_the_same_in_small_batches(tmp_path, monkeypatch, files):
    ws = repository(tmp_path / "ws", {f"d{n}/f": f"{n}\n" for n in range(7)})
    base = sh(ws, "rev-parse", "HEAD")
    write(ws, {name: f"edited {name}\n" for n in range(7) for name in (f"d{n}/f", f"d{n}/new", f"new{n}")})
    whole = [changes.repo_diffs(ws, base, strict=True, net=net) for net in (False, True)]
    monkeypatch.setattr(projects, "_STORE_FILES", files)
    assert [changes.repo_diffs(ws, base, strict=True, net=net) for net in (False, True)] == whole
    assert whole[0][0]["diff"].count("+edited") == 21


@pytest.mark.parametrize("tracked", [True, False])
def test_a_file_that_cannot_be_read(tmp_path, monkeypatch, tracked):
    ws = repository(tmp_path / "ws", {"f": "1\n", "g": "1\n"})
    base = sh(ws, "rev-parse", "HEAD")
    name = "f" if tracked else "new2"
    write(ws, {"new1": "one\n", "new2": "two\n", "new3": "three\n", "f": "edited\n"})
    real = os.open

    def refused(path, *args, **kwargs):
        if path == name and kwargs.get("dir_fd") is not None and not args[0] & os.O_CREAT:
            raise PermissionError(13, "Permission denied", name)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", refused)
    with pytest.raises(projects.GitError, match="could not read"):
        changes.repo_diffs(ws, base, strict=True)
    said = changes.repo_diffs(ws, base)[0]["diff"]
    assert "+one" in said and "+three" in said and ("+two" in said) is tracked


@pytest.mark.parametrize("before", [True, False])
def test_a_file_that_git_takes_into_no_index(tmp_path, before):
    """A link named `.gitmodules`: the view shows the rest, the scan says that it can't be read."""
    ws = repository(tmp_path / "ws", {"f": "1\n", **({".gitmodules": ""} if before else {})})
    base = sh(ws, "rev-parse", "HEAD")
    write(ws, {"f": "edited\n", "new": "new\n"})
    (ws / ".gitmodules").unlink(missing_ok=True)
    (ws / ".gitmodules").symlink_to("f")
    [said] = changes.workspace_changes(ws, base)["repos"]
    assert "+edited" in said["diff"] and "+new" in said["diff"]
    assert ".gitmodules" in {file["path"] for file in said["files"]}
    if before:
        with pytest.raises(projects.GitError, match="could not store '.gitmodules'"):
            changes.repo_diffs(ws, base, strict=True)


CLOSED = [("lib", 0), ("lib", 0o100), ("lib", 0o400), ("lib/.git", 0), ("lib/.git", 0o400), ("lib/.git/HEAD", 0),
          ("lib/.git/objects", 0), ("lib/.git/index", 0), ("above", 0), ("above", 0o100)]


@pytest.mark.parametrize(("name", "mode"), CLOSED)
def test_a_repository_inside_that_cannot_be_opened(tmp_path, name, mode):
    """The view names it and shows the others; the scan and the gate of a merge say that it can't be read."""
    if os.geteuid() == 0:
        pytest.skip("root opens every folder")
    ws = tmp_path / "ws"
    for repo in ("lib", "above/deep", "mine"):
        write(repository(ws / repo, {"f": "1\n"}), {"f": f"edited in {repo}\n"})
    closed = name.partition("/")[0]
    (ws / name).chmod(mode)
    try:
        repos = {repo["path"]: repo for repo in changes.workspace_changes(ws)["repos"]}
        assert repos.pop(closed)["unread"] == ["."]
        assert sorted(repos) == sorted({"lib", "above/deep", "mine"} - {closed, f"{closed}/deep"})
        assert all(f"+edited in {path}" in repo["diff"] and not repo["unread"] for path, repo in repos.items())
        diffs = changes.repo_diffs(ws)
        assert closed in secret_scan._unreadable(diffs) + secret_scan._unread(diffs)
        for net in (False, True):
            with pytest.raises(projects.GitError) as refused:
                changes.repo_diffs(ws, strict=True, net=net)
            assert str(tmp_path) not in str(refused.value)
    finally:
        (ws / name).chmod(0o755)


def test_a_folder_without_a_repository_is_named_by_its_name(tmp_path):
    (tmp_path / "ws").mkdir()
    with pytest.raises(projects.GitError, match="'ws' is not a git repository") as refused:
        projects.git(tmp_path / "ws", "status")
    assert str(tmp_path) not in str(refused.value)


def test_nothing_is_left_and_the_workspace_is_as_it_was(tmp_path):
    case = prepared(tmp_path, "changed", large=False)

    def everything() -> dict:
        return {str(path): path.read_bytes() if path.is_file() else b"" for path in sorted(tmp_path.rglob("*"))}
    before = everything()
    for call in CALLS.values():
        call(case.ws, case.base)
    assert everything() == before
