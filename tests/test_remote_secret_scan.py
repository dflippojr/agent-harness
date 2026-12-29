"""Remote secret gates use a fake hub/runner and temporary repositories, never a live Mac."""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager

import pytest

from harness import changes, projects
from harness.manager import HarnessError, Manager
from harness_modules.runners.service import RunnerError
from test_daemon import Script
from harness.llm import Completion
from test_phase3 import make_repo, sh
from test_phase4 import FakeRunner, executor, harness_runner, mac_cfg, settle
from test_secret_scan import KEY, _commit_then_remove_key, _leaks
from waits import scaled
from host_git import needs_host_git


@asynccontextmanager
async def session(tmp_path, *, url=False):
    src = make_repo(tmp_path / "source", bare=url)
    m = Manager(mac_cfg(tmp_path, src.as_uri() if url else str(src)),
                chat=Script([Completion(content="Ready for review.")]))
    ex = executor(tmp_path, [tmp_path])
    runner = FakeRunner(m.hub, ex).start()
    await m.start(maintenance=False)
    try:
        s = await settle(m, m.create("review", project="mac")["id"])
        assert s["status"] == "done", s["stop_reason"]
        yield m, s, ex.workspace(s["id"]), src, ex, runner
    finally:
        await runner.stop()
        await m.stop()


async def runner_online(m, name="macbook"):
    deadline = time.monotonic() + scaled(10)
    while not m.hub.online(name):
        assert time.monotonic() < deadline, f"runner {name} never came back"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("action", ["merge", "push"])
@needs_host_git
def test_remote_gate_dismissal_masking_and_fix(tmp_path, action, caplog):
    caplog.set_level(logging.DEBUG)

    async def body():
        async with session(tmp_path, url=action == "push") as (m, s, ws, src, ex, runner):
            sid = s["id"]
            (ws / "settings.py").write_text(f"AWS_ACCESS_KEY_ID = '{KEY}'\n")
            head = projects.head(ws)
            preview = await m.changes(sid)
            assert KEY not in json.dumps(preview) and preview["secret_scan"]["open"] == 1
            assert projects.head(ws) == head
            assert "?? settings.py" in sh(ws, "status", "--porcelain")
            with pytest.raises(HarnessError) as error:
                await m.review(sid, action)
            assert (error.value.status, error.value.code) == (409, "secret_findings")
            assert action not in runner.seen_ops
            data = await m.changes(sid)
            assert KEY not in json.dumps(data)
            scan = data["secret_scan"]
            assert scan["status"] == "ok" and scan["open"] == 1
            finding = scan["findings"][0]
            assert "[secret " in data["repos"][0]["diff"]
            fix = await m.secret_findings_fix(sid)
            assert len(fix["drafts"]) == 1 and KEY not in json.dumps(fix)
            assert (await m.secret_findings_fix(sid))["already_drafted"] == 1
            await m.dismiss_secret_finding(sid, finding["fingerprint"], "synthetic fixture", "owner")
            result = await m.review(sid, action)
            assert result["review"] == ("merged" if action == "merge" else "pushed")
            assert _leaks(m, sid, caplog) == []
            assert any(a["action"] == "secret_finding_dismiss" for a in m.db.accounts.list_audit())
    asyncio.run(body())


@pytest.mark.parametrize("action", ["merge", "push"])
@needs_host_git
def test_remote_history_matrix(tmp_path, action):
    async def body():
        async with session(tmp_path, url=action == "push") as (m, s, ws, src, ex, runner):
            _commit_then_remove_key(ws)
            data = await m.changes(s["id"])
            assert KEY not in json.dumps(data)
            [finding] = data["secret_scan"]["findings"]
            assert "commit" in finding
            if action == "merge":
                assert (await m.review(s["id"], action))["review"] == "merged"
                assert KEY not in (src / "settings.py").read_text()
                assert not sh(src, "for-each-ref", f"refs/heads/{s['branch']}")     # the runner is told where it began
            else:
                with pytest.raises(HarnessError) as error:
                    await m.review(s["id"], action)
                assert error.value.code == "secret_findings"
                await m.dismiss_secret_finding(s["id"], finding["fingerprint"], "rotated fixture", "owner")
                assert (await m.review(s["id"], action))["review"] == "pushed"
    asyncio.run(body())


