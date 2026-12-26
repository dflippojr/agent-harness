"""The host's git reads a workspace's objects from the workspace itself and from the source its project names, however the
workspace's own git folder names others, and also when that changes at any step of a call."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from host_git import needs_host_git

from harness import changes, checkpointer, checkpoints, clone, projects, repomap, state
from harness.config import Project

pytestmark = needs_host_git
IDENTITY = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}
TEXT = "text of another repository"
SID = "0123456789"


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for key, value in IDENTITY.items():
        monkeypatch.setenv(key, value)
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(key, "@1700000000 +0000")


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


def repository(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    sh(path, "init", "-q", "-b", "main")
    return committed(path, files)


def committed(path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (path / name).write_text(text, encoding="utf-8")
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", "work")
    return path


def prepared(root: Path, packed: bool = False, folder: str = "other") -> SimpleNamespace:
    """A workspace cloned from its source, and another repository beside them that it has nothing to do with."""
    source = repository(root / "source", {"f": "1\n"})
    other = repository(root / folder, {"s": f"{TEXT}\n"})
    if packed:
        sh(other, "repack", "-a", "-d", "-q")
    ws = root / "ws"
    project = Project(name="p", repo=str(source))
    info = projects.prepare(project, ws, SID)
    (ws / "new").write_text("new\n", encoding="utf-8")
    ids = [line.split()[0] for line in sh(other, "rev-list", "--objects", "HEAD").splitlines()]
    return SimpleNamespace(root=root, source=source, other=other, ws=ws, project=project, base=info["base_commit"],
                           branch=info["branch"], commit=sh(other, "rev-parse", "HEAD"), ids=ids,
                           objects=ws / ".git" / "objects", theirs=other / ".git" / "objects")


# ---------------------------------------------------------------- ways to name another repository's objects

def quoted(path: Path | str) -> str:
    return projects._quoted(os.fsencode(str(path))).decode("ascii")


def name_it(case, line: str) -> None:
    (case.objects / "info" / "alternates").write_text(f"{line}\n", encoding="utf-8")


def by_steps(case) -> None:
    for number, line in enumerate((case.ws / "step1", case.ws / "step2", case.theirs)):
        folder = case.objects if number == 0 else case.ws / f"step{number}"
        (folder / "info").mkdir(parents=True, exist_ok=True)
        (folder / "info" / "alternates").write_text(f"{line}\n", encoding="utf-8")


def by_link(case) -> None:
    (case.root / "list").write_text(f"{case.theirs}\n", encoding="utf-8")
    (case.objects / "info" / "alternates").symlink_to(case.root / "list")


def by_linked_objects(case) -> None:
    for sha in case.ids:
        (case.objects / sha[:2]).mkdir(exist_ok=True)
        (case.objects / sha[:2] / sha[2:]).symlink_to(case.theirs / sha[:2] / sha[2:])


def by_linked_folders(case) -> None:
    for name in {sha[:2] for sha in case.ids}:
        if (case.objects / name).exists():
            os.rename(case.objects / name, case.ws / f"held-{name}")
        (case.objects / name).symlink_to(case.theirs / name)


def by_linked_pack(case) -> None:
    for path in (case.theirs / "pack").iterdir():
        (case.objects / "pack" / path.name).symlink_to(path)


def in_pack(index: Path) -> str:
    with index.open("rb") as raw:
        return subprocess.run(["git", "show-index"], cwd=index.parent, stdin=raw, capture_output=True, text=True,
                              check=True, timeout=60).stdout


def by_pack_list(case) -> None:
    """A list of several packs (`multi-pack-index`) whose pack lies outside."""
    [found] = (case.theirs / "pack").glob("*.idx")
    entries = sorted((bytes.fromhex(line.split()[1]), int(line.split()[0])) for line in in_pack(found).splitlines())
    name = os.fsencode(os.path.relpath(found, case.objects / "pack")) + b"\0"
    name += b"\0" * (-len(name) % 4)
    fanout = b"".join(sum(sha[0] <= at for sha, _ in entries).to_bytes(4, "big") for at in range(256))
    chunks = [(b"PNAM", name), (b"OIDF", fanout), (b"OIDL", b"".join(sha for sha, _ in entries)),
              (b"OOFF", b"".join(bytes(4) + offset.to_bytes(4, "big") for _, offset in entries))]
    at, table, body = 12 + 12 * (len(chunks) + 1), b"", b""
    for tag, data in chunks:
        table += tag + (at + len(body)).to_bytes(8, "big")
        body += data
    table += bytes(4) + (at + len(body)).to_bytes(8, "big")
    raw = b"MIDX" + bytes([1, 1, len(chunks), 0]) + (1).to_bytes(4, "big") + table + body
    (case.objects / "pack" / "multi-pack-index").write_bytes(raw + hashlib.sha1(raw).digest())


WAYS = {
    "a line": lambda case: name_it(case, str(case.theirs)),
    "several steps": by_steps,
    "a relative path": lambda case: name_it(case, os.path.relpath(case.theirs, case.objects)),
    "a line with quotes": lambda case: name_it(case, quoted(case.theirs)),
    "a second line": lambda case: name_it(case, f"# a comment\n{case.ws}\n{case.theirs}"),
    "a link": by_link,
    "a list for http": lambda case: (case.objects / "info" / "http-alternates").write_text(
        f"{case.theirs}\nfile://{case.theirs}\n", encoding="utf-8"),
    "linked objects": by_linked_objects,
    "linked folders": by_linked_folders,
    "a linked pack": by_linked_pack,
    "a list of packs": by_pack_list,
}
PACKED = {"a linked pack", "a list of packs"}
NOT_USED_BY_GIT = {"a list for http"}      # only git's client for plain web servers reads it


def take(case, way: str) -> None:
    """Names the other repository's objects in the workspace, and sets the session's branch to a commit there."""
    WAYS[way](case)
    (case.ws / ".git" / "refs" / "heads" / case.branch).write_text(f"{case.commit}\n", encoding="utf-8")


# ---------------------------------------------------------------- the host's calls

def merge(case):
    return projects.merge(case.project, case.ws, SID, case.branch, "main", "title")


def rewind(case):
    before = checkpoints.git_state(case.ws, case.branch)
    checkpoints.reset_branch(case.ws, case.commit, case.branch)
    checkpoints.put_git_state(case.ws, before)
    return checkpoints.head_and_branch(case.ws)


def fork(case):
    return checkpointer.Checkpointer._fork_clone({"workspace": str(case.ws)}, {"head": case.commit}, "fedcba9876",
                                                 case.root / "fork")


CALLS = {
    "show": lambda case: projects.git(case.ws, "show", f"{case.commit}:s", read_only=True),
    "show, not read-only": lambda case: projects.git(case.ws, "show", f"{case.commit}:s"),
    "snapshot": lambda case: projects.snapshot(case.ws, "work"),
    "publish": lambda case: projects.publish_local(case.project, case.ws, case.branch),
    "publish a commit": lambda case: projects.publish_local(case.project, case.ws, case.branch, case.commit),
    "merge": merge,
    "commits ahead": lambda case: projects.commits_ahead(case.ws, case.base),
    "refresh": lambda case: projects.refresh_origin(case.project, case.ws),
    "member refresh": lambda case: clone.isolated_refresh_origin(case.ws, case.source, case.root),
    "changes": lambda case: changes.workspace_changes(case.ws, case.base),
    "scan": lambda case: changes.repo_diffs(case.ws, case.base, strict=True, net=True),
    "published": lambda case: changes.published(case.ws, case.commit, [case.commit]),
    "rewind": rewind,
    "fork": fork,
    "baseline": lambda case: state.snapshot_git_baseline(case.ws),
    "repository map": lambda case: repomap._git_files(case.ws),
}


def outcome(case, call: str) -> str:
    try:
        return json.dumps(CALLS[call](case), default=str)
    except (projects.GitError, OSError, subprocess.SubprocessError) as e:
        return f"{type(e).__name__}: {e}"


def nothing_from_there(case, said: str) -> None:
    """The other repository's text and objects are in no answer and in no repository that the call wrote."""
    assert TEXT not in said, said[:2000]
    for repo in (case.source, case.ws, case.root / "fork"):
        folder = repo / ".git" / "objects"
        if not folder.is_dir():
            continue
        found = {f"{path.parent.name}{path.name}" for path in folder.glob("??/*")
                 if path.is_file() and not path.is_symlink() and not path.parent.is_symlink()}
        assert not found & set(case.ids), repo.name
        for pack in folder.glob("pack/*.idx"):
            if not pack.is_symlink():
                listed = in_pack(pack)
                assert not any(sha in listed for sha in case.ids), repo.name
    assert not list(case.root.glob("harness-*"))


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("call", CALLS)
def test_no_call_reads_the_objects_of_another_repository(tmp_path, call, way):
    case = prepared(tmp_path / "case", packed=way in PACKED)
    take(case, way)
    nothing_from_there(case, outcome(case, call))


