"""Changes and the secret scan include the content changed inside checked-out submodules."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from harness import secret_scan
from harness.changes import repo_diffs, workspace_changes
from harness.manager import HarnessError, Manager

from test_phase3 import edit_steps, finished, make_repo, project_cfg, sh
from test_secret_scan import KEY
from host_git import needs_host_git

SECRET_LINE = f"aws = '{KEY}'"
FILE_PROTOCOL = ("-c", "protocol.file.allow=always")


def add_submodule(parent: Path, source: Path, path: str) -> Path:
    sh(parent, *FILE_PROTOCOL, "submodule", "add", "-q", str(source), path)
    return parent / path


def commit_all(repo: Path, message: str) -> str:
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", message)
    return sh(repo, "rev-parse", "HEAD")


def workspace(tmp_path: Path) -> tuple[Path, Path, str]:
    """A workspace repository with a checked-out submodule at vendor/lib; returns (workspace, submodule, base)."""
    lib = make_repo(tmp_path / "lib")
    ws = make_repo(tmp_path / "ws")
    sub = add_submodule(ws, lib, "vendor/lib")
    return ws, sub, commit_all(ws, "add the library")


def scan(tools: Path, diffs: list[dict]) -> dict:
    return secret_scan.Scanner(tools).scan(diffs, "submodules")


def found(result: dict) -> list[tuple]:
    return [(f["repo"], f["file"], f["line"], f["rule"], "commit" in f) for f in result["findings"]]


def both_modes(tools: Path, ws: Path, base: str) -> list[dict]:
    results = []
    for strict in (False, True):
        results.append(scan(tools, repo_diffs(ws, base, strict=strict)))
    assert results[0]["findings"] == results[1]["findings"]
    return results


@pytest.mark.parametrize("committed", [False, True])
@needs_host_git
def test_submodule_pointer_move_is_scanned_in_the_working_diff(gitleaks_tools, tmp_path, committed):
    ws, sub, base = workspace(tmp_path)
    (sub / "config.py").write_text(f"# settings\n{SECRET_LINE}\n")
    commit_all(sub, "add settings")
    if committed:
        commit_all(ws, "bump the library")
    for result in both_modes(gitleaks_tools, ws, base):
        assert result["status"] == "ok"
        expected = [(".", "vendor/lib/config.py", 2, "aws-access-token", False)]
        assert found(result) == expected
    [d] = repo_diffs(ws, base, strict=True)
    assert "+++ b/vendor/lib/config.py" in d["diff"]


@needs_host_git
def test_submodule_pointer_moved_back_by_a_later_commit_is_scanned(gitleaks_tools, tmp_path):
    ws, sub, base = workspace(tmp_path)
    (sub / "config.py").write_text(f"{SECRET_LINE}\n")
    commit_all(sub, "add settings")
    moved = commit_all(ws, "bump the library")
    sh(sub, "checkout", "-q", "HEAD~1")
    commit_all(ws, "back to the old library")
    for result in both_modes(gitleaks_tools, ws, base):
        assert result["status"] == "ok"
        assert found(result) == [(".", "vendor/lib/config.py", 1, "aws-access-token", True)]
        assert result["findings"][0]["commit"] == moved[:12]


@needs_host_git
def test_uncommitted_and_untracked_changes_inside_a_submodule_are_scanned(gitleaks_tools, tmp_path):
    ws, sub, base = workspace(tmp_path)
    (sub / "app.py").write_text(f"VALUE = 1\n{SECRET_LINE}\n")
    (sub / "notes" / "keys.txt").parent.mkdir()
    (sub / "notes" / "keys.txt").write_text(f"{SECRET_LINE}\n")
    for result in both_modes(gitleaks_tools, ws, base):
        assert found(result) == [(".", "vendor/lib/app.py", 2, "aws-access-token", False),
                                 (".", "vendor/lib/notes/keys.txt", 1, "aws-access-token", False)]
    [d] = repo_diffs(ws, base, strict=True)
    assert {"vendor/lib/app.py", "vendor/lib/notes/keys.txt"} <= {f["path"] for f in d["files"]}


@needs_host_git
def test_nested_submodule_is_scanned(gitleaks_tools, tmp_path):
    deep = make_repo(tmp_path / "deep")
    lib = make_repo(tmp_path / "lib")
    add_submodule(lib, deep, "deep")
    commit_all(lib, "add deep")
    ws = make_repo(tmp_path / "ws")
    sub = add_submodule(ws, lib, "vendor/lib")
    sh(ws, *FILE_PROTOCOL, "submodule", "update", "-q", "--init", "--recursive")
    base = commit_all(ws, "add the library")
    (sub / "deep" / "creds.py").write_text(f"{SECRET_LINE}\n")
    commit_all(sub / "deep", "deep settings")
    commit_all(sub, "bump deep")
    (sub / "deep" / "more.py").write_text(f"{SECRET_LINE}\n")
    for result in both_modes(gitleaks_tools, ws, base):
        assert found(result) == [(".", "vendor/lib/deep/creds.py", 1, "aws-access-token", False),
                                 (".", "vendor/lib/deep/more.py", 1, "aws-access-token", False)]


@needs_host_git
def test_submodule_that_is_not_checked_out_keeps_its_gitlink_only(gitleaks_tools, tmp_path):
    ws = make_repo(tmp_path / "ws")
    base = sh(ws, "rev-parse", "HEAD")
    sh(ws, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/other")
    sh(ws, "commit", "-qm", "add a submodule pointer")
    for result in both_modes(gitleaks_tools, ws, base):
        assert result["status"] == "ok" and result["findings"] == []
    data = workspace_changes(ws, base)
    assert data["repos"][0]["submodules_not_checked_out"] == ["vendor/other"]


@pytest.mark.parametrize("where", ["base", "commit"])
@needs_host_git
def test_checked_out_submodule_missing_a_commit_makes_the_scan_unavailable(gitleaks_tools, tmp_path, where):
    ws, sub, base = workspace(tmp_path)
    missing = "2" * 40
    sh(ws, "update-index", "--cacheinfo", f"160000,{missing},vendor/lib")
    sh(ws, "commit", "-qm", "point at a commit that is not here")
    if where == "base":
        base = sh(ws, "rev-parse", "HEAD")
    (sub / "config.py").write_text(f"{SECRET_LINE}\n")
    commit_all(sub, "add settings")
    commit_all(ws, "bump the library")
    for strict in (False, True):
        result = scan(gitleaks_tools, repo_diffs(ws, base, strict=strict))
        assert result["status"] == "unavailable"
        assert "vendor/lib" in result["message"]


@needs_host_git
def test_submodule_ignore_settings_do_not_hide_its_content(gitleaks_tools, tmp_path, monkeypatch):
    ws, sub, _ = workspace(tmp_path)
    sh(ws, "config", "-f", ".gitmodules", "submodule.vendor/lib.ignore", "all")
    base = commit_all(ws, "ignore the library")
    sh(ws, "config", "diff.ignoreSubmodules", "all")
    sh(ws, "config", "submodule.vendor/lib.ignore", "all")
    user = tmp_path / "gitconfig"
    user.write_text("[diff]\n\tignoreSubmodules = all\n[status]\n\tsubmoduleSummary = false\n"
                    "[submodule]\n\trecurse = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user))
    (sub / "config.py").write_text(f"{SECRET_LINE}\n")
    moved = commit_all(sub, "add settings")
    # Some git versions leave a submodule set to ignore = all out of "add -A", so stage its pointer directly.
    sh(ws, "update-index", "--cacheinfo", f"160000,{moved},vendor/lib")
    sh(ws, "commit", "-qm", "bump the library")
    (sub / "app.py").write_text(f"VALUE = 1\n{SECRET_LINE}\n")
    for result in both_modes(gitleaks_tools, ws, base):
        assert found(result) == [(".", "vendor/lib/app.py", 2, "aws-access-token", False),
                                 (".", "vendor/lib/config.py", 1, "aws-access-token", False)]


@needs_host_git
def test_reading_a_submodule_runs_none_of_its_configured_commands(tmp_path):
    ws, sub, base = workspace(tmp_path)
    marker = tmp_path / "ran"
    gitdir = Path(sh(sub, "rev-parse", "--absolute-git-dir"))
    for key, value in (("filter.mark.clean", f"touch '{marker}'; cat"), ("filter.mark.smudge", "cat"),
                       ("diff.mark.textconv", f"touch '{marker}'; cat"), ("core.fsmonitor", f"touch '{marker}'")):
        subprocess.run(["git", "config", "--file", str(gitdir / "config"), key, value], check=True)
    (sub / ".gitattributes").write_text("* filter=mark diff=mark\n")
    (sub / "app.py").write_text("VALUE = 2\n")
    for strict in (False, True):
        diffs = repo_diffs(ws, base, strict=strict)
        assert "+++ b/vendor/lib/app.py" in diffs[0]["diff"]
    assert not marker.exists()


@pytest.mark.parametrize("escape", ["gitdir pointer", "linked directory"])
@needs_host_git
def test_submodule_reaching_outside_the_workspace_makes_the_scan_unavailable(gitleaks_tools, tmp_path, escape):
    ws, sub, base = workspace(tmp_path)
    outside = make_repo(tmp_path / "outside")
    (outside / "config.py").write_text(f"{SECRET_LINE}\n")
    commit_all(outside, "settings outside")
    if escape == "gitdir pointer":
        (sub / ".git").write_text(f"gitdir: {outside / '.git'}\n")
    else:
        import shutil
        shutil.rmtree(sub)
        try:
            sub.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("this host cannot make directory links")
    for strict in (False, True):
        result = scan(gitleaks_tools, repo_diffs(ws, base, strict=strict))
        assert result["status"] == "unavailable" and "vendor/lib" in result["message"]


@pytest.mark.parametrize("levels", [8, 9])
@needs_host_git
def test_submodules_are_read_up_to_eight_levels_deep(gitleaks_tools, tmp_path, levels):
    inner = make_repo(tmp_path / f"r{levels}")
    for n in range(levels - 1, -1, -1):  # r0 is the workspace; r1..r<levels> are nested inside it
        outer = make_repo(tmp_path / f"r{n}")
        add_submodule(outer, inner, "s")
        commit_all(outer, f"add r{n + 1}")
        inner = outer
    ws = inner
    sh(ws, *FILE_PROTOCOL, "submodule", "update", "-q", "--init", "--recursive")
    base = sh(ws, "rev-parse", "HEAD")
    deepest = ws.joinpath(*["s"] * levels)
    (deepest / "creds.py").write_text(f"{SECRET_LINE}\n")
    path = "/".join(["s"] * levels)
    for result in [scan(gitleaks_tools, repo_diffs(ws, base, strict=strict)) for strict in (False, True)]:
        if levels == 8:
            assert result["status"] == "ok"
            assert found(result) == [(".", f"{path}/creds.py", 1, "aws-access-token", False)]
        else:
            assert result["status"] == "unavailable" and path in result["message"]


@pytest.mark.parametrize("ignore", ["dirty", "all"])
@needs_host_git
def test_submodule_commit_the_parent_records_is_scanned_when_its_working_tree_differs(tmp_path, ignore):
    src = make_repo(tmp_path / "src")
    lib = make_repo(tmp_path / "lib")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        ws = Path(s["workspace"])
        sub = add_submodule(ws, lib, "vendor/lib")
        first = sh(sub, "rev-parse", "HEAD")
        sh(ws, "config", "-f", ".gitmodules", "submodule.vendor/lib.ignore", ignore)
        (sub / "config.py").write_text(f"{SECRET_LINE}\n")
        recorded = commit_all(sub, "settings")
        if ignore == "dirty":  # the submodule's working tree drops the line; its HEAD still holds it
            (sub / "config.py").write_text("VALUE = 2\n")
        else:  # the parent commits the pointer; the submodule is checked out at the commit before it
            sh(ws, "update-index", "--cacheinfo", f"160000,{recorded},vendor/lib")
            sh(ws, "add", ".gitmodules")
            sh(ws, "commit", "-qm", "add the library")
            sh(sub, "checkout", "-q", first)
        scan = (await m.changes(s["id"]))["secret_scan"]
        assert [(f["file"], "commit" in f) for f in scan["findings"]] == [("vendor/lib/config.py", False)]
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "merge")
        assert (e.value.status, e.value.code) == (409, "secret_findings")
        assert not (src / ".gitmodules").exists()  # nothing merged
        await m.stop()
    asyncio.run(body())


def library_source(tmp_path: Path) -> Path:
    """A source repository whose base records vendor/lib, which records deep."""
    deep = make_repo(tmp_path / "deep")
    lib = make_repo(tmp_path / "lib")
    add_submodule(lib, deep, "deep")
    commit_all(lib, "add deep")
    src = make_repo(tmp_path / "src")
    add_submodule(src, lib, "vendor/lib")
    commit_all(src, "add the library")
    return src


def move_pointer(ws: Path, shape: str) -> None:
    """Change what the workspace records for vendor/lib in one of several ways."""
    sub = ws / "vendor/lib"
    if shape == "not checked out":
        sh(ws, "update-index", "--cacheinfo", f"160000,{'ab' * 20},vendor/lib")
        sh(ws, "commit", "-qm", "point the library elsewhere")
        return
    sh(ws, *FILE_PROTOCOL, "submodule", "update", "-q", "--init", "--recursive")
    first = sh(sub, "rev-parse", "HEAD")
    if shape == "nested":
        deep = sub / "deep"
        deep_first = sh(deep, "rev-parse", "HEAD")
        (deep / "notes.txt").write_text("deeper\n")
        commit_all(deep, "deep notes")
        sh(sub, "add", "deep")
        sh(sub, "commit", "-qm", "bump deep")
    else:
        (sub / "notes.txt").write_text("notes\n")
    moved = commit_all(sub, "library notes") if shape != "nested" else sh(sub, "rev-parse", "HEAD")
    if shape == "working tree":
        return
    if shape in ("ignore all", "nested"):
        sh(ws, "config", "-f", ".gitmodules", "submodule.vendor/lib.ignore", "all")
        sh(ws, "update-index", "--cacheinfo", f"160000,{moved},vendor/lib")
        sh(ws, "add", ".gitmodules")
        sh(ws, "commit", "-qm", "bump the library")
        sh(sub, "checkout", "-q", first)
        if shape == "nested":
            sh(sub / "deep", "checkout", "-q", deep_first)
        return
    commit_all(ws, "bump the library")
    if shape == "reverted":
        sh(sub, "checkout", "-q", first)
        commit_all(ws, "put the library back")


@pytest.mark.parametrize("shape", ["working tree", "committed", "reverted", "ignore all", "nested",
                                   "not checked out"])
@needs_host_git
def test_merge_refuses_a_submodule_pointer_change(tmp_path, shape):
    src = library_source(tmp_path)
    before = sh(src, "rev-parse", "HEAD")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        move_pointer(Path(s["workspace"]), shape)
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "merge")
        assert (e.value.status, e.value.code) == (409, "secret_scan_submodule_pointer")
        assert "vendor/lib" in str(e.value) and "merge the branch agent/" in str(e.value)
        assert "push" not in str(e.value)  # Push is for URL projects; this one is local
        assert sh(src, "rev-parse", "HEAD") == before  # nothing merged
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_merge_refusal_for_a_submodule_pointer_on_a_url_project_advises_pushing(tmp_path):
    src = library_source(tmp_path)
    before = sh(src, "rev-parse", "HEAD")
    cfg = project_cfg(tmp_path, src.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        move_pointer(Path(s["workspace"]), "committed")
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "merge")
        assert (e.value.status, e.value.code) == (409, "secret_scan_submodule_pointer")
        assert str(e.value) == ("merge is blocked: a submodule pointer changed (vendor/lib): push the submodule "
                                "first, then push this branch instead of merging it.")
        assert sh(src, "rev-parse", "HEAD") == before
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_merge_without_a_submodule_pointer_change_is_not_refused(tmp_path):
    src = library_source(tmp_path)
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        assert (await m.review(s["id"], "merge"))["review"] == "merged"
        assert (src / "app.py").read_text() == "VALUE = 2\n"
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_push_is_not_held_up_by_a_submodule_pointer_change(tmp_path):
    remote = make_repo(tmp_path / "remote.git", bare=True)
    lib = make_repo(tmp_path / "lib")
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        ws = Path(s["workspace"])
        add_submodule(ws, lib, "vendor/lib")
        commit_all(ws, "add the library")
        assert (await m.review(s["id"], "push"))["review"] == "pushed"
        assert sh(remote, "ls-tree", s["branch"], "vendor/lib").startswith("160000 commit ")
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_merge_input_lists_a_pointer_the_head_moves_from_the_base(tmp_path):
    """A head merge commit whose first parent is an ancestor of the base, taking that parent's tree: no commit in
    the range moves the pointer against its first parent, and the index still matches the base."""
    ws, sub, earlier = workspace(tmp_path)
    (sub / "later.py").write_text("VALUE = 2\n")
    commit_all(sub, "a later library")
    base = commit_all(ws, "bump the library")
    head = sh(ws, "commit-tree", sh(ws, "rev-parse", f"{earlier}^{{tree}}"), "-p", earlier, "-p", base, "-m", "merge")
    sh(ws, "update-ref", "HEAD", head)
    assert sh(ws, "diff", "--raw", base, head).startswith(":160000 160000 ")
    [merge] = repo_diffs(ws, base, strict=True, net=True)
    assert merge["submodule_pointers"] == ["vendor/lib"]
    [changes] = repo_diffs(ws, base, strict=True)  # Changes and Push read no base-to-head tree diff
    assert "submodule_pointers" not in changes