@needs_host_git
def test_a_remote_merge_that_ends_in_conflicts_records_what_it_saved(tmp_path):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            sid, name = s["id"], next(p.name for p in src.iterdir() if p.is_file())
            for repo, text in ((ws, "ours"), (src, "theirs")):
                (repo / name).write_text(f"{text}\n")
                projects.git(repo, "commit", "-q", "-a", "-m", text, trusted=True)
            await m.runner.save_branch(sid)
            projects.git(ws, "commit", "-q", "--amend", "-m", "rewritten", trusted=True)
            with pytest.raises(HarnessError, match="merge conflicts") as error:
                await m.review(sid, "merge")
            assert error.value.status == 409
            failed = m.db.sessions.events(sid)[-1]
            assert failed["type"] == "error" and failed["data"]["message"].startswith("merge failed: merge conflicts")
            assert failed["data"]["saved"] == projects.head(ws)[:12]
            projects.git(ws, "commit", "-q", "--amend", "-m", "once more", trusted=True)
            await m.runner.save_branch(sid)
            assert m.db.sessions.events(sid)[-1]["data"]["saved"] == projects.head(ws)[:12]
    asyncio.run(body())


# Push and merge share the gate (Manager._review_remote -> _remote_scan_input and _secret_gate), so every failure mode
# runs on push and one runs on merge.
@pytest.mark.parametrize("failure,action", [
    *((failure, "push") for failure in ("offline", "timeout", "deadline", "old", "unknown_op", "cap", "malformed")),
    ("timeout", "merge"),
])
@needs_host_git
def test_remote_scan_failures_close_gate_but_not_discard(tmp_path, monkeypatch, failure, action):
    async def body():
        async with session(tmp_path, url=action == "push") as (m, s, ws, src, ex, runner):
            real_call = m.hub.call

            async def call(name, op, params, **kwargs):
                if op == "scan_input":
                    if failure == "deadline":
                        raise asyncio.TimeoutError
                    if failure in ("timeout", "unknown_op"):
                        raise RunnerError(f"private Git output {KEY}", kind=failure)
                    if failure == "cap":
                        return {"unavailable": True}
                    if failure == "malformed":
                        return {"head": projects.head(ws), "diffs": []}
                return await real_call(name, op, params, **kwargs)

            monkeypatch.setattr(m.hub, "call", call)
            if failure in ("offline", "old"):
                await runner.stop()
                if failure == "old":
                    m.hub.state["macbook"].info["protocol"] = 2
                else:
                    m.hub.state["macbook"].last_seen = 0
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], action)
            assert (error.value.status, error.value.code) == (503, "secret_scan_unavailable")
            assert "update or reconnect" in str(error.value) and KEY not in str(error.value)
            assert action not in runner.seen_ops
            if failure not in ("offline", "old"):
                scan = (await m.changes(s["id"]))["secret_scan"]
                assert scan["status"] == "unavailable" and KEY not in json.dumps(scan)
            if failure == "old":
                async def old_changes(*args, **kwargs):
                    return {"repos": []}
                with monkeypatch.context() as old:
                    old.setattr(m, "remote", old_changes)
                    assert (await m.changes(s["id"]))["secret_scan"]["status"] == "unsupported"
            if failure in ("offline", "old"):
                if failure == "old":
                    info = ex.info
                    monkeypatch.setattr(ex, "info", lambda: {**info(), "protocol": 2})
                runner.start()
                await runner_online(m)
            assert (await m.review(s["id"], "discard"))["review"] == "discarded"
    asyncio.run(body())


@needs_host_git
def test_scan_input_fails_on_git_errors_and_changes_during_collection(tmp_path, monkeypatch):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    ws = make_repo(ex.workspace(sid))
    base = projects.head(ws)
    with pytest.raises(projects.GitError):
        ex.op_scan_input({"session": sid, "base_commit": "missing-base"})

    real = harness_runner.repo_diffs

    def changed(workspace, base_commit, **kwargs):
        diffs = real(workspace, base_commit, **kwargs)
        (ws / "late.txt").write_text("late change")
        projects.snapshot(ws, "changed while collecting")
        return diffs

    monkeypatch.setattr(harness_runner, "repo_diffs", changed)
    with pytest.raises(harness_runner.OpError) as error:
        ex.op_scan_input({"session": sid, "base_commit": base})
    assert error.value.kind == "head_changed"


