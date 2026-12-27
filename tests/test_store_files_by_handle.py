"""What the host stores of a workspace's files comes from inside the workspace, whatever changes there meanwhile: a
folder or a file that becomes a link while files are stored adds nothing from where the link leads. What is stored of
an ordinary workspace is what `git add` stores."""

from __future__ import annotations

import errno
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from host_git import needs_host_git

from harness import checkpoints, projects

OUTSIDE = b"kept outside the workspace\n"
IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):   # the same commit ids in every run, but for a date given
        monkeypatch.setenv(key, os.environ.get(key, "@1700000000 +0000"))


def sh(cwd: Path, *args: str, env: dict | None = None) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, stdin=subprocess.DEVNULL,
                          env={**os.environ, **(env or {})}, timeout=120).stdout


# ---------------------------------------------------------------- something changes while files are stored

class Swap:
    """A workspace with `a/b/0` and `a/b/zz`, a folder outside it with other files of these names, and one change."""

    def __init__(self, root: Path, what: str, big: int = 0):
        self.ws, self.outside, self.what = root / "ws", root / "outside", what
        for folder, text in ((self.ws, b"mine\n"), (self.outside, OUTSIDE)):
            (folder / "a" / "b").mkdir(parents=True)
            (folder / "a" / "b" / "zz").write_bytes(text)
        (self.ws / "a" / "b" / "0").write_bytes(os.urandom(big) if big else b"first\n")
        self.path = self.ws / {"folder": "a/b", "parent": "a", "file": "a/b/zz", "away and back": "a/b"}[what]
        self.held = root / "held"

    def swap(self) -> None:
        os.rename(self.path, self.held)
        self.path.symlink_to(self.outside / self.path.relative_to(self.ws))

    def undo(self) -> None:
        self.path.unlink()
        os.rename(self.held, self.path)


CHANGES = ["folder", "parent", "file", "away and back"]


def by_snapshot(ws: Path, root: Path) -> None:
    projects.snapshot(ws, "work")


def by_checkpoint(ws: Path, root: Path) -> None:
    checkpoints.Store(root / "store").snapshot(ws, "s1", 1, "", "")


STORES = [pytest.param(by_snapshot, marks=needs_host_git, id="snapshot"),
          pytest.param(by_checkpoint, marks=needs_host_git, id="checkpoint")]     # by name on Windows


def git_dir(store, case: Swap) -> Path:
    return case.ws / ".git" if store is by_snapshot else case.ws.parent / "store" / "repo.git"


def prepared(root: Path, what: str, store, big: int = 0) -> Swap:
    root.mkdir(exist_ok=True)
    case = Swap(root, what, big)
    if store is by_snapshot:
        sh(case.ws, "init", "-q", "-b", "main")
    return case


def assert_nothing_from_outside(case: Swap, store, said: str) -> None:
    repo = git_dir(store, case)
    blob = subprocess.run(["git", "hash-object", "--stdin"], input=OUTSIDE, capture_output=True, check=True,
                          cwd=case.outside).stdout.strip()
    if repo.exists():
        assert OUTSIDE not in sh(case.outside, "--git-dir", str(repo), "cat-file", "--batch-all-objects", "--batch")
        for index in [repo / "index", *repo.parent.glob("index*")]:
            if index.is_file():
                listed = sh(case.outside, "--git-dir", str(repo), "ls-files", "--stage",
                            env={"GIT_INDEX_FILE": str(index)})
                assert blob not in listed
    assert OUTSIDE.decode().strip() not in said
    assert (case.outside / "a" / "b" / "zz").read_bytes() == OUTSIDE
    left = {path.name for path in case.ws.parent.iterdir()} - {"ws", "outside", "held", "store"}
    assert left == set(), "a private copy was left behind"


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("what", CHANGES)
def test_a_link_put_there_while_a_big_file_is_stored_adds_nothing(tmp_path, caplog, store, what):
    case = prepared(tmp_path / "case", what, store, big=30 << 20)
    objects, over, swapped = git_dir(store, case) / "objects", threading.Event(), []

    def writing() -> bool:
        # In the repository, or in a folder that the host's git has for itself beside the workspace.
        return any(any(folder.rglob("tmp_obj*")) for folder in (objects, *case.ws.parent.glob("harness-files-*")))

    def change() -> None:
        while not over.is_set() and not writing():
            time.sleep(0.001)
        if over.is_set():
            return
        case.swap()
        swapped.append(True)
        if what == "away and back":
            while not over.is_set() and writing():
                time.sleep(0.001)
            over.wait(0.2)
            case.undo()
    other = threading.Thread(target=change)
    other.start()
    said = ""
    try:
        store(case.ws, case.ws.parent)
    except projects.GitError as e:
        said = str(e)
    finally:
        over.set()
        other.join()
    assert swapped, "nothing changed while the files were stored"
    assert_nothing_from_outside(case, store, said + caplog.text)


