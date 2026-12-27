"""Changes, Push and Merge read a repository with a fixed number of git processes (#1165).

`repo_diffs` and `commit_diffs` feed the diff viewer and the secret scan, so their output is pinned byte for byte
(`tests/fixtures/changes_golden.json`) on a workspace with many kinds of untracked file, a UTF-16 file, a merge, an
empty commit and a submodule pointer move. Set HARNESS_WRITE_CHANGES_GOLDEN=1 to write the file again.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from harness import changes, projects

from host_git import needs_host_git

GOLDEN = Path(__file__).parent / "fixtures" / "changes_golden.json"
# Building the fixture and reading it use no global or system git config, which could change the output.
pytestmark = pytest.mark.usefixtures("no_git_config")
IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


@pytest.fixture
def no_git_config(tmp_path, monkeypatch):
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


class Clock:
    """Commits with fixed authors and dates, so their ids are the same on every run."""

    def __init__(self) -> None:
        self.tick = 0

    def sh(self, repo: Path, *args: str) -> str:
        self.tick += 1
        date = f"{1_700_000_000 + self.tick * 60} +0000"
        env = {**os.environ, **IDENTITY, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        return subprocess.run(["git", "-C", str(repo), "-c", "protocol.file.allow=always",
                               "-c", "core.autocrlf=false", *args],
                              check=True, capture_output=True, text=True, env=env).stdout.strip()

    def init(self, path: Path) -> Path:
        path.mkdir(parents=True)
        self.sh(path, "init", "-q", "-b", "main")
        return path

    def commit(self, repo: Path, message: str) -> str:
        self.sh(repo, "add", "-A")
        self.sh(repo, "commit", "-q", "--allow-empty", "-m", message)
        return self.sh(repo, "rev-parse", "HEAD")


def utf16(lines: list[str]) -> bytes:
    return b"\xff\xfe" + "".join(f"{line}\n" for line in lines).encode("utf-16-le")


def with_submodule(clock: Clock, tmp_path: Path) -> Path:
    """A new workspace repository with a library added as a submodule at vendor/lib (not committed yet)."""
    lib = clock.init(tmp_path / "lib")
    (lib / "lib.py").write_text("LIB = 1\n")
    clock.commit(lib, "lib")
    ws = clock.init(tmp_path / "ws")
    clock.sh(ws, "submodule", "add", "-q", str(lib), "vendor/lib")
    return ws


def build(tmp_path: Path, untracked: int = 0, commits: int = 0) -> tuple[Path, str]:
    """A workspace with a checked-out submodule, history since `base` and untracked files of every kind."""
    clock = Clock()
    ws = with_submodule(clock, tmp_path)
    (ws / "app.py").write_text("".join(f"line {i}\n" for i in range(20)))
    (ws / "notes.txt").write_bytes(utf16([f"note {i}" for i in range(20)]))
    (ws / ".gitmodules").write_text('[submodule "vendor/lib"]\n\tpath = vendor/lib\n\turl = ../lib\n')
    base = clock.commit(ws, "base")

    # History: an edit in the middle of a UTF-16 file (read again whole), a rename, a merge, an empty commit and a
    # submodule pointer move whose submodule commit adds content.
    (ws / "notes.txt").write_bytes(utf16([f"note {i}" if i != 10 else "changed" for i in range(20)]))
    clock.commit(ws, "utf-16 edit")
    clock.sh(ws, "mv", "app.py", "main.py")
    clock.commit(ws, "rename")
    clock.sh(ws, "checkout", "-q", "-b", "side")
    (ws / "side.txt").write_text("side\n")
    clock.commit(ws, "side")
    clock.sh(ws, "checkout", "-q", "main")
    (ws / "main.txt").write_text("main\n")
    clock.commit(ws, "main")
    clock.sh(ws, "merge", "-q", "--no-ff", "side", "-m", "merge side")
    clock.commit(ws, "empty")
    sub = ws / "vendor" / "lib"
    (sub / "more.py").write_text("MORE = 2\n")
    clock.commit(sub, "more")
    clock.commit(ws, "move the submodule")
    for i in range(commits):
        (ws / f"c{i}.txt").write_text(f"commit {i}\n")
        clock.commit(ws, f"commit {i}")

    # The working tree: a tracked edit and untracked files.
    (ws / "main.py").write_text("".join(f"line {i}\n" for i in range(21)))
    (ws / "a b.txt").write_text("spaces\n")
    (ws / "ünïcödé.txt").write_text("non-ascii\n")
    (ws / "u16.txt").write_bytes(utf16(["untracked", "utf-16"]))
    (ws / "a.txt").write_text("a\n")
    (ws / "a-b.txt").write_text("a-b\n")
    (ws / "a").mkdir()
    (ws / "a" / "b.txt").write_text("a/b\n")
    (ws / "deep" / "er").mkdir(parents=True)
    (ws / "deep" / "er" / "x.txt").write_text("deep\n")
    (ws / "run.sh").write_text("#!/bin/sh\n")
    (ws / "run.sh").chmod(0o755)
    (ws / "empty.txt").write_bytes(b"")
    (ws / "nonl.txt").write_text("no newline")
    (ws / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (ws / "bin.dat").write_bytes(b"\x00\x01\x02binary")
    (ws / "link").symlink_to("a b.txt")
    (ws / ".gitattributes").write_text("enc.txt working-tree-encoding=UTF-16\n")
    (ws / "enc.txt").write_bytes("encoded\n".encode("utf-16"))
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "x.pyc").write_bytes(b"pyc")
    nested = clock.init(ws / "nested")
    (nested / "inner.txt").write_text("inner\n")
    clock.commit(nested, "inner")
    (sub / "sub-untracked.txt").write_text("inside the submodule\n")
    for i in range(untracked):
        (ws / "many" / f"file {i} ü.txt").parent.mkdir(exist_ok=True)
        (ws / "many" / f"file {i} ü.txt").write_text(f"untracked {i}\n")
    return ws, base


def snapshot(diffs: list[dict]) -> list[dict]:
    """`repo_diffs` output as JSON (the repository's own path left out)."""
    return [{k: v for k, v in d.items() if k != "repo"} for d in diffs]


def read_all(ws: Path, base: str) -> dict:
    return {f"strict={strict},net={net}": snapshot(changes.repo_diffs(ws, base, strict=strict, net=net))
            for strict in (False, True) for net in (False, True)}


@needs_host_git
def test_output_matches_the_pinned_snapshot(tmp_path):
    ws, base = build(tmp_path)
    got = read_all(ws, base)
    got["commit_diffs"] = changes.commit_diffs(ws, base, strict=True)
    if os.environ.get("HARNESS_WRITE_CHANGES_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    for key in want:
        assert got[key] == want[key], key
    [entry] = got["strict=True,net=False"]
    assert len(entry["commits"]) == 7  # every commit in base..HEAD, the side branch's too
    for name in ("a b.txt", "ünïcödé.txt", "u16.txt", "a/b.txt", "deep/er/x.txt", "enc.txt", "link", "run.sh",
                 "empty.txt", "vendor/lib/sub-untracked.txt"):
        assert f"diff --git a/{name} b/{name}\n" in entry["diff"], name


def count_processes(monkeypatch) -> list:
    """Every process started from here on, however it is started."""
    started: list = []

    class Counted(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            started.append(args)
            super().__init__(args, *rest, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", Counted)
    return started


@needs_host_git
def test_git_processes_do_not_grow_with_untracked_files_or_commits(tmp_path, monkeypatch):
    started = count_processes(monkeypatch)
    for strict, net in ((True, False), (True, True), (False, False)):
        counts = {}
        for untracked, commits in ((0, 0), (30, 0), (0, 15), (30, 15)):
            ws, base = build(tmp_path / f"{strict}-{net}-{untracked}-{commits}", untracked, commits)
            started.clear()
            [entry] = changes.repo_diffs(ws, base, strict=strict, net=net)
            counts[(untracked, commits)] = len(started)
            assert len(entry["commits"]) == 7 + commits
            assert entry["diff"].count("+++ b/many/") == untracked
        assert len(set(counts.values())) == 1, (strict, net, counts)


@needs_host_git
def test_the_real_indexes_are_unchanged(tmp_path):
    ws, base = build(tmp_path)
    indexes = [ws / ".git" / "index", ws / ".git" / "modules" / "vendor" / "lib" / "index"]
    before = [path.read_bytes() for path in indexes]
    for strict in (False, True):
        changes.repo_diffs(ws, base, strict=strict, net=True)
    assert [path.read_bytes() for path in indexes] == before
    assert '?? "a b.txt"' in Clock().sh(ws, "status", "--porcelain=v1")  # still untracked, not added with intent


def plain_repo(tmp_path: Path) -> tuple[Path, str, Clock]:
    clock = Clock()
    ws = clock.init(tmp_path / "ws")
    (ws / "app.py").write_text("VALUE = 1\n")
    return ws, clock.commit(ws, "init"), clock


@needs_host_git
def test_a_listed_file_gone_since_the_listing_is_left_out_as_before(tmp_path, monkeypatch):
    ws, base, _ = plain_repo(tmp_path)
    (ws / "kept.txt").write_text("kept\n")
    real = changes._status_files

    def listed(repo, *args, **kwargs):
        return [*real(repo, *args, **kwargs), {"path": "gone.txt", "status": "??"}]
    monkeypatch.setattr(changes, "_status_files", listed)
    for strict in (False, True):
        [entry] = changes.repo_diffs(ws, base, strict=strict)
        assert "+kept" in entry["diff"] and "gone.txt" not in entry["diff"]


@needs_host_git
@pytest.mark.parametrize("strict", [False, True])
def test_when_the_batched_read_fails_each_file_is_read_on_its_own(tmp_path, monkeypatch, strict):
    ws, base, _ = plain_repo(tmp_path)
    (ws / "a.txt").write_text("a\n")
    (ws / "b.txt").write_text("b\n")
    real_git = changes.git
    calls: list[tuple] = []

    def git(repo, *args, **kwargs):
        calls.append(args)
        if "--intent-to-add" in args:
            return projects.GitResult(128, "", "fatal")
        return real_git(repo, *args, **kwargs)
    monkeypatch.setattr(changes, "git", git)
    [entry] = changes.repo_diffs(ws, base, strict=strict)
    assert "+a\n" in entry["diff"] and "+b\n" in entry["diff"]
    assert sum("--no-index" in args for args in calls) == 2

    def failing(repo, *args, **kwargs):
        if "--no-index" in args and args[-1] == "b.txt":
            return projects.GitResult(2, "", "error")
        return git(repo, *args, **kwargs)
    monkeypatch.setattr(changes, "git", failing)
    if strict:
        with pytest.raises(projects.GitError, match="could not read 'b.txt'"):
            changes.repo_diffs(ws, base, strict=True)
    else:
        [entry] = changes.repo_diffs(ws, base)
        assert "+a\n" in entry["diff"] and "b.txt" not in entry["diff"]


@needs_host_git
def test_untracked_modes_come_from_the_disk_whatever_the_workspace_config(tmp_path):
    ws, base, clock = plain_repo(tmp_path)
    clock.sh(ws, "config", "core.filemode", "false")
    clock.sh(ws, "config", "core.symlinks", "false")
    (ws / "run.sh").write_text("#!/bin/sh\n")
    (ws / "run.sh").chmod(0o755)
    (ws / "link").symlink_to("run.sh")
    [entry] = changes.repo_diffs(ws, base, strict=True)
    assert "diff --git a/run.sh b/run.sh\nnew file mode 100755\n" in entry["diff"]
    assert "diff --git a/link b/link\nnew file mode 120000\n" in entry["diff"]


@needs_host_git
def test_a_failed_history_read_fails_a_strict_read(tmp_path, monkeypatch):
    ws, base, clock = plain_repo(tmp_path)
    (ws / "app.py").write_text("VALUE = 2\n")
    clock.commit(ws, "two")
    real_git = changes.git

    def git(repo, *args, **kwargs):
        if args[:1] == ("log",) and "-p" in args:
            return projects.GitResult(128, "", "fatal")
        return real_git(repo, *args, **kwargs)
    monkeypatch.setattr(changes, "git", git)
    with pytest.raises(projects.GitError, match="could not read the branch's commits"):
        changes.commit_diffs(ws, base, strict=True)
    assert changes.commit_diffs(ws, base) == []


@needs_host_git
def test_a_file_name_like_a_commit_line_does_not_hide_a_submodule_move(tmp_path):
    clock = Clock()
    ws = with_submodule(clock, tmp_path)
    base = clock.commit(ws, "base")
    sub = ws / "vendor" / "lib"
    (sub / "more.py").write_text("MORE = 'from the submodule'\n")
    moved = clock.commit(sub, "more")
    (ws / f"x\x01commit {'0' * 40}").write_text("odd name\n")
    clock.commit(ws, "an odd name and a pointer move")
    [entry] = changes.repo_diffs(ws, base, strict=True)
    [commit] = entry["commits"]
    assert entry["submodule_pointers"] == ["vendor/lib"]
    assert "+MORE = 'from the submodule'" in commit["diff"] and "+odd name" in commit["diff"]
    assert moved == clock.sh(ws, "rev-parse", "HEAD:vendor/lib")


@needs_host_git
def test_a_submodule_sharing_the_outer_git_dir_is_unavailable_not_a_hang(tmp_path):
    ws, base, clock = plain_repo(tmp_path)
    commit = clock.sh(ws, "rev-parse", "HEAD")
    clock.sh(ws, "update-index", "--add", "--cacheinfo", f"160000,{commit},sub")
    clock.sh(ws, "commit", "-q", "-m", "a gitlink")
    (ws / "sub").mkdir()
    (ws / "sub" / ".git").write_text("gitdir: ../.git\n")
    got: list = []
    reader = threading.Thread(target=lambda: got.append(changes.repo_diffs(ws, base, strict=True)), daemon=True)
    reader.start()
    reader.join(timeout=60)
    assert not reader.is_alive(), "repo_diffs waited on a lock its own thread holds"
    [[entry]] = got
    assert entry["submodules_unavailable"] == ["sub"]


@needs_host_git
def test_only_the_commits_that_need_it_are_read_again_whole(tmp_path, monkeypatch):
    ws, base, clock = plain_repo(tmp_path)
    (ws / "notes.txt").write_bytes(utf16([f"note {i}" for i in range(20)]))
    clock.commit(ws, "notes")
    (ws / "notes.txt").write_bytes(utf16([f"note {i}" if i != 10 else "changed" for i in range(20)]))
    edited = clock.commit(ws, "edit in the middle")
    (ws / "app.py").write_text("VALUE = 2\n")
    clock.commit(ws, "plain edit")
    real_git = changes.git
    whole_reads: list[tuple] = []

    def git(repo, *args, **kwargs):
        if changes.WHOLE_FILE in args:
            whole_reads.append(args)
        return real_git(repo, *args, **kwargs)
    monkeypatch.setattr(changes, "git", git)
    commits = changes.commit_diffs(ws, base, strict=True)
    [args] = whole_reads
    assert [a for a in args if len(a) == 40 and a != changes.EMPTY_TREE] == [edited]
    assert "-note 10\n+changed\n" in commits[1]["diff"]


@needs_host_git
def test_a_root_commit_in_the_range_is_listed_with_its_whole_content(tmp_path):
    ws, base, clock = plain_repo(tmp_path)
    clock.sh(ws, "checkout", "-q", "--orphan", "fresh")
    (ws / "secret.txt").write_text("from the orphan root\n")
    root = clock.commit(ws, "orphan root")
    (ws / "after.txt").write_text("after\n")
    child = clock.commit(ws, "child")
    commits = changes.commit_diffs(ws, base, strict=True)
    assert [c["sha"] for c in commits] == [root, child]
    assert "+from the orphan root\n" in commits[0]["diff"] and "+VALUE = 1\n" in commits[0]["diff"]
    assert "secret.txt" not in commits[1]["diff"]