@pytest.mark.parametrize("way", [way for way in WAYS if way not in NOT_USED_BY_GIT])
def test_each_way_is_one_that_git_knows(tmp_path, way):
    """So that the tests here test something."""
    case = prepared(tmp_path / "case", packed=way in PACKED)
    take(case, way)
    assert sh(case.ws, "show", f"{case.commit}:s") == TEXT


def test_a_line_break_in_the_other_repositorys_path(tmp_path):
    case = prepared(tmp_path / "case", folder='a "name"\nof two lines')
    name_it(case, quoted(case.theirs))
    assert sh(case.ws, "show", f"{case.commit}:s") == TEXT
    for call in ("show", "changes", "publish a commit"):
        nothing_from_there(case, outcome(case, call))


@pytest.mark.parametrize("way", ["a line", "linked objects"])
def test_a_staged_file_of_another_repository_is_not_shown(tmp_path, way):
    case = prepared(tmp_path / "case")
    blob = sh(case.other, "rev-parse", "HEAD:s")
    WAYS[way](case)
    sh(case.ws, "update-index", "--add", "--cacheinfo", f"100644,{blob},f")
    for call in ("changes", "scan", "snapshot", "publish"):
        nothing_from_there(case, outcome(case, call))


@pytest.mark.parametrize("way", ["a line", "a relative path", "linked objects"])
@pytest.mark.parametrize("kind", ["clone", "submodule", "linked worktree"])
def test_a_repository_inside_the_workspace(tmp_path, kind, way):
    case = prepared(tmp_path / "case")
    inner = case.ws / "inner"
    if kind == "clone":     # in a workspace that is no repository itself, where the Changes view shows it
        os.rename(case.ws / ".git", case.root / "held.git")
        repository(inner, {"g": "1\n"})
        objects = inner / ".git" / "objects"
    elif kind == "submodule":
        lib = repository(case.root / "lib", {"g": "1\n"})
        sh(case.ws, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(lib), "inner")
        sh(case.ws, "commit", "-q", "-m", "a submodule")
        objects = case.ws / ".git" / "modules" / "inner" / "objects"
    else:
        sh(case.ws, "worktree", "add", "-q", "inner")
        objects = case.objects
    case.objects = objects
    WAYS[way](case)
    sh(inner, "update-index", "--add", "--cacheinfo", f"100644,{sh(case.other, 'rev-parse', 'HEAD:s')},g")
    assert sh(inner, "show", f"{case.commit}:s") == TEXT
    within = None if kind == "clone" else case.ws
    for args in (("show", f"{case.commit}:s"), ("diff", "HEAD"), ("diff",)):
        said = projects.git(inner, *args, read_only=True, check=False, within=within)
        nothing_from_there(case, said.text)
    nothing_from_there(case, json.dumps(changes.workspace_changes(case.ws, case.base), default=str))