@needs_host_git
def test_runner_requires_expected_head(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    ws = make_repo(ex.workspace("0123456789"))
    with pytest.raises(harness_runner.OpError) as error:
        ex._review_head(ws, "0123456789", {})
    assert error.value.kind == "head_changed"


def test_runner_published_rejects_path_escape(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    with pytest.raises(harness_runner.OpError, match="outside the workspace"):
        ex.op_secret_published({"session": "0123456789", "path": "../outside", "commit": "abc", "tips": []})


@needs_host_git
def test_strict_diffs_include_untracked_and_refuse_failed_reads(tmp_path, monkeypatch):
    ws = make_repo(tmp_path / "repo")
    (ws / "new.txt").write_text("untracked content\n")
    assert "untracked content" in changes.repo_diffs(ws, projects.head(ws), strict=True)[0]["diff"]
    real_git = changes.git

    def git(repo, *args, **kwargs):
        if "--no-index" in args or "--intent-to-add" in args:  # the batched read fails, then the file's own
            return projects.GitResult(2, "", "")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(changes, "git", git)
    with pytest.raises(projects.GitError):
        changes.repo_diffs(ws, projects.head(ws), strict=True)


@pytest.mark.parametrize("action", ["push", "merge"])
@needs_host_git
def test_publication_uses_scanned_commit_even_after_head_check(tmp_path, monkeypatch, action):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    src = make_repo(tmp_path / "source", bare=action == "push")
    repo = src.as_uri() if action == "push" else str(src)
    project = harness_runner.Project(repo)
    ws = ex.workspace(sid)
    branch = projects.prepare(project, ws, sid)
    (ws / "app.py").write_text("VALUE = 2\n")
    projects.snapshot(ws, "scanned work")
    scanned = projects.head(ws)
    real = ex._review_head

    def late_commit(workspace, session_id, params):
        real(workspace, session_id, params)
        (ws / "app.py").write_text("VALUE = 3\n")
        projects.snapshot(ws, "after the head check")

    monkeypatch.setattr(ex, "_review_head", late_commit)
    result = getattr(ex, f"op_{action}")({"session": sid, "repo": repo, **branch,
                                         "title": "review", "expect_head": scanned})
    assert result["head"] == scanned
    assert sh(src, "show", f"{branch['branch'] if action == 'push' else 'main'}:app.py") == "VALUE = 2"


@pytest.mark.parametrize("action", ["merge", "push"])
@pytest.mark.parametrize("committed", [False, True])
@needs_host_git
def test_remote_head_change_refuses_publication(tmp_path, monkeypatch, action, committed):
    async def body():
        async with session(tmp_path, url=action == "push") as (m, s, ws, src, ex, runner):
            real = ex.op_scan_input

            def scan_input(params):
                data = real(params)
                (ws / "late.py").write_text(f"AWS_ACCESS_KEY_ID = '{KEY}'\n")
                if committed:
                    projects.snapshot(ws, "late commit")
                return data

            monkeypatch.setattr(ex, "op_scan_input", scan_input)
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], action)
            assert (error.value.status, error.value.code) == (409, "secret_scan_head_changed")
            assert "branch changed; review again" in str(error.value)
            assert not (src / "late.py").exists()
            if action == "push":
                assert sh(src, "branch", "--list", s["branch"]) == ""
            # The owner's preview says the same when a real change lands while the runner collects the diffs.
            real_diffs, late = harness_runner.repo_diffs, []

            def changed_while_collecting(workspace, base_commit, **kwargs):
                diffs = real_diffs(workspace, base_commit, **kwargs)
                late.append(len(late))
                (ws / f"later-{late[-1]}.txt").write_text("late change")
                projects.snapshot(ws, "changed while collecting")
                return diffs

            monkeypatch.setattr(harness_runner, "repo_diffs", changed_while_collecting)
            scan = (await m.changes(s["id"]))["secret_scan"]
            assert "branch changed; review again" in scan["message"]
            assert "reconnect" not in scan["message"]
    asyncio.run(body())