# ---------------------------------------------------------------- the same, before each single step

class Steps:
    """Counts the steps with which files are opened, looked at and given to git, and calls `act` before number `at`."""

    def __init__(self, monkeypatch, at: int, act):
        self.count, self.at, self.act, self.then = 0, at, act, None
        for name in ("open", "stat", "readlink"):
            by_handle = self.counted(getattr(os, name), lambda kwargs: kwargs.get("dir_fd") is not None)
            monkeypatch.setattr(os, name, by_handle)
        monkeypatch.setattr(projects, "_run", self.counted(projects._run, lambda kwargs: True))

    def counted(self, real, counts):
        def step(*args, **kwargs):
            if counts(kwargs):
                self.count += 1
                if self.count == self.at:
                    self.act()
                    if self.then:
                        self.at, self.act, self.then = self.at + 1, self.then, None
            return real(*args, **kwargs)
        return step


def steps(tmp_path_factory, what: str, store) -> int:
    case = prepared(tmp_path_factory.mktemp("count"), what, store)
    with pytest.MonkeyPatch.context() as patch:
        counted = Steps(patch, 0, None)
        store(case.ws, case.ws.parent)
    return counted.count


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("what", ["folder", "file", "away and back"])
def test_a_link_put_there_before_any_step_adds_nothing(tmp_path, tmp_path_factory, store, what):
    for at in range(1, steps(tmp_path_factory, what, store) + 1):
        case, said = prepared(tmp_path / str(at), what, store), ""
        with pytest.MonkeyPatch.context() as patch:
            watch = Steps(patch, at, case.swap)
            if what == "away and back":     # the step finds the link, the next one the folder
                watch.then = case.undo
            try:
                store(case.ws, case.ws.parent)
            except projects.GitError as e:
                said = str(e)
        if what == "away and back" and case.held.exists():
            case.undo()
        assert_nothing_from_outside(case, store, said)


@pytest.mark.parametrize("store", STORES)
def test_a_file_that_goes_away_while_files_are_stored_costs_no_other_file(tmp_path, monkeypatch, store):
    """Also when a repository is new in the workspace, and an index is kept from before."""
    case = prepared(tmp_path / "case", "file", store)
    ws = case.ws
    real, seen = projects.store_files, []

    def going(root, paths, *args, **kwargs):
        if "a/b/zz" in paths and (ws / "a" / "b" / "zz").exists():
            (ws / "a" / "b" / "zz").unlink()
        seen.append(list(paths))
        return real(root, paths, *args, **kwargs)
    for inner in (False, True, True):
        if inner and not (ws / "inner").exists():
            (ws / "inner").mkdir()
            sh(ws / "inner", "init", "-q", "-b", "main")
            (ws / "inner" / "f").write_text("1\n", encoding="utf-8")
            sh(ws / "inner", "add", "-A")
            sh(ws / "inner", "commit", "-q", "-m", "one")
        (ws / "a" / "b" / "zz").write_text("2\n", encoding="utf-8")
        (ws / "a" / "c").write_bytes(os.urandom(9))
        with monkeypatch.context() as patch:
            patch.setattr(projects, "store_files", going)
            store(ws, ws.parent)
        repo = git_dir(store, case)
        ref = "HEAD" if store is by_snapshot else "refs/harness/checkpoints/s1/1"
        assert sh(ws, "--git-dir", str(repo), "ls-tree", "-r", "--name-only", ref).decode().split() == [
            "a/b/0", "a/c", *(["inner" if store is by_snapshot else "inner/f"] if inner else [])]
    assert any("a/b/zz" in paths for paths in seen)


# ---------------------------------------------------------------- an ordinary workspace is stored as before