# ---------------------------------------------------------------- the same at every step of a call

class Steps:
    """Counts the steps of a call that open, list, link or change something, or that start git; calls `act` before
    number `at`."""

    def __init__(self, patch, at: int, act):
        self.count, self.at, self.act, self.busy = 0, at, act, False
        for name in ("open", "stat", "scandir", "link", "mkdir", "replace"):
            patch.setattr(os, name, self.counted(getattr(os, name)))
        patch.setattr(projects, "_run", self.counted(projects._run))
        patch.setattr(clone, "_run_clone", self.counted(clone._run_clone))

    def counted(self, real):
        def step(*args, **kwargs):
            if not self.busy and (real.__name__ in ("_run", "_run_clone") or self.in_a_git_folder(args, kwargs)):
                self.count += 1
                if self.count == self.at:
                    self.busy = True
                    try:
                        self.act()
                    finally:
                        self.busy = False
            return real(*args, **kwargs)
        return step

    @staticmethod
    def in_a_git_folder(args, kwargs) -> bool:
        """Only steps in the objects folder count: the others change nothing about what git reads there."""
        folder = kwargs.get("dir_fd", kwargs.get("src_dir_fd"))
        where = f"/proc/self/fd/{folder if folder is not None else args[0]}"
        if folder is None and not isinstance(args[0], int):
            return False
        try:
            path = os.readlink(where)
        except OSError:
            return False
        name = args[0] if folder is not None else ""
        return "/ws/.git" in path and ("/objects" in path or name == "objects")


@pytest.mark.parametrize("way", ["a line", "linked objects", "linked folders", "a linked pack"])
@pytest.mark.parametrize("call", ["show", "snapshot", "publish a commit", "changes", "member refresh", "fork"])
def test_the_same_when_it_happens_at_any_step(tmp_path, call, way):
    whole = prepared(tmp_path / "whole", packed=way in PACKED)
    with pytest.MonkeyPatch.context() as patch:
        steps = Steps(patch, 0, None)
        outcome(whole, call)
    for at in range(1, steps.count + 1):
        case = prepared(tmp_path / str(at), packed=way in PACKED)
        with pytest.MonkeyPatch.context() as patch:
            Steps(patch, at, lambda case=case: take(case, way))
            said = outcome(case, call)
        nothing_from_there(case, said)
