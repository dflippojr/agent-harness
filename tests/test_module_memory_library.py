"""Memory extraction contracts; all library files and repositories are temporary."""
import asyncio
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from harness import cli, local_owner
from harness.api import create_app
from harness.config import Project
from harness.manager import Manager
from harness.settings_keys import build_registry
from harness_modules.memory_library import settings, service
from test_daemon import make_cfg, needs_pinned_dirs
from test_phase7 import CallApprovals


def manager(tmp_path, enabled=True):
    cfg = make_cfg(tmp_path)
    cfg.runners = {}
    for section in (cfg.remote_control, cfg.notify, cfg.gpu_guard):
        section.enabled = False
    cfg.memory_library.clone_dir = str(tmp_path / "library")
    cfg.memory_library.enabled = enabled
    return Manager(cfg)


def test_prompts_and_toolkits_are_owner_only_and_follow_the_project(tmp_path):
    m = manager(tmp_path)
    project = Project(name="scratch")
    assert "User context: memory_index" in m._optional_prompts(project, {}, None)
    session = {"id": "s", "kind": "agent", "project": "scratch", "target": "tower", "app_id": ""}
    assert any("memory_index" in kit.tool_names for kit in m.runner.daemon_toolkits(session))
    assert m.memory_library not in m.runner.daemon_toolkits({**session, "owner_id": "member"})
    assert m.memory_library not in m.runner.daemon_toolkits({**session, "kind": "chat"})
    assert m.memory_library not in m.runner.daemon_toolkits({**session, "kind": "tools_only"})
    rt = m.modules.get("memory_library")
    assert rt.session_prompt(project, {"app.capabilities": []}, None) == ""
    project.memory_library = False
    assert rt.session_prompt(project, {}, None) == ""
    m.cfg.memory_library.writes = True
    assert "approves every change" in rt.session_prompt(Project(name="scratch"), {}, None)
    assert set(service.TOOLS) == {s["function"]["name"] for s in m.memory_library.schemas()}
    m.db.close()


def test_check_setting_metadata_and_cli_rows(tmp_path):
    m = manager(tmp_path, enabled=False)
    spec = build_registry(m.cfg).get("memory_library.enabled")
    assert spec.enable_check(m.cfg) == []
    assert spec.yaml_path == ("memory_library", "enabled")
    assert spec.apply_mode == "daemon_restart"
    assert settings.check_memory_library(m.cfg) == []
    for args, expected in [(["memory", "show"], ("GET", "/memory")),
                           (["memory", "set-profile", "new text"], ("PUT", "/memory/profile"))]:
        assert cli.admin_request(cli._build_parser().parse_args(args))[:2] == expected
    m.db.close()


def test_profile_route_tool_error(tmp_path, monkeypatch):
    m = manager(tmp_path)
    m.cfg.memory_library.profile_path = "profile.md"
    async def fail(*args):
        raise service.ToolError("write rejected")
    monkeypatch.setattr(m.memory_library, "owner_write", fail)
    async def check():
        app = create_app(m)
        app.state.manager = m
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://127.0.0.1:{m.cfg.port}",
                                     headers={local_owner.HEADER: m.local_owner_token}) as c:
            response = await c.put("/api/admin/v1/memory/profile", json={"content": "x"})
            assert response.status_code == 400
            assert "write rejected" in response.text
    asyncio.run(check())
    m.db.close()