def fill(ws: Path) -> None:
    """Everything that decides how git stores a file, or that a copy could get wrong."""
    for folder in ("sub/deep", "plain", "sp ace", "linked", "attributes in a folder/.gitattributes"):
        (ws / folder).mkdir(parents=True)
    (ws / ".gitattributes").write_text("*.txt text eol=lf\n*.id ident\n*.u16 working-tree-encoding=UTF-16LE\n"
                                       "*.bin -text\n", encoding="utf-8")
    (ws / "sub" / ".gitattributes").write_text("*.txt -text\n", encoding="utf-8")
    (ws / "sub" / "deep" / ".gitattributes").write_text("a.txt text\n", encoding="utf-8")
    (ws / "linked" / ".gitattributes").symlink_to("../sub/.gitattributes")      # git follows no such link
    for folder in ("", "sub/", "sub/deep/", "linked/", "plain/", "attributes in a folder/"):
        for name in ("a.txt", "b.txt", "c.bin", "none"):
            (ws / f"{folder}{name}").write_bytes(b"one\r\ntwo\r\nthree\n")
        (ws / f"{folder}x.id").write_bytes(b"$Id$\n")
        (ws / f"{folder}y.u16").write_bytes("text ä\r\n".encode("utf-16-le"))
    (ws / "attributes in a folder" / ".gitattributes" / "file").write_bytes(b"x\r\n")
    (ws / "tool").write_text("#!/bin/sh\n", encoding="utf-8")
    (ws / "tool").chmod(0o755)
    (ws / "for others only").write_text("1\n", encoding="utf-8")
    (ws / "for others only").chmod(0o655)
    (ws / "read only").write_text("1\n", encoding="utf-8")
    (ws / "read only").chmod(0o444)
    (ws / "empty").touch()
    (ws / "large").write_bytes(bytes(range(256)) * 9000)
    with (ws / "holes").open("wb") as file:
        for at, data in ((1 << 20, b"in the middle"), (3 << 20, b"later")):
            file.seek(at)
            file.write(data)
        file.truncate(5 << 20)
    with (ws / "only a hole").open("wb") as file:
        file.truncate(1 << 20)
    os.link(ws / "large", ws / "sub" / "the same file")
    for name, to in (("link", "sub/a.txt"), ("dangling", "nowhere/at/all"), ("out", "/etc/hostname"),
                     ("folder link", "sub")):
        (ws / name).symlink_to(to)
    for name in ("sp ace/a b", "-n", "tab\tname", "line\nbreak", ":(top)x", "*.txt", "back\\slash", "é", "\"quoted\""):
        (ws / name).write_text(f"{name}\n", encoding="utf-8")
    with open(os.fsencode(ws) + b"/latin-\xe9", "wb") as file:
        file.write(b"1\n")
    (ws / ".gitignore").write_text("*.log\nbuilt/\n", encoding="utf-8")
    (ws / "a.log").write_text("1\n", encoding="utf-8")
    (ws / "built").mkdir()
    (ws / "built" / "x").write_text("1\n", encoding="utf-8")


def change(ws: Path) -> None:
    """A file for a folder, a folder for a file, a link for either, other attributes, modes, gone files."""
    (ws / "empty").unlink()
    (ws / "empty").mkdir()
    (ws / "empty" / "f").write_text("1\n", encoding="utf-8")
    os.rename(ws / "plain", ws / "moved")
    (ws / "plain").write_text("a file\n", encoding="utf-8")
    os.rename(ws / "linked", ws / "linked before")
    (ws / "linked").symlink_to("moved")
    (ws / "link").unlink()
    (ws / "link").write_text("a file\n", encoding="utf-8")
    (ws / "tool").chmod(0o644)
    (ws / "é").unlink()
    (ws / "sub" / ".gitattributes").unlink()
    for name in ("a.txt", "b.txt"):
        (ws / "sub" / name).write_bytes(b"other\r\n")
    (ws / "sub" / "deep" / "none").write_bytes(b"same length as\n")


def make_older(ws: Path) -> None:
    """Git reads a file again that is as new as its index, whatever the index says."""
    for folder, folders, files in os.walk(ws):
        if ".git" in folders and Path(folder) == ws:
            folders.remove(".git")
        for name in files:
            os.utime(os.path.join(folder, name), (1_700_000_000,) * 2, follow_symlinks=False)


def stored(store, ws: Path) -> bytes:
    store(ws, ws.parent)
    if store is by_snapshot:
        return sh(ws, "ls-tree", "-r", "-z", "HEAD")
    return sh(ws, "--git-dir", str(ws.parent / "store" / "repo.git"), "ls-tree", "-r", "-z",
              "refs/harness/checkpoints/s1/1")