@needs_host_git
def test_scan_input_caps_return_no_partial_diffs(tmp_path, monkeypatch):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            given = {"session": s["id"], "base_commit": s["base_commit"], "repo": str(src), "base_only": False}
            (ws / "large.txt").write_text("a" * changes.MAX_DIFF_CHARS)
            data = ex.handle("r", "scan_input", given)
            assert data["unavailable"] and "diffs" not in data
            (ws / "large.txt").unlink()
            monkeypatch.setattr(harness_runner, "MAX_SCAN_COMMITS", 0)
            assert ex.handle("r", "scan_input", given)["unavailable"]
    asyncio.run(body())


@pytest.mark.parametrize("pushed", [True, False])
@needs_host_git
def test_remote_history_fix_respects_publication(tmp_path, monkeypatch, caplog, pushed):
    async def body():
        async with session(tmp_path, url=True) as (m, s, ws, src, ex, runner):
            added = _commit_then_remove_key(ws)
            sent = []

            async def send(sid, text):
                sent.append(text)

            monkeypatch.setattr(m, "send", send)
            if pushed:
                # Simulate a push predating this gate; the tracking ref protects its history.
                projects.push(m.project_for_session(s), ws, s["branch"])
            fix = await m.secret_findings_fix(s["id"])
            assert fix["drafts"] == []
            assert [f["commit"] for f in fix["pushed" if pushed else "rewrite"]] == [added[:12]]
            assert fix["rewrite" if pushed else "pushed"] == []
            assert bool(sent) is not pushed
            assert KEY not in json.dumps(sent)
            assert "secret_published" in runner.seen_ops
            assert KEY not in json.dumps(fix) and _leaks(m, s["id"], caplog) == []
    asyncio.run(body())


@needs_host_git
def test_remote_scan_reads_utf16_text_and_submodule_content_as_the_tower_does(tmp_path, gitleaks_tools):
    from harness import secret_scan
    from test_secret_scan_submodules import FILE_PROTOCOL, commit_all
    from test_secret_scan_utf16 import utf16

    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            sid = s["id"]
            lib = make_repo(tmp_path / "lib")
            sh(ws, *FILE_PROTOCOL, "submodule", "add", "-q", str(lib), "vendor/lib")
            (ws / "vendor/lib/config.py").write_text(f"AWS_ACCESS_KEY_ID = '{KEY}'\n")
            commit_all(ws / "vendor/lib", "settings")
            (ws / "notes.txt").write_bytes(utf16(["alpha", f"aws = '{KEY}'"], "le"))
            (ws / "bad.txt").write_bytes(b"\xff\xfe" + f"aws = '{KEY}'\n".encode() + b"\x00\xd8\n\x00")
            data = await m.changes(sid)
            assert KEY not in json.dumps(data)
            remote = data["secret_scan"]
            assert remote["status"] == "ok"
            with projects.session_workspace(ws, lambda: projects.borrowed(str(src), shared=True)):
                diffs = changes.repo_diffs(ws, s["base_commit"])
            local = secret_scan.Scanner(gitleaks_tools).scan(diffs, sid)
            where = [(f["file"], f["line"], f["rule"]) for f in local["findings"]]
            assert where == [("bad.txt", 1, "aws-access-token"), ("notes.txt", 2, "aws-access-token"),
                             ("vendor/lib/config.py", 1, "aws-access-token")]
            assert [(f["file"], f["line"], f["rule"]) for f in remote["findings"]] == where
            assert [f["fingerprint"] for f in remote["findings"]] == [f["fingerprint"] for f in local["findings"]]
            assert remote["undecoded"] == local["undecoded"] == [{"repo": ".", "file": "bad.txt"}]
            assert "+aws = '[secret " in data["repos"][0]["diff"]
    asyncio.run(body())