def test_read_limits_search_errors_and_proposals(tmp_path):
    cfg = make_cfg(tmp_path).memory_library
    cfg.clone_dir = str(tmp_path)
    cfg.categories = ["work"]
    cfg.profile_path = "profile.md"
    cfg.profile_max_chars = 10
    lib = service.MemoryLibrary(cfg)
    assert lib.profile_text() == ""
    (tmp_path / "profile.md").write_text("abcdefghijklmnop", encoding="utf-8")
    assert lib.profile_text() == "abcdefghij\n[... profile cut at its size limit]"
    work = tmp_path / "categories/work"
    work.mkdir(parents=True)
    path = work / "notes.md"
    path.write_text("hello\n" * 105, encoding="utf-8")
    assert "first 100 matches" in lib.memory_search("hello")
    assert lib.memory_search("missing") == "no matches"
    with pytest.raises(service.ToolError, match="bad regular expression"):
        lib.memory_search("[")
    assert "more lines" in lib.memory_read("categories/work/notes.md", end_line=1)
    assert "past the end" in lib.memory_read("categories/work/notes.md", start_line=500)
    path.write_text("x" * service.MAX_READ_CHARS + "\n", encoding="utf-8")
    assert "stopped at line" in lib.memory_read("categories/work/notes.md")
    path.write_text("", encoding="utf-8")
    assert lib.memory_read("categories/work/notes.md") == "(empty file)"
    for args, message in [({"content": "", "summary": "x"}, "no difference"),
                          ({"content": "new"}, "summary is empty"),
                          ({"content": "x" * (service.MAX_FILE_CHARS + 1), "summary": "x"}, "limit")]:
        with pytest.raises(service.ToolError, match=message):
            lib._proposal("memory_write", {"path": "categories/work/notes.md", **args})
    for old, message in [("", "old_text is empty"), ("missing", "appears 0 times")]:
        with pytest.raises(service.ToolError, match=message):
            lib._proposal("memory_edit", {"path": "categories/work/notes.md", "old_text": old})
    lib.refresh_error = "offline"
    assert "may be stale" in lib.memory_index()
    cfg.profile_path = ""
    path.unlink()
    assert "No readable files" in lib.memory_index()
    assert lib.profile_file() is None


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


def _library(tmp_path):
    remote, seed = tmp_path / "remote.git", tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True, capture_output=True)
    (seed / "categories" / "projects").mkdir(parents=True)
    (seed / "categories" / "projects" / "a.md").write_text("# A\n")
    _git(seed, "add", "."), _git(seed, "commit", "-qm", "one"), _git(seed, "push", "-q", "origin", "HEAD:main")
    m = manager(tmp_path)
    cfg = m.cfg.memory_library
    cfg.repo, cfg.clone_dir = str(remote), str(tmp_path / "library")
    lib = service.MemoryLibrary(cfg, db=m.db)
    alerts = []
    lib.alert = lambda *a: alerts.append(a)
    return lib, seed, alerts, m


def _push_upstream(seed, name="b.md"):
    (seed / "categories" / "projects" / name).write_text("# B\n")
    _git(seed, "add", "."), _git(seed, "commit", "-qm", "two"), _git(seed, "push", "-q", "origin", "HEAD:main")


def test_dirty_untracked_and_diverged_clones_are_distinct_states(tmp_path):
    lib, seed, alerts, _ = _library(tmp_path)

    async def check():
        await lib.refresh(force=True)
        assert lib.refresh_state == "ok" and lib.last_success and not lib.failures
        _push_upstream(seed)
        (lib.root / "categories" / "projects" / "a.md").write_text("# A\nlocal\n")
        (lib.root / "categories" / "projects" / "new file.md").write_text("x")
        for n in range(3):
            await lib.refresh(force=True)
            assert lib.refresh_state == "dirty" and lib.failures == n + 1
        assert sorted(lib.changed_paths) == ["categories/projects/a.md", "categories/projects/new file.md"]
        assert "local changes" in lib.refresh_error
        assert (lib.root / "categories" / "projects" / "a.md").read_text() == "# A\nlocal\n"  # never discarded
        assert len(alerts) == 1  # once per episode
        await lib.refresh(force=True)
        assert len(alerts) == 1
        _git(lib.root, "checkout", "--", "."), (lib.root / "categories" / "projects" / "new file.md").unlink()
        await lib.refresh(force=True)
        assert lib.refresh_state == "ok" and lib.failures == 0 and not lib.changed_paths
        assert (lib.root / "categories" / "projects" / "b.md").is_file()
        # diverged: a local commit plus a new upstream commit
        (lib.root / "categories" / "projects" / "c.md").write_text("c")
        _git(lib.root, "add", "."), _git(lib.root, "commit", "-qm", "local")
        _push_upstream(seed, "d.md")
        await lib.refresh(force=True)
        assert lib.refresh_state == "diverged" and "cannot fast-forward" in lib.refresh_error
    asyncio.run(check())