def as_git_adds(ws: Path, other: Path) -> bytes:
    env = {"GIT_DIR": str(other), "GIT_WORK_TREE": str(ws)}
    if not other.exists():
        sh(ws, "init", "-q", "--bare", str(other))
    sh(ws, "-c", "core.bare=false", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "add", "-A", env=env)
    return sh(ws, "ls-tree", "-r", "-z", sh(ws, "write-tree", env=env).decode().strip(), env=env)


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("limits", [(10_000, 1 << 30), (3, 1 << 30), (10_000, 5000)], ids=["whole", "few", "small"])
def test_an_ordinary_workspace_is_stored_as_git_add_does(tmp_path, monkeypatch, store, limits):
    monkeypatch.setattr(projects, "_STORE_FILES", limits[0])
    monkeypatch.setattr(projects, "_STORE_BYTES", limits[1])
    ws, real, given = tmp_path / "ws", projects.store_files, []
    ws.mkdir()
    if store is by_snapshot:
        sh(ws, "init", "-q", "-b", "main")
    fill(ws)
    make_older(ws)
    first = stored(store, ws)
    assert first == as_git_adds(ws, tmp_path / "other.git")
    assert first.count(b"\0") > 50 and b"latin-\xe9" in first and b"a.log" not in first
    change(ws)
    monkeypatch.setattr(projects, "store_files", lambda root, paths, *args, **kwargs: (
        given.append(sorted(paths)), real(root, paths, *args, **kwargs))[1])
    second = stored(store, ws)
    assert second == as_git_adds(ws, tmp_path / "other.git")
    assert second != first and len(given) == 1
    assert "large" not in given[0] and "sub/a.txt" in given[0]      # what is as it was isn't read again
    (ws / "one more").write_text("1\n", encoding="utf-8")
    assert stored(store, ws) == as_git_adds(ws, tmp_path / "other.git")
    assert given[1] == ["one more"]


@pytest.mark.parametrize("store", STORES)
def test_a_file_that_cannot_be_read_is_an_error_that_names_it(tmp_path, monkeypatch, store):
    case, real = prepared(tmp_path / "case", "file", store), os.open
    (case.ws / "closed").write_text("1\n", encoding="utf-8")

    def refuse(path, *args, **kwargs):
        if path == "closed":        # `chmod` doesn't keep root out
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", refuse)
    with pytest.raises(projects.GitError, match="closed.*Permission denied"):
        store(case.ws, case.ws.parent)
    assert_nothing_from_outside(case, store, "")


@pytest.mark.parametrize("store", STORES)
def test_a_growing_file_is_stored_up_to_its_size_then(tmp_path, monkeypatch, store):
    case, real, write = prepared(tmp_path / "case", "file", store), projects._copy_file, projects._write_all

    def growing(fd, data):
        with (case.ws / "log").open("ab") as file:
            file.write(b"x" * (2 << 20))
        write(fd, data)

    def copy(source, name, at):
        with monkeypatch.context() as patch:
            if name == "log":
                patch.setattr(projects, "_write_all", growing)
            return real(source, name, at)
    (case.ws / "log").write_bytes(b"x" * (3 << 20))
    monkeypatch.setattr(projects, "_copy_file", copy)
    assert re.search(rb"blob [0-9a-f]+ +3145728\tlog\0", stored(store, case.ws) and sh(
        case.ws, "--git-dir", str(git_dir(store, case)), "ls-tree", "-r", "-l", "-z",
        "HEAD" if store is by_snapshot else "refs/harness/checkpoints/s1/1"))


@pytest.mark.parametrize("store", STORES)
def test_a_link_that_becomes_a_file_meanwhile_is_stored_as_the_file(tmp_path, monkeypatch, store):
    case, real = prepared(tmp_path / "case", "file", store), os.readlink
    link = case.ws / "link"
    link.symlink_to("a/b/zz")

    def readlink(path, *args, **kwargs):
        if path == "link" and link.is_symlink():
            link.unlink()
            link.write_text("a file\n", encoding="utf-8")
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "readlink", readlink)
    assert re.search(rb"100644 blob [0-9a-f]+\tlink\0", stored(store, case.ws))