@needs_host_git
def test_runner_scan_input_states_what_it_reads(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    ws = make_repo(ex.workspace(sid))
    data = ex.op_scan_input({"session": sid, "base_commit": projects.head(ws)})
    assert set(changes.SCAN_COVERS) <= set(data["covers"])


@needs_host_git
def test_runner_scan_input_without_its_coverage_is_unsupported(tmp_path, monkeypatch):
    async def body():
        async with session(tmp_path, url=False) as (m, s, ws, src, ex, runner):
            real_call = m.hub.call

            async def call(name, op, params, **kwargs):
                data = await real_call(name, op, params, **kwargs)
                if op == "scan_input":
                    data = {k: v for k, v in data.items() if k != "covers"}
                return data

            monkeypatch.setattr(m.hub, "call", call)
            for action in ("merge", "push"):
                with pytest.raises(HarnessError) as error:
                    await m.review(s["id"], action)
                assert (error.value.status, error.value.code) == (503, "secret_scan_unavailable")
                assert "update" in str(error.value)
            assert "push" not in runner.seen_ops and "merge" not in runner.seen_ops
            assert (await m.changes(s["id"]))["secret_scan"]["status"] == "unsupported"
    asyncio.run(body())


@needs_host_git
def test_remote_merge_refuses_a_submodule_pointer_change(tmp_path):
    from test_secret_scan_submodules import FILE_PROTOCOL, commit_all

    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            lib = make_repo(tmp_path / "lib")
            sh(ws, *FILE_PROTOCOL, "submodule", "add", "-q", str(lib), "vendor/lib")
            commit_all(ws, "add the library")
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], "merge")
            assert (error.value.status, error.value.code) == (409, "secret_scan_submodule_pointer")
            assert "merge" not in runner.seen_ops
    asyncio.run(body())


@pytest.mark.parametrize("url", [True, False], ids=["url project", "local project"])
@needs_host_git
def test_remote_merge_refusal_for_a_submodule_pointer_says_what_the_project_can_do(tmp_path, url):
    from test_secret_scan_submodules import FILE_PROTOCOL, commit_all

    async def body():
        async with session(tmp_path, url=url) as (m, s, ws, src, ex, runner):
            lib = make_repo(tmp_path / "lib")
            sh(ws, *FILE_PROTOCOL, "submodule", "add", "-q", str(lib), "vendor/lib")
            commit_all(ws, "add the library")
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], "merge")
            assert (error.value.status, error.value.code) == (409, "secret_scan_submodule_pointer")
            if url:
                assert "push the submodule first, then push this branch" in str(error.value)
            else:
                assert f"merge the branch {s['branch']}" in str(error.value) and "push" not in str(error.value)
    asyncio.run(body())


@pytest.mark.parametrize("covers", [[["submodules"]], [{"utf-16": 1}]], ids=["list item", "dict item"])
@needs_host_git
def test_runner_coverage_with_an_item_that_is_not_text_is_unavailable(tmp_path, monkeypatch, covers):
    async def body():
        async with session(tmp_path, url=False) as (m, s, ws, src, ex, runner):
            real_call = m.hub.call

            async def call(name, op, params, **kwargs):
                data = await real_call(name, op, params, **kwargs)
                if op == "scan_input":
                    data = {**data, "covers": [*data["covers"], *covers]}
                return data

            monkeypatch.setattr(m.hub, "call", call)
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], "merge")
            assert (error.value.status, error.value.code) == (503, "secret_scan_unavailable")
            assert "merge" not in runner.seen_ops
            assert (await m.changes(s["id"]))["secret_scan"]["status"] == "unsupported"
    asyncio.run(body())


@pytest.mark.parametrize("action,replaced", [("merge", "base"), ("merge", "base-and-session"),
                                             ("push", "base-and-session")])
@needs_host_git
def test_remote_scan_reads_the_objects_that_get_published(tmp_path, action, replaced):
    async def body():
        async with session(tmp_path, url=action == "push") as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            (ws / "settings.py").write_text(f"AWS_ACCESS_KEY_ID = '{KEY}'\n")
            sh(ws, "add", "settings.py")
            sh(ws, "commit", "-qm", "settings")
            head, tree = sh(ws, "rev-parse", "HEAD"), sh(ws, "rev-parse", "HEAD^{tree}")
            sh(ws, "replace", "-f", s["base_commit"], sh(ws, "commit-tree", tree, "-m", "replacement"))
            if replaced == "base-and-session":
                sh(ws, "replace", "-f", head, sh(ws, "commit-tree", tree, "-p", s["base_commit"], "-m", "replacement"))
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], action)
            assert (error.value.status, error.value.code) == (409, "secret_findings")
            assert action not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs  # nothing published
    asyncio.run(body())