def test_writes_refuse_a_dirty_clone_and_metrics_report_state(tmp_path):
    lib, seed, _, m = _library(tmp_path)

    async def check():
        await lib.refresh(force=True)
        (lib.root / "categories" / "projects" / "a.md").write_text("# A\nlocal\n")
        with pytest.raises(service.ToolError, match="uncommitted"):
            await lib._sync_for_write()
        assert "local" in (lib.root / "categories" / "projects" / "a.md").read_text()
        await lib.refresh(force=True)
    asyncio.run(check())
    m.modules.get("memory_library").service = lib
    app = create_app(m)
    app.state.manager = m  # no lifespan, so nothing refreshes behind the read
    text = TestClient(app).get("/metrics").text
    assert "harness_memory_library_refresh_ok 0" in text
    assert 'harness_memory_library_refresh_state{state="dirty"} 1' in text
    assert "harness_memory_library_changed_paths 1" in text
    m.db.close()


def _git_out(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _on_git(monkeypatch, **steps):
    """Calls steps[<git command>](args) before the library runs that command; an answer from it (exit code, stdout,
    stderr) is what the library gets instead of git's. Returns the names of the commands the library ran."""
    real, ran = service.run_cmd, []

    async def run_cmd(args, **kwargs):
        words = args[3:] if args[1] == "-C" else args[1:]
        while words[0] == "-c":  # a setting for this one call
            words = words[2:]
        name = words[0]
        ran.append(name)
        answer = steps[name](args) if name in steps else None
        return answer if answer is not None else await real(args, **kwargs)

    monkeypatch.setattr(service, "run_cmd", run_cmd)
    return ran


def _identity(root):
    _git_out(root, "config", "user.name", "t"), _git_out(root, "config", "user.email", "t@t")


def _no_status(args):
    return 128, "", f"fatal: Unable to read {args[2]}/.git/index"


PROFILE = ("profile.md", "# Profile\n", "a note")


def _ready(tmp_path):
    """A library that is cloned and can commit, its seed, and its first note."""
    lib, seed, _, m = _library(tmp_path)
    m.db.close()
    lib.cfg.writes, lib.cfg.profile_path = True, PROFILE[0]
    asyncio.run(lib.refresh(force=True))
    _identity(lib.root)
    return lib, seed, lib.root / "categories" / "projects" / "a.md"


def test_a_write_changes_nothing_when_git_status_fails(tmp_path, monkeypatch):
    lib, seed, note = _ready(tmp_path)
    head = _git_out(lib.root, "rev-parse", "HEAD")
    _push_upstream(seed)
    note.write_text("# A\nlocal\n")
    untracked = note.with_name("new.md")
    untracked.write_text("x")
    ran = _on_git(monkeypatch, status=_no_status)
    try:
        asyncio.run(lib.owner_write(*PROFILE))
        error = ""
    except service.ToolError as e:
        error = str(e)
    assert note.read_text() == "# A\nlocal\n" and untracked.read_text() == "x"
    assert "git status failed" in error and "not saved" in error and str(tmp_path) not in error
    assert _git_out(lib.root, "rev-parse", "HEAD") == head
    assert not {"reset", "clean", "commit", "push"} & set(ran)


def test_a_refresh_reports_a_failed_git_status_and_reads_go_on(tmp_path, monkeypatch):
    lib, seed, note = _ready(tmp_path)
    _push_upstream(seed)
    note.write_text("# A\nlocal\n")
    ran = _on_git(monkeypatch, status=_no_status)
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state == "failed" and lib.failures == 1 and lib.changed_paths == []
    assert "git status failed" in lib.refresh_error and str(tmp_path) not in lib.refresh_error
    assert "pull" not in ran
    lib.cfg.categories, lib.cfg.refresh_minutes = ["projects"], 0  # a read refreshes first
    answer = asyncio.run(lib.call("memory_index", {}))
    assert "categories/projects/a.md" in answer and "git status failed" in answer
    assert note.read_text() == "# A\nlocal\n"


def test_a_write_keeps_an_edit_made_while_it_fetches(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)
    _on_git(monkeypatch, fetch=lambda _args: note.write_text("# A\nlocal\n") and None)
    try:
        asyncio.run(lib.owner_write(*PROFILE))
        error = ""
    except service.ToolError as e:
        error = str(e)
    assert note.read_text() == "# A\nlocal\n"
    assert "uncommitted changes" in error and "not saved" in error


NOTE = {"path": "categories/projects/c.md", "content": "# C\n", "summary": "a note"}


def _approved(lib, **card):
    """Approves the memory_write of NOTE as call c1 of session s1."""
    lib.cfg.categories, lib.db = ["projects"], CallApprovals()
    lib.db.rows["c1"] = {"status": "approved", "tool": "memory_write", "args": NOTE, "detail": "", **card}


def _call(lib):
    return asyncio.run(lib.call("memory_write", NOTE, session={"id": "s1"}, call_id="c1"))


def test_an_approved_write_changes_nothing_when_git_status_fails(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)
    _approved(lib)
    note.write_text("# A\nlocal\n")
    ran = _on_git(monkeypatch, status=_no_status)
    with pytest.raises(service.ToolError) as e:
        _call(lib)
    assert note.read_text() == "# A\nlocal\n" and not {"reset", "clean", "commit", "push"} & set(ran)
    assert "git status failed" in str(e.value) and str(tmp_path) not in str(e.value)


@needs_pinned_dirs
def test_an_approved_write_that_can_not_be_committed_keeps_a_file_made_meanwhile(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)
    lib.cfg.categories = ["projects"]
    detail, _, binding = asyncio.run(lib.preview_bound("memory_write", NOTE))
    _approved(lib, detail=detail, binding=binding)
    untracked = note.with_name("new.md")

    def refused(_args):
        untracked.write_text("x")
        return 1, "", "refused"

    _on_git(monkeypatch, commit=refused)
    with pytest.raises(service.ToolError, match="git commit failed: refused") as e:
        _call(lib)
    assert untracked.is_file() and "other changes (categories/projects/new.md)" in str(e.value)


@pytest.mark.parametrize("linked", [False, True], ids=["folder", "link"])
@pytest.mark.parametrize("damaged", [False, True], ids=["no clone", "damaged clone"])
def test_a_write_leaves_a_repository_around_the_library_alone(tmp_path, damaged, linked):
    """The library's folder is inside another repository, and is itself no repository that git can open."""
    lib, seed, _, m = _library(tmp_path)
    m.db.close()
    lib.cfg.writes, lib.cfg.profile_path = True, PROFILE[0]
    outer = tmp_path / "outer"
    _git_out(tmp_path, "clone", "-q", lib.cfg.repo, str(outer))
    (outer / ".gitignore").write_text("library/\n")
    _git(outer, "add", "."), _git(outer, "commit", "-qm", "not pushed")
    head = _git_out(outer, "rev-parse", "HEAD")
    lib.root = outer / "library"
    lib.root.mkdir()
    (lib.root / "kept.txt").write_text("x")
    if damaged:
        (lib.root / ".git").mkdir()
    if linked:
        link = tmp_path / "link"
        try:
            link.symlink_to(lib.root, target_is_directory=True)
        except OSError:
            pytest.skip("this host makes no symbolic links")
        lib.root = link
    with pytest.raises(service.ToolError, match="not saved") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert str(tmp_path) not in str(e.value)
    assert _git_out(outer, "rev-parse", "HEAD") == head
    assert (lib.root / "kept.txt").read_text() == "x" and not (lib.root / PROFILE[0]).exists()


def test_a_failed_push_keeps_an_edit_made_meanwhile(tmp_path, monkeypatch):
    """The remote moved on and a file of the clone was edited while the write was pushed: it is saved on top of that, and
    the edit stays."""
    lib, seed, note = _ready(tmp_path)

    def meanwhile(_args):
        if not (seed / "categories" / "projects" / "b.md").exists():
            _push_upstream(seed)
            note.write_text("# A\nlocal\n")

    _on_git(monkeypatch, push=meanwhile)
    saved = asyncio.run(lib.owner_write(*PROFILE))
    assert note.read_text() == "# A\nlocal\n"
    assert saved["pushed"] and "note" not in saved and (lib.root / PROFILE[0]).read_text() == PROFILE[1]
    assert _git_out(lib.root, "status", "--porcelain") == "M categories/projects/a.md"
    note.write_text("# A\n")  # the edit is gone: the next write goes through, on the remote's state
    asyncio.run(lib.owner_write(PROFILE[0], "# Second\n", "another"))
    assert _git_out(seed, "ls-remote", "origin", "main").split()[0] == _git_out(lib.root, "rev-parse", "HEAD")
    assert _git_out(lib.root, "log", "--format=%s") == "another\na note\ntwo\none"


def test_a_second_failed_push_keeps_a_file_made_meanwhile(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)
    untracked = note.with_name("new.md")

    def refused(_args):
        untracked.write_text("x")
        return 1, "", "refused"

    _on_git(monkeypatch, push=refused)
    with pytest.raises(service.ToolError, match="couldn't be pushed.*refused") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert untracked.is_file() and "other changes (categories/projects/new.md)" in str(e.value)


def test_a_failed_commit_keeps_a_file_made_meanwhile(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)
    untracked = note.with_name("new.md")

    def refused(_args):
        untracked.write_text("x")
        return 1, "", "refused"

    _on_git(monkeypatch, commit=refused)
    with pytest.raises(service.ToolError, match="git commit failed: refused") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert untracked.is_file() and "other changes (categories/projects/new.md)" in str(e.value)


def test_a_failed_push_resets_nothing_when_git_status_fails(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)

    def refused(_args):
        note.write_text("# A\nlocal\n")
        _on_git(monkeypatch, status=_no_status)
        return 1, "", "refused"

    _on_git(monkeypatch, push=refused, pull=lambda _args: (1, "", "refused"))
    with pytest.raises(service.ToolError, match="couldn't be pushed") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert note.read_text() == "# A\nlocal\n"
    assert "git status failed" in str(e.value) and str(tmp_path) not in str(e.value)


@pytest.mark.parametrize("command", ["add", "commit", "push"])
def test_a_write_that_fails_leaves_the_clone_as_the_remote_has_it(tmp_path, monkeypatch, command):
    lib, _, _ = _ready(tmp_path)
    head = _git_out(lib.root, "rev-parse", "HEAD")
    _on_git(monkeypatch, **{command: lambda _args: (1, "", "refused")})
    with pytest.raises(service.ToolError, match="refused") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert "other changes" not in str(e.value)
    assert _git_out(lib.root, "rev-parse", "HEAD") == head and _git_out(lib.root, "status", "--porcelain") == ""


def test_a_write_that_conflicts_with_the_remote_is_dropped(tmp_path, monkeypatch):
    lib, seed, _ = _ready(tmp_path)

    def meanwhile(_args):
        if not (seed / PROFILE[0]).exists():
            (seed / PROFILE[0]).write_text("# Theirs\n")
            _push_upstream(seed)

    _on_git(monkeypatch, push=meanwhile)
    with pytest.raises(service.ToolError, match="couldn't be pushed"):
        asyncio.run(lib.owner_write(*PROFILE))
    assert (lib.root / PROFILE[0]).read_text() == "# Theirs\n"
    assert _git_out(lib.root, "status", "--porcelain") == ""
    assert _git_out(lib.root, "rev-parse", "HEAD") == _git_out(seed, "rev-parse", "HEAD")


@pytest.mark.parametrize("cloned", [True, False], ids=["cloned", "first clone"])
@pytest.mark.parametrize("empty", [True, False], ids=["empty library", "library with files"])
def test_a_first_write_is_saved(tmp_path, monkeypatch, empty, cloned):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t"), monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    lib, _, _, m = _library(tmp_path)
    m.db.close()
    lib.cfg.writes, lib.cfg.profile_path = True, PROFILE[0]
    if empty:
        lib.cfg.repo = str(tmp_path / "empty.git")
        _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", lib.cfg.repo)
    if cloned:
        asyncio.run(lib.refresh(force=True))
    for text in ("# Profile\n", "# Profile\nmore\n"):
        assert asyncio.run(lib.owner_write(PROFILE[0], text, "a note"))["pushed"]
        assert _git_out(tmp_path, "-C", lib.cfg.repo, "show", "main:profile.md") == text.strip()


def _commit_by_hand(root, name="by-hand.md", message="by hand"):
    """A commit that somebody makes in the clone, not pushed; its hash."""
    (root / "categories" / "projects" / name).write_text("# By hand\n")
    _git_out(root, "add", "."), _git_out(root, "commit", "-qm", message)
    return _git_out(root, "rev-parse", "HEAD")


def _refused(lib, head):
    """The error of a write that is refused, with the clone still at `head`."""
    with pytest.raises(service.ToolError, match="not saved") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert _git_out(lib.root, "rev-parse", "HEAD") == head and _git_out(lib.root, "status", "--porcelain") == ""
    return str(e.value)


def _left_commit(lib, recorded=True):
    (lib.root / PROFILE[0]).write_text(PROFILE[1])
    _git_out(lib.root, "add", PROFILE[0]), _git_out(lib.root, "commit", "-qm", PROFILE[2])
    head = _git_out(lib.root, "rev-parse", "HEAD")
    if recorded:
        _git_out(lib.root, "notes", "--ref", service.RECORD_REF, "add", "-m", head, head)
    return head


def _stopped_write(lib, monkeypatch, at_push=1):
    """What a write left whose Server ended at its first or second push, when the module still committed in the clone's
    folder: its commit, with the record of it. Returns the library as a new Server has it."""
    if at_push == 2:
        asyncio.run(lib.refresh(force=True))
    _left_commit(lib)
    assert _git_out(lib.root, "log", "-1", "--format=%s") == PROFILE[2]
    return service.MemoryLibrary(lib.cfg)


def test_a_write_keeps_a_commit_made_by_hand(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    head = _commit_by_hand(lib.root)
    _push_upstream(seed)
    error = _refused(lib, head)
    assert f"1 commit made outside the approval flow ({head[:10]})" in error and "push" in error
    assert "by hand" not in error and str(tmp_path) not in error
    _approved(lib)
    with pytest.raises(service.ToolError, match=head[:10]):
        _call(lib)
    assert _git_out(lib.root, "rev-parse", "HEAD") == head


def test_a_write_goes_on_once_the_commit_made_by_hand_is_pushed(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    _refused(lib, _commit_by_hand(lib.root))
    _git(lib.root, "push", "-q", "origin", "HEAD:main")
    assert asyncio.run(lib.owner_write(*PROFILE))["pushed"]
    _git_out(seed, "fetch", "-q")
    assert _git_out(seed, "log", "--format=%s", "origin/main") == "a note\nby hand\none"


@pytest.mark.parametrize("fetched", [False, True], ids=["fetched by the write", "fetched by a refresh"])
@pytest.mark.parametrize("on_top", [False, True], ids=["old commit", "commit made by hand on top"])
def test_the_refusal_after_a_rewritten_remote_says_not_to_push(tmp_path, fetched, on_top):
    lib, seed, _ = _ready(tmp_path)
    first = _git_out(seed, "rev-parse", "HEAD")
    _push_upstream(seed)
    asyncio.run(lib.refresh(force=True))
    head = _commit_by_hand(lib.root) if on_top else _git_out(lib.root, "rev-parse", "HEAD")
    _git_out(tmp_path, "-C", lib.cfg.repo, "update-ref", "refs/heads/main", first)  # takes the second commit out
    _git_out(seed, "switch", "-q", "-c", "rewritten", first)
    _push_upstream(seed, "c.md")
    if fetched:
        asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "diverged"
    for _ in range(2):  # the second one finds the rewritten history already fetched
        error = _refused(lib, head)
        assert head[:10] in error and "history was rewritten" in error and "not to push" in error
        assert "push them" not in error
    _git_out(lib.root, "reset", "-q", "--keep", "@{u}")  # the step that docs/modules.md gives
    assert asyncio.run(lib.owner_write(*PROFILE))["pushed"]
    assert _git_out(lib.root, "log", "--format=%s") == "a note\ntwo\none"
    assert not (lib.root / "categories" / "projects" / "b.md").exists()


def test_the_refusal_after_the_remote_moved_on_says_to_push(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    head = _commit_by_hand(lib.root)
    for name in ("b.md", "c.md"):
        _push_upstream(seed, name)
        error = _refused(lib, head)
        assert "push them" in error and "rewritten" not in error


def test_the_refusal_for_uncommitted_changes_says_to_push_them(tmp_path):
    lib, _, note = _ready(tmp_path)
    note.write_text("# A\nlocal\n")
    with pytest.raises(service.ToolError, match="uncommitted changes.*commit and push them"):
        asyncio.run(lib.owner_write(*PROFILE))


def test_a_commit_with_the_words_and_author_of_a_write_is_kept(tmp_path):
    lib, _, _ = _ready(tmp_path)
    head = _commit_by_hand(lib.root, message=f"{PROFILE[2]}\n\nSaved from Stables Settings.")
    assert head[:10] in _refused(lib, head)


@pytest.mark.parametrize("at_push", [1, 2], ids=["as committed", "rebased"])
def test_the_commit_of_a_write_that_was_not_pushed_is_dropped(tmp_path, monkeypatch, at_push):
    lib, seed, _ = _ready(tmp_path)
    if at_push == 2:  # the first push is refused, because the remote moved on after the fetch
        real = lib._changed_paths

        async def changed_paths():
            if not (seed / "categories" / "projects" / "b.md").exists():
                _push_upstream(seed)
            return await real()
        monkeypatch.setattr(lib, "_changed_paths", changed_paths)
    again = _stopped_write(lib, monkeypatch, at_push)
    assert asyncio.run(again.owner_write(PROFILE[0], "# Second\n", "another"))["pushed"]
    assert _git_out(lib.root, "log", "--format=%s") == "another\n" + ("two\n" if at_push == 2 else "") + "one"
    assert _git_out(tmp_path, "-C", lib.cfg.repo, "for-each-ref", "refs/notes") == ""  # the record is the clone's own


def test_a_commit_made_by_hand_on_top_of_a_write_is_kept(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    again = _stopped_write(lib, monkeypatch)
    head = _commit_by_hand(lib.root)
    assert f"1 commit made outside the approval flow ({head[:10]})" in _refused(again, head)


@pytest.mark.parametrize("change", [("commit", "-q", "--amend", "-m", "by hand"),
                                    ("rebase", "-q", "--force-rebase", "HEAD~1")], ids=["amended", "rebased"])
def test_a_commit_of_a_write_that_was_changed_by_hand_is_kept(tmp_path, monkeypatch, change):
    """Also where git is set to copy every note to the commit that takes another's place."""
    lib, _, _ = _ready(tmp_path)
    again = _stopped_write(lib, monkeypatch)
    before = _git_out(lib.root, "rev-parse", "HEAD")
    _git_out(lib.root, "config", "notes.rewriteRef", "refs/notes/*")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2030-01-01T00:00:00Z")
    _git_out(lib.root, *change)
    head = _git_out(lib.root, "rev-parse", "HEAD")
    assert head != before and head[:10] in _refused(again, head)


@pytest.mark.parametrize("at", [("switch", "-q", "--detach"), ("switch", "-q", "-c", "mine", "--no-track")],
                         ids=["detached", "branch without upstream"])
def test_a_commit_made_by_hand_where_there_is_no_upstream_is_kept(tmp_path, at):
    lib, _, _ = _ready(tmp_path)
    _git_out(lib.root, *at)
    head = _commit_by_hand(lib.root)
    assert head[:10] in _refused(lib, head)


def test_a_commit_made_by_hand_on_another_branch_with_upstream_is_kept(tmp_path):
    lib, _, _ = _ready(tmp_path)
    _git_out(lib.root, "switch", "-q", "-c", "mine", "--track", "origin/main")
    head = _commit_by_hand(lib.root)
    assert head[:10] in _refused(lib, head)


def test_a_commit_made_by_hand_in_an_empty_library_is_kept(tmp_path):
    lib, _, _, m = _library(tmp_path)
    m.db.close()
    lib.cfg.writes, lib.cfg.profile_path = True, PROFILE[0]
    lib.cfg.repo = str(tmp_path / "empty.git")
    _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", lib.cfg.repo)
    asyncio.run(lib.refresh(force=True))
    _identity(lib.root)
    (lib.root / "categories" / "projects").mkdir(parents=True)
    head = _commit_by_hand(lib.root)
    assert head[:10] in _refused(lib, head)


@pytest.mark.parametrize("failing", ["log", "rev-parse"])
def test_a_write_changes_nothing_when_git_can_not_list_commits(tmp_path, monkeypatch, failing):
    lib, seed, _ = _ready(tmp_path)
    head = _commit_by_hand(lib.root)
    _push_upstream(seed)
    ran = _on_git(monkeypatch, **{failing: lambda args: (128, "", f"fatal: bad object in {args[2]}")})
    with pytest.raises(service.ToolError, match="not saved") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    assert f"git {failing} failed" in str(e.value) and str(tmp_path) not in str(e.value)
    assert _git_out(lib.root, "rev-parse", "HEAD") == head and not {"reset", "clean", "commit", "push"} & set(ran)


@pytest.mark.parametrize("moved_on", [False, True], ids=["push refused", "remote moved on"])
def test_a_failed_push_keeps_a_commit_made_meanwhile(tmp_path, monkeypatch, moved_on):
    lib, seed, _ = _ready(tmp_path)
    made = []

    def push(_args):
        if not made:
            made.append(_commit_by_hand(lib.root))
            if moved_on:
                _push_upstream(seed)
        return 1, "", "refused"

    _on_git(monkeypatch, push=push)
    with pytest.raises(service.ToolError, match="couldn't be pushed") as e:
        asyncio.run(lib.owner_write(*PROFILE))
    log = _git_out(lib.root, "log", "--format=%s")
    assert log == "by hand\none"  # nothing of the write, which was never in the folder
    head = _git_out(lib.root, "rev-parse", "HEAD")
    assert f"1 commit made outside the approval flow ({head[:10]})" in str(e.value)


def test_a_write_commits_only_its_own_file(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)

    def stage(_args):
        note.write_text("# A\nlocal\n")
        _git_out(lib.root, "add", str(note))

    _on_git(monkeypatch, commit=stage)
    asyncio.run(lib.owner_write(*PROFILE))
    assert _git_out(lib.root, "show", "--name-only", "--format=", "HEAD") == PROFILE[0]
    assert note.read_text() == "# A\nlocal\n" and _git_out(lib.root, "status", "--porcelain")


def test_a_write_whose_commit_can_not_be_recorded_is_saved(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    _on_git(monkeypatch, notes=lambda _args: (1, "", "refused"))
    assert asyncio.run(lib.owner_write(*PROFILE))["pushed"]


def test_a_commit_that_could_not_be_recorded_is_kept(tmp_path, monkeypatch):
    """One that was made in the clone's folder, as the module once did, without the record of it."""
    lib, _, _ = _ready(tmp_path)
    assert "1 commit made outside the approval flow" in _refused(lib, _left_commit(lib, recorded=False))
    assert _git_out(lib.root, "log", "--format=%s") == "a note\none"