@needs_host_git
def test_no_copy_lies_where_a_sandbox_reaches_it(tmp_path, monkeypatch):
    """Also not when a repository inside the workspace is staged."""
    case, real, seen = prepared(tmp_path / "case", "file", by_snapshot), projects._copy_file, []
    sh(case.ws / "a", "init", "-q", "-b", "main")

    def copy(source, name, at):
        seen.append(name)
        assert not any(os.path.samestat(os.stat(folder), os.fstat(at)) for folder, _, _ in os.walk(case.ws))
        return real(source, name, at)
    monkeypatch.setattr(projects, "_copy_file", copy)
    projects.git(case.ws / "a", "add", "-A", within=case.ws)
    assert sorted(seen) == ["0", "zz"]
    assert sh(case.ws / "a", "ls-files").decode().split() == ["b/0", "b/zz"]


@needs_host_git
@pytest.mark.parametrize("call", ["plan", "restore"])
def test_a_checkpoint_leaves_the_copies_of_another_call_alone(tmp_path, monkeypatch, call):
    """A checkpoint removes the copies that a stopped one left, not those that a plan or a restore works with."""
    case, real, others = prepared(tmp_path / "case", "file", by_snapshot), projects.store_files, []
    store = checkpoints.Store(tmp_path / "store")
    sha = store.snapshot(case.ws, "s", 1, "", "")

    def store_files(root, paths, folder, *args, **kwargs):
        if not others:
            others.append(threading.Thread(target=store.snapshot, args=(case.ws, "s", 2, "", "")))
            others[0].start()
            others[0].join(1)       # it waits, or it is done by then
        assert folder.is_dir()
        return real(root, paths, folder, *args, **kwargs)
    (tmp_path / "tmp").mkdir()
    plan = store.plan(case.ws, sha, tmp_path / "tmp")
    monkeypatch.setattr(projects, "store_files", store_files)
    if call == "plan":
        assert store.plan(case.ws, sha, tmp_path / "case").changed == []
    else:
        assert store.restore(case.ws, sha, plan) == []
    others[0].join()


# ---------------------------------------------------------------- handles, paths and disk space

@contextmanager
def few_handles(monkeypatch, most: int = 60):
    """This process has no more than `most` files open at a time beside those that are open now. (A limit for the
    process would hold for git too, which needs a handle for each level of a folder.)"""
    real, seen = os.open, []

    def counted(*args, **kwargs) -> int:
        fd = real(*args, **kwargs)
        seen.append(len(os.listdir("/dev/fd")))
        return fd
    before = len(os.listdir("/dev/fd"))
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", counted)
        yield
    assert seen and max(seen) < before + most
    assert len(os.listdir("/dev/fd")) <= before, "a handle was left open"