@needs_host_git
def test_remote_merge_scans_the_tree_of_the_commit_it_publishes(tmp_path, monkeypatch):
    from test_secret_scan import _commit_key_without_checkout

    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            real, calls = projects.snapshot, []

            def snapshot(workspace, message):
                calls.append(message)
                if len(calls) == 1:  # the scan's snapshot: the branch moves, the working tree stays clean
                    done = real(workspace, message)
                    _commit_key_without_checkout(ws, s["branch"], index=True)
                    return done
                (ws / "keys.py").write_text(f"KEY = '{KEY}'\n")  # the tree matches the head before publishing
                return real(workspace, message)

            monkeypatch.setattr(projects, "snapshot", snapshot)
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], "merge")
            assert (error.value.status, error.value.code) == (409, "secret_findings")
            assert "merge" not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs
    asyncio.run(body())


@needs_host_git
def test_changes_scan_input_carries_no_merge_tree_diff(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    src = make_repo(tmp_path / "source")
    project = harness_runner.Project(str(src))
    ws = ex.workspace(sid)
    branch = projects.prepare(project, ws, sid)
    (ws / "app.py").write_text("VALUE = 2\n")
    projects.snapshot(ws, "work")
    (ws / "app.py").write_text("VALUE = 3\n")  # an uncommitted edit: the working tree differs from the head
    base = branch["base_commit"]
    view = ex.op_scan_input({"session": sid, "base_commit": base, "snapshot": False})
    assert all("net" not in d for d in view["diffs"])
    gate = ex.op_scan_input({"session": sid, "base_commit": base, "snapshot": False, "net": True})
    assert any("net" in d for d in gate["diffs"] if d["path"] == ".")


def _commit_utf16_key_without_checkout(ws, branch: str) -> str:
    """Point `branch` at a new commit that adds a UTF-16 file holding a key; the index follows, the working tree
    doesn't."""
    from test_secret_scan_utf16 import utf16
    return _commit_file_without_checkout(ws, branch, utf16(["alpha", f"aws = '{KEY}'"], "le"))


def _commit_file_without_checkout(ws, branch: str, data: bytes) -> str:
    """Point `branch` at a new commit that adds notes.txt holding `data`; the index follows, the working tree
    doesn't."""
    import os
    import subprocess

    blob = subprocess.run(["git", "-C", str(ws), "hash-object", "-w", "--stdin"], input=data,
                          check=True, capture_output=True).stdout.decode().strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(ws.parent / f"{ws.name}-scratch-index")}
    git = ["git", "-C", str(ws), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "read-tree", "HEAD"], env=env, check=True)
    subprocess.run([*git, "update-index", "--add", "--cacheinfo", f"100644,{blob},notes.txt"], env=env, check=True)
    tree = subprocess.run([*git, "write-tree"], env=env, check=True, capture_output=True, text=True).stdout.strip()
    commit = sh(ws, "commit-tree", tree, "-p", "HEAD", "-m", "notes")
    sh(ws, "update-ref", f"refs/heads/{branch}", commit)
    sh(ws, "read-tree", commit)
    return commit


@needs_host_git
def test_merge_tree_diff_reads_utf16_text_as_the_working_diff_does(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    src = make_repo(tmp_path / "source")
    ws = ex.workspace(sid)
    branch = projects.prepare(harness_runner.Project(str(src)), ws, sid)
    _commit_utf16_key_without_checkout(ws, branch["branch"])
    gate = ex.op_scan_input({"session": sid, "base_commit": branch["base_commit"], "snapshot": False, "net": True})
    [root] = [d for d in gate["diffs"] if d["path"] == "."]
    assert f"+aws = '{KEY}'" in root["net"]  # decoded, as the working diff shows it
    assert f"+aws = '{KEY}'" not in root["diff"]  # the working tree doesn't hold the file
    assert root["net_raw"] and "net_undecoded" not in root


@needs_host_git
def test_remote_merge_finds_a_utf16_value_only_the_head_tree_holds(tmp_path, monkeypatch):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            real, calls = projects.snapshot, []

            def snapshot(workspace, message):
                calls.append(message)
                done = real(workspace, message)
                if len(calls) == 1:  # the scan's snapshot: the branch moves, the working tree stays as it was
                    _commit_utf16_key_without_checkout(ws, s["branch"])
                return done

            monkeypatch.setattr(projects, "snapshot", snapshot)
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], "merge")
            assert (error.value.status, error.value.code) == (409, "secret_findings")
            assert "merge" not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs
    asyncio.run(body())