def deep(ws: Path, names: list[str]) -> str:
    """Make a folder in each other, with `.gitattributes` and `f` in the last one and `g` in the one above."""
    fd = os.open(ws, os.O_RDONLY)
    for n, name in enumerate(names):
        if n == len(names) - 1:
            os.close(os.open("g", os.O_CREAT | os.O_WRONLY, 0o644, dir_fd=fd))
        os.mkdir(name, dir_fd=fd)
        inner = os.open(name, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = inner
    for name, text in (("f", b"1\r\n"), (".gitattributes", b"f text\n")):
        file = os.open(name, os.O_CREAT | os.O_WRONLY, 0o644, dir_fd=fd)
        os.write(file, text)
        os.close(file)
    os.close(fd)
    return "/".join(names)


@pytest.mark.parametrize("store", STORES)
def test_a_deep_folder_takes_few_handles(tmp_path, monkeypatch, store):
    case = prepared(tmp_path / "case", "file", store)
    inside = deep(case.ws, ["d"] * 400)
    with few_handles(monkeypatch):
        store(case.ws, case.ws.parent)
    listed = stored(store, case.ws)
    blob = subprocess.run(["git", "hash-object", "--stdin"], input=b"1\n", capture_output=True, check=True).stdout.strip()
    assert b"100644 blob " + blob + f"\t{inside}/f\0".encode() in listed
    assert f"\t{inside}/.gitattributes\0".encode() in listed and f"\t{inside[:-2]}/g\0".encode() in listed
    assert {path.name for path in case.ws.parent.iterdir()} <= {"ws", "outside", "store"}
    assert not list(case.ws.parent.glob("store/files.*"))


@needs_host_git
def test_a_deep_nested_repository_takes_few_handles(tmp_path, monkeypatch):
    case = prepared(tmp_path / "case", "file", by_snapshot)
    inside = deep(case.ws, ["d"] * 400)
    inner = case.ws / inside
    sh(inner, "init", "-q", "-b", "main")
    sh(inner, "add", "-A")
    sh(inner, "commit", "-q", "-m", "one")
    with few_handles(monkeypatch):
        projects.snapshot(case.ws, "work")
    assert b"160000 commit " + sh(inner, "rev-parse", "HEAD").strip() + f"\t{inside}\0".encode() in \
        stored(by_snapshot, case.ws)


@pytest.mark.parametrize("store", STORES)
def test_a_deep_folder_leaves_nothing_when_it_cannot_be_stored(tmp_path, monkeypatch, store):
    case, real = prepared(tmp_path / "case", "file", store), projects.store_files
    deep(case.ws, ["d"] * 400)

    def store_files(*args, **kwargs):
        def fails(tree, paths):
            raise projects.GitError("no more")
        kwargs.pop("store", None)
        return real(*args[:3], fails, **kwargs)
    monkeypatch.setattr(projects, "store_files", store_files)
    with few_handles(monkeypatch), pytest.raises(projects.GitError, match="no more"):
        store(case.ws, case.ws.parent)
    assert {path.name for path in case.ws.parent.iterdir()} <= {"ws", "outside", "store"}
    assert not list(case.ws.parent.glob("store/files.*"))


@pytest.mark.parametrize("store", STORES)
def test_a_path_almost_as_long_as_git_takes_is_stored(tmp_path, store):
    case = prepared(tmp_path / "case", "file", store)
    inside = deep(case.ws, ["d" * 199] * 20)     # 4000 bytes with `f`, and the system takes 4095
    store(case.ws, case.ws.parent)
    assert f"\t{inside}/f\0".encode() in stored(store, case.ws)
    assert not list(case.ws.parent.glob("store/files.*")) and not list(case.ws.parent.glob("harness-files-*"))


def taken(folder: Path) -> int:
    """What the files below `folder` take on the disk, each once however many names it has."""
    seen = {}
    for at, _, names in os.walk(folder):
        for name in names:
            st = os.lstat(os.path.join(at, name))
            seen[st.st_dev, st.st_ino] = st.st_blocks * 512
    return sum(seen.values())


MB = 1 << 20


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("layout", ["linked", "linked, one in the other", "each its own"])
def test_copies_of_attributes_count_towards_a_batch(tmp_path, monkeypatch, store, layout):
    case, real, sizes = prepared(tmp_path / "case", "file", store), projects.store_files, []
    text, at = b"f text\n" + b"# x\n" * (MB // 4), case.ws
    first = case.ws / "one" / ".gitattributes"
    for n in range(30):
        at = (at if "other" in layout else case.ws) / (f"d{n}" if n else "one")
        at.mkdir()
        (at / "f").write_bytes(b"1\r\n")
        if n and layout != "each its own":
            os.link(first, at / ".gitattributes")
        else:
            (at / ".gitattributes").write_bytes(text)

    def store_files(root, paths, folder, *args, **kwargs):
        given = kwargs.pop("store", None) or args[0]

        def measured(tree, batch):
            sizes.append(taken(tree.parent) - taken(tree.parent / "objects"))
            return given(tree, batch)
        return real(root, paths, folder, measured, *args[1:], **kwargs)
    monkeypatch.setattr(projects, "store_files", store_files)
    monkeypatch.setattr(projects, "_STORE_BYTES", 3 * MB)
    monkeypatch.setattr(projects, "_ABOVE", 40 * MB, raising=False)
    store(case.ws, case.ws.parent)
    assert sizes and max(sizes) < 6 * MB
    monkeypatch.undo()
    assert stored(store, case.ws) == as_git_adds(case.ws, tmp_path / "plain")


@pytest.mark.parametrize("store", STORES)
def test_attributes_too_large_for_git_are_not_copied_to_be_read(tmp_path, monkeypatch, store):
    case, real, copied = prepared(tmp_path / "case", "file", store), projects._copy_file, []
    for name, size in (("large", 100 * MB), ("less", 100 * MB - 1)):    # git reads less than 100 MB
        (case.ws / name).mkdir()
        (case.ws / name / "f").write_bytes(b"1\r\n")
        with open(case.ws / name / ".gitattributes", "wb") as file:
            file.write(b"f text\n#")
            file.truncate(size)
    (case.ws / ".gitignore").write_text(".gitattributes\n", encoding="utf-8")

    def copy(source, target, *args, **kwargs):
        copied.append(os.fstat(source).st_size)
        return real(source, target, *args, **kwargs)
    monkeypatch.setattr(projects, "_copy_file", copy)
    monkeypatch.setattr(projects, "_ABOVE", 100 * MB, raising=False)
    store(case.ws, case.ws.parent)
    assert max(copied) == 100 * MB - 1
    assert stored(store, case.ws) == as_git_adds(case.ws, tmp_path / "plain")


@pytest.mark.parametrize("store", STORES)
def test_attributes_that_fill_a_batch_leave_room_for_a_file(tmp_path, monkeypatch, store):
    case = prepared(tmp_path / "case", "file", store)
    (case.ws / ".gitattributes").write_bytes(b"0 text\n" + b"# x\n" * 1000)
    monkeypatch.setattr(projects, "_STORE_BYTES", 2000)
    assert stored(store, case.ws) == as_git_adds(case.ws, tmp_path / "plain")


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("files", ["in the last folder", "in each folder"])
def test_attributes_on_the_way_to_one_file_have_a_limit(tmp_path, monkeypatch, store, files):
    """They all count, also those that were copied for a file before it."""
    case, at = prepared(tmp_path / "case", "file", store), tmp_path / "case" / "ws"
    for n in range(8):
        at = at / f"d{n}"
        at.mkdir()
        (at / ".gitattributes").write_bytes(b"# x\n" * (MB // 4))
        if files == "in each folder":
            (at / "f").write_bytes(b"1\n")
    (at / "f").write_bytes(b"1\n")
    monkeypatch.setattr(projects, "_ABOVE", 3 * MB, raising=False)
    with pytest.raises(projects.GitError, match=r"'d0/d1/d2/d3/\.gitattributes' and those above it are larger than 3 MB"):
        store(case.ws, case.ws.parent)
    assert not list(case.ws.parent.glob("store/files.*")) and not list(case.ws.parent.glob("harness-files-*"))
    monkeypatch.setattr(projects, "_ABOVE", 8 * MB, raising=False)
    assert stored(store, case.ws) == as_git_adds(case.ws, tmp_path / "plain")


@pytest.mark.parametrize("store", STORES)
def test_many_files_in_a_deep_folder_take_no_step_for_each_level(tmp_path, monkeypatch, store):
    case = prepared(tmp_path / "case", "file", store)
    inside = deep(case.ws, ["d"] * 300)
    fd = os.open(case.ws, os.O_RDONLY)
    for name in inside.split("/"):
        inner = os.open(name, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = inner
    for n in range(300):
        os.close(os.open(f"f{n}", os.O_CREAT | os.O_WRONLY, 0o644, dir_fd=fd))
    os.close(fd)
    looked = []

    class Made(dict):
        def __contains__(self, parts) -> bool:
            looked.append(len(parts))
            return super().__contains__(parts)
    real = projects._Copies.__init__

    def init(self, *args):
        real(self, *args)
        self.made = Made(self.made)
    monkeypatch.setattr(projects._Copies, "__init__", init)
    store(case.ws, case.ws.parent)
    assert f"\t{inside}/f299\0".encode() in stored(store, case.ws)
    assert sum(looked) < 1_000_000      # 300 files with 300 folders above each: 14 million when each looks at all


@pytest.mark.parametrize("store", STORES)
def test_a_pipe_as_attributes_is_not_copied(tmp_path, store):
    """Git's own listing would wait at a pipe in the workspace, so only the copy is tried here."""
    case, folder = prepared(tmp_path / "case", "file", store), tmp_path / "copies"
    folder.mkdir()
    os.mkfifo(case.ws / "a" / ".gitattributes")

    def seen(tree, paths):
        assert paths == ["a/b/zz"] and not (tree / "a" / ".gitattributes").exists()
        return projects.GitResult(0, "", "")
    assert projects.store_files(case.ws.resolve(), ["a/b/zz"], folder, seen)[1] == []
    with pytest.raises(projects.GitError, match="unsupported file type"):
        projects.store_files(case.ws.resolve(), ["a/.gitattributes"], folder, seen)


@needs_host_git
def test_a_folder_that_is_gone_leads_no_later_file_astray(tmp_path):
    """The walk to it ends in the folder above it, where files can have the same names."""
    ws, folder, seen = tmp_path / "ws", tmp_path / "copies", {}
    (ws / "a" / "b").mkdir(parents=True)
    folder.mkdir()
    for name in ("a/1", "a/2", "a/b/2"):
        (ws / name).write_text(name, encoding="utf-8")

    def store(tree, paths):
        seen.update({path: (tree / path).read_text(encoding="utf-8") for path in paths})
        return projects.GitResult(0, "", "")
    missed = projects.store_files(ws.resolve(), ["a/1", "a/b/gone/deeper/x", "a/2", "a/b/2"], folder, store)[1]
    assert missed == ["a/b/gone/deeper/x"] and seen == {name: name for name in ("a/1", "a/2", "a/b/2")}


@pytest.mark.parametrize("store", STORES)
def test_large_attributes_above_many_files_are_not_read_again_for_each(tmp_path, monkeypatch, store):
    """All that git reads for one file is read again in the next batch, so it has to be much less than a batch."""
    case, at, real, batches = prepared(tmp_path / "case", "file", store), tmp_path / "case" / "ws", \
        projects.store_files, []
    for n, size in enumerate([100 * MB - 1] * 10 + [24 * MB + 10]):     # 1 GB together
        at = at / f"d{n}"
        at.mkdir()
        with open(at / ".gitattributes", "wb") as file:
            file.truncate(size)
    (case.ws / ".gitignore").write_text(".gitattributes\n", encoding="utf-8")
    for n in range(6):
        (at / f"f{n}").write_bytes(b"%d\n" % n)

    def store_files(root, paths, folder, *args, **kwargs):
        given = kwargs.pop("store", None) or args[0]

        def counted(tree, batch):
            batches.append(len(batch))
            return given(tree, batch)
        return real(root, paths, folder, counted, *args[1:], **kwargs)
    monkeypatch.setattr(projects, "store_files", store_files)
    with pytest.raises(projects.GitError, match=r"'d0/\.gitattributes' and those above it are larger than 10 MB together"):
        store(case.ws, case.ws.parent)
    assert len(batches) <= 1
    assert not list(case.ws.parent.glob("store/files.*")) and not list(case.ws.parent.glob("harness-files-*"))


@pytest.mark.parametrize("store", STORES)
def test_attributes_that_change_between_two_names_are_read_again(tmp_path, monkeypatch, store):
    """A copy stands for the file's other names only while the file is the same."""
    case, real, then = prepared(tmp_path / "case", "file", store), projects._Copies._copy_attributes, []
    for name in ("one", "two"):
        (case.ws / name).mkdir()
        (case.ws / name / "f").write_bytes(b"1\n")
    (case.ws / "one" / ".gitattributes").write_bytes(b"# first\n")
    os.link(case.ws / "one" / ".gitattributes", case.ws / "two" / ".gitattributes")

    def copy(*args):
        real(*args)
        if not then:
            then.append((case.ws / "two" / ".gitattributes").write_bytes(b"# the second\n"))
    monkeypatch.setattr(projects._Copies, "_copy_attributes", copy)
    store(case.ws, case.ws.parent)      # and not a second time, which would make up for it
    repo = git_dir(store, case)
    commit = sh(tmp_path, "--git-dir", str(repo), "for-each-ref", "--format=%(objectname)").split()[0].decode()
    assert sh(tmp_path, "--git-dir", str(repo), "show", f"{commit}:two/.gitattributes") == b"# the second\n"


def test_a_link_in_place_of_a_private_folder_is_not_followed(tmp_path):
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "x").write_bytes(b"1\n")
    (tmp_path / "files.zz").symlink_to(tmp_path / "kept")
    with pytest.raises(OSError):
        projects._remove_folder(tmp_path / "files.zz")
    assert (tmp_path / "kept" / "x").read_bytes() == b"1\n"


@needs_host_git
def test_a_checkpoint_removes_no_files_behind_a_link_among_its_copies(tmp_path):
    case = prepared(tmp_path / "case", "file", by_checkpoint)
    (tmp_path / "case" / "store").mkdir()
    (tmp_path / "case" / "store" / "files.zz").symlink_to(case.outside)
    by_checkpoint(case.ws, case.ws.parent)
    assert (case.outside / "a" / "b" / "zz").read_bytes() == OUTSIDE