@needs_host_git
def test_runner_coverage_without_the_merge_tree_diff_is_unsupported(tmp_path, monkeypatch):
    async def body():
        async with session(tmp_path, url=False) as (m, s, ws, src, ex, runner):
            real_call = m.hub.call

            async def call(name, op, params, **kwargs):
                data = await real_call(name, op, params, **kwargs)
                if op == "scan_input":
                    data = {**data, "covers": [c for c in data["covers"] if c != "merge-head-tree"]}
                return data

            monkeypatch.setattr(m.hub, "call", call)
            for action in ("merge", "push"):
                with pytest.raises(HarnessError) as error:
                    await m.review(s["id"], action)
                assert (error.value.status, error.value.code) == (503, "secret_scan_unavailable")
            assert "push" not in runner.seen_ops and "merge" not in runner.seen_ops
            assert (await m.changes(s["id"]))["secret_scan"]["status"] == "unsupported"
    asyncio.run(body())


async def _merge_with_a_head_only_file(m, s, ws, monkeypatch, data: bytes) -> HarnessError:
    """Merge while the branch's head holds notes.txt (`data`) and the working tree doesn't; returns the refusal."""
    real, calls = projects.snapshot, []

    def snapshot(workspace, message):
        calls.append(message)
        done = real(workspace, message)
        if len(calls) == 1:  # the scan's snapshot: the branch moves, the working tree stays as it was
            _commit_file_without_checkout(ws, s["branch"], data)
        return done

    monkeypatch.setattr(projects, "snapshot", snapshot)
    with pytest.raises(HarnessError) as error:
        await m.review(s["id"], "merge")
    return error.value


@needs_host_git
def test_remote_merge_finds_a_value_only_the_head_tree_holds_as_written(tmp_path, monkeypatch):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            # A byte order mark before plain text: the key is read from the lines as written.
            data = b"\xff\xfe" + f"aws = '{KEY}'\n".encode() + b"\n"
            error = await _merge_with_a_head_only_file(m, s, ws, monkeypatch, data)
            assert (error.status, error.code) == (409, "secret_findings")
            assert "merge" not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs
    asyncio.run(body())


@needs_host_git
def test_remote_merge_refuses_a_head_only_file_that_does_not_decode(tmp_path, monkeypatch):
    from test_secret_scan_utf16 import utf16

    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            error = await _merge_with_a_head_only_file(m, s, ws, monkeypatch, utf16(["alpha", "beta"], "le") + b"\x00")
            assert (error.status, error.code) == (409, "secret_scan_undecoded")
            assert error.details == {"files": ["notes.txt"]}
            assert "merge" not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs
    asyncio.run(body())


@pytest.mark.parametrize("key,value", [("net_raw", 1), ("net_undecoded", [1])], ids=["net_raw", "net_undecoded"])
@needs_host_git
def test_remote_merge_refuses_a_head_tree_diff_of_the_wrong_type(tmp_path, monkeypatch, key, value):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            real_call, sent = m.hub.call, []

            async def call(name, op, params, **kwargs):
                data = await real_call(name, op, params, **kwargs)
                if op == "scan_input" and params.get("net"):
                    for d in data["diffs"]:
                        if d.get("net"):
                            d[key] = value
                            sent.append(d["path"])
                return data

            monkeypatch.setattr(m.hub, "call", call)
            error = await _merge_with_a_head_only_file(m, s, ws, monkeypatch, b"VALUE = 1\n")
            assert sent == ["."]
            assert (error.status, error.code) == (503, "secret_scan_unavailable")
            assert "merge" not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs
    asyncio.run(body())


@needs_host_git
def test_merge_scan_input_states_a_net_diff_equal_to_the_working_diff(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    src = make_repo(tmp_path / "source")
    ws = ex.workspace(sid)
    branch = projects.prepare(harness_runner.Project(str(src)), ws, sid)
    (ws / "app.py").write_text("VALUE = 2\n")
    projects.snapshot(ws, "work")  # the working tree matches the head: the net diff is the working diff
    base = branch["base_commit"]
    gate = ex.op_scan_input({"session": sid, "base_commit": base, "snapshot": False, "net": True})
    [root] = [d for d in gate["diffs"] if d["path"] == "."]
    assert root["net_same"] is True and "net" not in root
    view = ex.op_scan_input({"session": sid, "base_commit": base, "snapshot": False})
    assert all("net" not in d and "net_same" not in d for d in view["diffs"])


@needs_host_git
def test_merge_scan_input_sends_a_net_diff_that_differs_without_the_marker(tmp_path):
    ex = executor(tmp_path, [tmp_path])
    sid = "0123456789"
    src = make_repo(tmp_path / "source")
    ws = ex.workspace(sid)
    branch = projects.prepare(harness_runner.Project(str(src)), ws, sid)
    _commit_file_without_checkout(ws, branch["branch"], b"VALUE = 1\n")
    gate = ex.op_scan_input({"session": sid, "base_commit": branch["base_commit"], "snapshot": False, "net": True})
    [root] = [d for d in gate["diffs"] if d["path"] == "."]
    assert "+VALUE = 1" in root["net"] and "net_same" not in root


def _stated(sent: list, change):
    """A `hub.call` stand-in that applies `change` to each repository entry of a Merge's scan input."""
    async def call(real_call, name, op, params, **kwargs):
        data = await real_call(name, op, params, **kwargs)
        if op == "scan_input" and params.get("net"):
            for d in data["diffs"]:
                change(d)
                sent.append(d["path"])
        return data
    return call


@pytest.mark.parametrize("stated", ["marker", "net"])
@needs_host_git
def test_remote_merge_accepts_a_runner_that_states_its_net_diff(tmp_path, monkeypatch, stated):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            real_call, sent = m.hub.call, []

            def change(d):
                assert d.get("net_same") is True and "net" not in d
                if stated == "net":  # the same answer, stated as the net diff itself
                    del d["net_same"]
                    d["net"] = d["diff"]
            stand_in = _stated(sent, change)

            async def call(*args, **kwargs):
                return await stand_in(real_call, *args, **kwargs)

            monkeypatch.setattr(m.hub, "call", call)
            (ws / "app.py").write_text("VALUE = 2\n")
            assert (await m.review(s["id"], "merge"))["review"] == "merged"
            assert sent == ["."] and "merge" in runner.seen_ops
            assert (src / "app.py").read_text() == "VALUE = 2\n"
    asyncio.run(body())


@pytest.mark.parametrize("entry", [{}, {"net_same": "yes"}, {"net_same": False}, {"net_same": True, "net": ""}],
                         ids=["neither", "marker-not-true", "marker-false", "both"])
@needs_host_git
def test_remote_merge_refuses_a_runner_that_does_not_state_its_net_diff(tmp_path, monkeypatch, entry):
    async def body():
        async with session(tmp_path) as (m, s, ws, src, ex, runner):
            refs = sh(src, "for-each-ref", "--format=%(refname) %(objectname)")
            real_call, sent = m.hub.call, []

            def change(d):
                d.pop("net_same", None)
                d.pop("net", None)
                d.update(entry)
            stand_in = _stated(sent, change)

            async def call(*args, **kwargs):
                return await stand_in(real_call, *args, **kwargs)

            monkeypatch.setattr(m.hub, "call", call)
            (ws / "app.py").write_text("VALUE = 2\n")
            with pytest.raises(HarnessError) as error:
                await m.review(s["id"], "merge")
            assert sent == ["."]
            assert (error.value.status, error.value.code) == (503, "secret_scan_unavailable")
            assert "net diff" in str(error.value) and "update the runner" in str(error.value)
            assert "merge" not in runner.seen_ops
            assert sh(src, "for-each-ref", "--format=%(refname) %(objectname)") == refs
            # Changes and Push never ask for the net diff, so they don't need the statement.
            assert (await m.changes(s["id"]))["secret_scan"]["status"] == "ok"
    asyncio.run(body())
