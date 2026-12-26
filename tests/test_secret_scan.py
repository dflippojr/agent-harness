"""Secret scanning before Review push/merge (issue #263): pinned gitleaks over the session's added lines."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from harness import doctor, secret_scan, transcript
from harness.changes import repo_diffs
from harness.config import Project
from harness.llm import Completion
from harness.manager import HarnessError, Manager

from test_api import make_client, wait_for
from test_daemon import Script, call
from test_phase3 import edit_steps, finished, make_repo, project_cfg, sh
from host_git import needs_host_git

# Built at runtime so the repository itself holds no credential-shaped string. Not EXAMPLE-suffixed:
# the pinned aws-access-token rule allowlists AWS's documentation keys.
KEY = "AKIA" + "Z3MPLEK3YT3STQ7Q"
GENERIC = "Zx81pQr7" + "Tm3Kw9Lb2Vn6Hy4Jd"


def diff_of(path: str, added: list[str], context: list[str] = (), removed: list[str] = ()) -> str:
    body = [f" {c}" for c in context] + [f"-{r}" for r in removed] + [f"+{a}" for a in added]
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,{len(context) + len(removed)} +1,{len(context) + len(added)} @@\n" + "\n".join(body) + "\n")


def scanner(tools: Path) -> secret_scan.Scanner:
    return secret_scan.Scanner(tools)


def test_pin_matches_the_shipped_rules():
    assert secret_scan.rules_sha256() == secret_scan.PIN["rules"]["sha256"]
    assert secret_scan.asset_key() in secret_scan.PIN["assets"]
    assert all(len(a["sha256"]) == 64 for a in secret_scan.PIN["assets"].values())


def test_detects_masks_and_redacts_added_lines(gitleaks_tools):
    diff = (diff_of("conf.py", [f'aws = "{KEY}"', "ok = 1"], context=["x = 0"])
            + diff_of("web/client.js", [f'const API_KEY = "{GENERIC}";']))
    result = scanner(gitleaks_tools).scan([{"path": ".", "head": "h1", "diff": diff}], "s1")
    assert result["status"] == "ok"
    found = {(f["file"], f["line"], f["rule"]) for f in result["findings"]}
    assert found == {("conf.py", 2, "aws-access-token"), ("web/client.js", 1, "generic-api-key")}
    aws = next(f for f in result["findings"] if f["rule"] == "aws-access-token")
    assert aws["preview"] == f"{KEY[:2]}…{KEY[-2:]}"
    public = json.dumps(secret_scan.public(result))
    assert KEY not in public and GENERIC not in public and "_spans" not in public
    masked = secret_scan.redact(diff, 0, result["findings"])
    assert KEY not in masked and GENERIC not in masked
    assert f'+aws = "[secret {aws["preview"]}]"' in masked
    assert 'const API_KEY = "[secret Zx…Jd]";' in masked  # only the value is masked, not the assignment


def test_only_added_lines_are_scanned(gitleaks_tools):
    diff = diff_of("old.py", ["clean = True"], context=[f"kept = '{KEY}'"], removed=[f"gone = '{KEY}'"])
    result = scanner(gitleaks_tools).scan([{"path": ".", "head": "h", "diff": diff}], "s1")
    assert result["status"] == "ok" and result["findings"] == []


def test_cache_by_head_diff_and_pin(gitleaks_tools):
    s = scanner(gitleaks_tools)
    repos = [{"path": ".", "head": "h1", "diff": diff_of("a.py", [f"k = '{KEY}'"])}]
    first = s.scan(repos, "s1")
    again = s.scan([dict(r) for r in repos], "s1")
    assert not first["cached"] and again["cached"]
    assert again["findings"] == first["findings"]
    moved = s.scan([{**repos[0], "head": "h2"}], "s1")
    assert not moved["cached"]
    # the fingerprint follows the value and file, not the line, so a dismissal survives later heads
    shifted = s.scan([{"path": ".", "head": "h3", "diff": diff_of("a.py", ["# new", f"k = '{KEY}'"])}], "s1")
    assert shifted["findings"][0]["line"] == 2
    assert shifted["findings"][0]["fingerprint"] == first["findings"][0]["fingerprint"]
    other = s.scan(repos, "s2")
    assert other["findings"][0]["fingerprint"] != first["findings"][0]["fingerprint"]  # salted per session


@needs_host_git
def test_workspace_gitleaks_config_has_no_effect(gitleaks_tools, tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    allow_all = "[allowlist]\nregexes = ['''.*''']\npaths = ['''.*''']\n[extend]\nuseDefault = true\n"
    (repo / ".gitleaks.toml").write_text(allow_all)
    (repo / "creds.py").write_text(f"KEY = '{KEY}'  # gitleaks:allow\n")
    (repo / ".gitleaksignore").write_text(":aws-access-token:2\n:aws-access-token:3\ncreds.py:aws-access-token:1\n")
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "add creds")
    env_cfg = tmp_path / "env.toml"
    env_cfg.write_text(allow_all)
    monkeypatch.setenv("GITLEAKS_CONFIG", str(env_cfg))
    monkeypatch.setenv("GITLEAKS_CONFIG_TOML", allow_all)
    monkeypatch.chdir(repo)  # gitleaks would find .gitleaksignore in its working directory by default
    result = scanner(gitleaks_tools).scan(repo_diffs(repo, base), "s1")
    assert [(f["file"], f["rule"]) for f in result["findings"]] == [("creds.py", "aws-access-token")]


@needs_host_git
def test_untracked_names_git_would_quote_are_diffed(tmp_path):
    repo = make_repo(tmp_path / "ws")
    names = ["my notes.txt", 'q"x.txt', "tab\there.txt"] if sys.platform != "win32" else ["my notes.txt"]
    for name in names:
        (repo / name).write_text(f"aws {KEY}\n")
    (repo / "app.py").write_text("VALUE = 2\n")
    sh(repo, "mv", "app.py", "moved.py")
    [d] = repo_diffs(repo, strict=True)
    assert sorted(f["path"] for f in d["files"]) == sorted([*names, "moved.py"])
    assert d["diff"].count(KEY) == len(names)  # each untracked file's content reaches the scan


def test_missing_or_broken_scanner_is_reported(tmp_path):
    missing = scanner(tmp_path / "none").scan([{"path": ".", "head": "h", "diff": diff_of("a", ["x"])}], "s")
    assert missing["status"] == "unavailable" and "not installed" in missing["message"]
    broken = scanner(tmp_path / "broken")
    broken.problem = lambda: ""
    broken.binary = Path(sys.executable)  # exits non-zero on gitleaks arguments
    result = broken.scan([{"path": ".", "head": "h", "diff": diff_of("a", ["x"])}], "s")
    assert result["status"] == "error" and "exited" in result["message"]
    assert not broken._cache  # errors are not cached


@pytest.mark.parametrize("content_format", ["binary", "-diff", "nul"])
@pytest.mark.parametrize("source", ["worktree", "staged", "untracked", "commit"])
@pytest.mark.parametrize("strict", [False, True])
@needs_host_git
def test_diff_reads_content_as_text(gitleaks_tools, tmp_path, content_format, source, strict):
    repo = make_repo(tmp_path / "ws")
    path = repo / "settings.dat"
    prefix = b"format = \x00\n" if content_format == "nul" else b""
    if content_format != "nul":
        (repo / ".gitattributes").write_text(f"settings.dat {content_format}\n", encoding="utf-8")
    if source != "untracked":
        path.write_bytes(prefix + b"enabled = True\n")
    sh(repo, "add", ".")
    sh(repo, "commit", "--allow-empty", "-qm", "initial content")
    base = sh(repo, "rev-parse", "HEAD")

    added = f"AWS_ACCESS_KEY_ID = '{KEY}'"
    path.write_bytes(prefix + b"enabled = True\n" + added.encode("utf-8") + b"\n")
    if source in {"staged", "commit"}:
        sh(repo, "add", "settings.dat")
    if source == "commit":
        sh(repo, "commit", "-qm", "update content")
        changed_commit = sh(repo, "rev-parse", "HEAD")
        path.write_bytes(prefix + b"enabled = True\n")
        sh(repo, "add", "settings.dat")
        sh(repo, "commit", "-qm", "restore content")

    diffs = repo_diffs(repo, base, strict=strict)
    diff = diffs[0]["diff"]
    if source == "commit":
        assert added not in diff
        diff = next(c["diff"] for c in diffs[0]["commits"] if c["sha"] == changed_commit)
    assert f"+{added}\n" in diff
    result = scanner(gitleaks_tools).scan(diffs, "text-content")
    assert result["status"] == "ok"
    assert [(f["file"], f["rule"]) for f in result["findings"]] == [("settings.dat", "aws-access-token")]


def test_install_rejects_a_bad_checksum_and_doctor_warns(tmp_path, monkeypatch, capsys):
    s = scanner(tmp_path / "tools")
    problem = s.install(fetch=lambda url: b"not the release")
    assert "checksum mismatch" in problem
    assert not s.binary.exists()
    assert "checksum mismatch" in s.bootstrap_error()
    monkeypatch.setattr(secret_scan, "tools_dir", lambda cfg: tmp_path / "tools")
    report = doctor.Report()
    doctor.check_secret_scanner(report, object())
    out = capsys.readouterr().out
    assert report.warned == 1 and "not installed" in out and "checksum mismatch" in out


def test_doctor_ok_with_the_pinned_binary(gitleaks_tools, capsys):
    report = doctor.Report()
    doctor.check_secret_scanner(report, object())
    assert report.warned == 0 and secret_scan.SCANNER in capsys.readouterr().out


# Review gate on a real local project
def _leaks(m: Manager, sid: str, caplog) -> list[str]:
    """Every place the fixture value must never reach."""
    places = {
        "events": json.dumps(m.db.sessions.events(sid)),
        "audit": json.dumps(m.db.accounts.list_audit()),
        "transcript": transcript.render(m.db, sid),
        "logs": caplog.text,
    }
    files = list(m.cfg.transcripts_dir.glob("*")) if m.cfg.transcripts_dir.exists() else []
    places.update({f"file:{p.name}": p.read_text(encoding="utf-8", errors="replace") for p in files if p.is_file()})
    return [name for name, text in places.items() if KEY in text]


@needs_host_git
def test_committed_key_blocks_merge_until_dismissed(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        (ws / "settings.py").write_text(f"AWS_ACCESS_KEY_ID = '{KEY}'\n")  # e.g. copied from .env
        sh(ws, "add", "settings.py")
        sh(ws, "commit", "-qm", "settings")

        with pytest.raises(HarnessError) as e:
            await m.review(sid, "merge")
        assert e.value.status == 409 and e.value.code == "secret_findings"
        assert "1 possible secret (aws-access-token: 1)" in str(e.value)
        assert e.value.details == {"findings": 1, "rules": {"aws-access-token": 1}}
        assert KEY not in str(e.value)
        assert (src / "app.py").read_text() == "VALUE = 1\n"  # nothing merged

        data = await m.changes(sid)
        scan = data["secret_scan"]
        assert scan["open"] == 1 and scan["cached"]  # the gate's scan of this head is reused
        finding = scan["findings"][0]
        assert (finding["file"], finding["line"], finding["dismissed"]) == ("settings.py", 1, False)
        assert KEY not in json.dumps(data)
        assert f"[secret {finding['preview']}]" in data["repos"][0]["diff"]

        with pytest.raises(HarnessError) as e:
            await m.dismiss_secret_finding(sid, finding["fingerprint"], "   ", "owner")
        assert e.value.status == 400
        with pytest.raises(HarnessError) as e:
            await m.dismiss_secret_finding(sid, "nope", "test fixture", "owner")
        assert e.value.status == 404
        await m.dismiss_secret_finding(sid, finding["fingerprint"], "test fixture, not a real key", "owner")
        audit = [a for a in m.db.accounts.list_audit() if a["action"] == "secret_finding_dismiss"]
        assert len(audit) == 1 and audit[0]["actor_id"] == "owner" and audit[0]["target_id"] == sid
        detail = json.loads(audit[0]["detail"])
        assert detail == {"session": sid, "rule": "aws-access-token", "repo": ".", "file": "settings.py", "line": 1,
                          "fingerprint": finding["fingerprint"], "reason": "test fixture, not a real key"}

        # a later head that moves the line keeps the dismissal
        (ws / "settings.py").write_text(f"# settings\nAWS_ACCESS_KEY_ID = '{KEY}'\n")
        scan = (await m.changes(sid))["secret_scan"]
        assert scan["findings"][0]["line"] == 2 and scan["findings"][0]["dismissed"] and scan["open"] == 0

        s = await m.review(sid, "merge")
        assert s["review"] == "merged"
        assert _leaks(m, sid, caplog) == []
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_removing_the_key_from_the_diff_unblocks_merge(tmp_path):
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps(f"VALUE = 2\nKEY = '{KEY}'\n"))
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "merge")
        assert e.value.status == 409
        (Path(s["workspace"]) / "app.py").write_text("VALUE = 2\n")
        s = await m.review(s["id"], "merge")
        assert s["review"] == "merged"
        assert KEY not in (src / "app.py").read_text()
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_uncommitted_key_blocks_push(tmp_path, caplog):
    remote = make_repo(tmp_path / "remote.git", bare=True)
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        (Path(s["workspace"]) / "notes.txt").write_text(f"aws {KEY}\n")  # never committed by the agent
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "push")
        assert e.value.status == 409 and e.value.code == "secret_findings"
        assert sh(remote, "branch", "--list", s["branch"]) == ""  # nothing pushed
        assert _leaks(m, s["id"], caplog) == []
        await m.stop()
    asyncio.run(body())


def _commit_then_remove_key(ws: Path) -> str:
    """Commit a key, then a commit that removes it: the net diff is clean, the first commit is not."""
    (ws / "settings.py").write_text(f"AWS_ACCESS_KEY_ID = '{KEY}'\n")
    sh(ws, "add", "settings.py")
    sh(ws, "commit", "-qm", "add key")
    added = sh(ws, "rev-parse", "HEAD").strip()
    (ws / "settings.py").write_text("import os\nAWS_ACCESS_KEY_ID = os.environ['AWS_ACCESS_KEY_ID']\n")
    sh(ws, "commit", "-qam", "read it from the environment")
    return added


@needs_host_git
def test_key_removed_by_a_later_commit_blocks_push_until_dismissed(tmp_path, caplog):
    remote = make_repo(tmp_path / "remote.git", bare=True)
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        added = _commit_then_remove_key(ws)

        with pytest.raises(HarnessError) as e:
            await m.review(sid, "push")
        assert e.value.status == 409 and e.value.code == "secret_findings"
        assert e.value.details == {"findings": 1, "rules": {"aws-access-token": 1}}
        assert sh(remote, "branch", "--list", s["branch"]) == ""  # nothing pushed

        data = await m.changes(sid)
        assert KEY not in json.dumps(data)
        [finding] = data["secret_scan"]["findings"]
        assert (finding["file"], finding["line"], finding["commit"]) == ("settings.py", 1, added[:12])
        assert finding["fingerprint"] != _net_fingerprint(m, sid, ws)  # the commit is part of the fingerprint

        await m.dismiss_secret_finding(sid, finding["fingerprint"], "rotated; history is fine", "owner")
        s = await m.review(sid, "push")
        assert s["review"] == "pushed"
        assert _leaks(m, sid, caplog) == []
        await m.stop()
    asyncio.run(body())


def _user_messages(m: Manager, sid: str) -> list[str]:
    return [e["data"]["content"] for e in m.db.sessions.events(sid) if e["type"] == "user_message"]


@needs_host_git
def test_ask_fix_on_a_commit_only_finding_asks_for_a_history_rewrite(tmp_path, caplog):
    """Owner decision on #263: a value only in an earlier commit is not skipped; the agent is asked to rewrite
    the branch's own commits, and Push is allowed once no commit since the base has it."""
    remote = make_repo(tmp_path / "remote.git", bare=True)
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=Script([*edit_steps().steps, Completion(content="Rewrote the branch.")]))
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        sid, ws, base = s["id"], Path(s["workspace"]), s["base_commit"]
        added = _commit_then_remove_key(ws)
        before = _user_messages(m, sid)

        result = await m.secret_findings_fix(sid)
        assert result["drafts"] == [] and result["already_drafted"] == 0 and result["pushed"] == []
        assert [f["commit"] for f in result["rewrite"]] == [added[:12]]
        assert result["message"].startswith("Asked the agent to remove 1 finding from the branch's earlier commits")
        assert "already have draft" not in result["message"]
        [sent] = _user_messages(m, sid)[len(before):]
        assert f"commit {added[:12]}: settings.py line 1, rule aws-access-token" in sent
        assert f"{base[:12]}..HEAD" in sent and "do not push" in sent and KEY not in sent
        await finished(m, sid)

        # The agent's rewrite: the same changes, with no commit since the base adding the value.
        sh(ws, "reset", "-q", "--soft", base)
        sh(ws, "commit", "-qm", "bump, reading the key from the environment")
        assert KEY not in sh(ws, "log", "-p", f"{base}..HEAD")
        assert (await m.changes(sid))["secret_scan"]["findings"] == []
        assert (await m.review(sid, "push"))["review"] == "pushed"
        assert _leaks(m, sid, caplog) == []
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_ask_fix_on_a_commit_already_pushed_says_dismiss_instead(tmp_path):
    """Nothing at or before the remote branch's tip is rewritten: that needs a force-push, so only dismiss is left."""
    remote = make_repo(tmp_path / "remote.git", bare=True)
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        sid, ws, branch = s["id"], Path(s["workspace"]), s["branch"]
        _commit_then_remove_key(ws)
        sh(ws, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")  # pushed outside the gate
        sent = _user_messages(m, sid)

        result = await m.secret_findings_fix(sid)
        assert result["rewrite"] == [] and len(result["pushed"]) == 1 and result["drafts"] == []
        assert "force-push" in result["message"] and "dismiss them with a reason" in result["message"]
        assert "that are, or may be, on the remote branch already" in result["message"]
        assert _user_messages(m, sid) == sent  # nothing asked of the agent

        # A push the harness recorded counts too (a member GitHub push leaves no remote-tracking ref here).
        sh(ws, "update-ref", "-d", f"refs/remotes/origin/{branch}")
        assert (await m.secret_findings_fix(sid))["rewrite"] != []  # the remote-tracking ref was the evidence
        await finished(m, sid)
        m.bus.emit(sid, "review", {"action": "push", "state": "pushed", "detail": "",
                                   "head": sh(ws, "rev-parse", "HEAD")[:12]})
        result = await m.secret_findings_fix(sid)
        assert result["rewrite"] == [] and len(result["pushed"]) == 1
        with pytest.raises(HarnessError) as e:
            await m.review(sid, "push")
        assert e.value.code == "secret_findings"
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_key_moved_to_another_file_still_blocks_push_for_its_commit(tmp_path, caplog):
    """dev.env gets the key and loses it again; prod.env has it at HEAD. Dismissing the prod.env finding
    must not let the dev.env commit through, so the commit's finding is not folded into it."""
    remote = make_repo(tmp_path / "remote.git", bare=True)
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        sid, ws = s["id"], Path(s["workspace"])
        (ws / "dev.env").write_text(f"AWS_ACCESS_KEY_ID={KEY}\n")
        sh(ws, "add", "dev.env")
        sh(ws, "commit", "-qm", "dev key")
        added = sh(ws, "rev-parse", "HEAD").strip()
        (ws / "dev.env").write_text("AWS_ACCESS_KEY_ID=\n")
        sh(ws, "commit", "-qam", "drop dev key")
        (ws / "prod.env").write_text(f"AWS_ACCESS_KEY_ID={KEY}\n")

        findings = (await m.changes(sid))["secret_scan"]["findings"]
        assert sorted((f["file"], f.get("commit", "")) for f in findings) == [("dev.env", added[:12]), ("prod.env", "")]
        prod = next(f for f in findings if f["file"] == "prod.env")
        await m.dismiss_secret_finding(sid, prod["fingerprint"], "test fixture", "owner")
        with pytest.raises(HarnessError) as e:
            await m.review(sid, "push")
        assert e.value.code == "secret_findings" and e.value.details["findings"] == 1
        assert sh(remote, "branch", "--list", s["branch"]) == ""
        assert _leaks(m, sid, caplog) == []
        await m.stop()
    asyncio.run(body())


def _net_fingerprint(m: Manager, sid: str, ws: Path) -> str:
    """The fingerprint the same value would have in the working diff."""
    diffs = [{"path": ".", "head": "x", "diff": diff_of("settings.py", [f"AWS_ACCESS_KEY_ID = '{KEY}'"])}]
    return m.secret_scanner.scan(diffs, sid)["findings"][0]["fingerprint"]


@needs_host_git
def test_key_removed_by_a_later_commit_does_not_block_merge(tmp_path):
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        _commit_then_remove_key(Path(s["workspace"]))
        assert (await m.changes(s["id"]))["secret_scan"]["open"] == 1  # shown, but a squash merge drops it
        s = await m.review(s["id"], "merge")
        assert s["review"] == "merged"
        assert KEY not in (src / "settings.py").read_text()
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_clean_multi_commit_push_passes(tmp_path):
    remote = make_repo(tmp_path / "remote.git", bare=True)
    cfg = project_cfg(tmp_path, remote.as_uri())

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        ws = Path(s["workspace"])
        for n in range(3):
            (ws / f"step{n}.py").write_text(f"STEP = {n}\n")
            sh(ws, "add", ".")
            sh(ws, "commit", "-qm", f"step {n}")
        scan = (await m.changes(s["id"]))["secret_scan"]
        assert scan["status"] == "ok" and scan["findings"] == [] and not scan["cached"]
        assert (await m.changes(s["id"]))["secret_scan"]["cached"]
        s = await m.review(s["id"], "push")
        assert s["review"] == "pushed"
        assert sh(remote, "branch", "--list", s["branch"]).strip()
        await m.stop()
    asyncio.run(body())


def test_cache_covers_the_commit_range(gitleaks_tools):
    sc = scanner(gitleaks_tools)
    clean = {"path": ".", "head": "h", "diff": diff_of("a.py", ["x = 1"])}
    first = sc.scan([{**clean, "commits": [{"sha": "a" * 40, "diff": diff_of("a.py", ["x = 1"])}]}], "salt")
    assert first["findings"] == [] and not first["cached"]
    leaky = {"sha": "b" * 40, "diff": diff_of("k.py", [f"key = '{KEY}'"])}
    second = sc.scan([{**clean, "commits": [{"sha": "a" * 40, "diff": diff_of("a.py", ["x = 1"])}, leaky]}], "salt")
    assert not second["cached"] and [f["commit"] for f in second["findings"]] == ["b" * 12]


@needs_host_git
def test_scanner_failure_blocks_push_and_merge(tmp_path):
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        m.secret_scanner = secret_scan.Scanner(tmp_path / "no-tools")
        for action in ("merge", "push"):
            with pytest.raises(HarnessError) as e:
                await m.review(s["id"], action)
            assert e.value.status == 503 and e.value.code == "secret_scan_unavailable"
            assert "not installed" in str(e.value)
        assert (src / "app.py").read_text() == "VALUE = 1\n"
        assert (await m.changes(s["id"]))["secret_scan"]["status"] == "unavailable"
        assert (await m.review(s["id"], "discard"))["review"] == "discarded"  # discard needs no scan
        await m.stop()
    asyncio.run(body())


def test_daemon_start_fetches_a_missing_scanner(tmp_path, gitleaks_tools, monkeypatch):
    cfg = project_cfg(tmp_path, str(make_repo(tmp_path / "src")))
    monkeypatch.setattr(secret_scan, "tools_dir", lambda cfg: tmp_path / "tools")
    archive = {}

    def fetch(url):
        archive["url"] = url
        return _real_archive(gitleaks_tools)
    monkeypatch.setattr(secret_scan, "_download", fetch)

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        await m._scanner_waited()
        assert m.secret_scanner.problem() == ""
        assert archive["url"].endswith(secret_scan.PIN["assets"][secret_scan.asset_key()]["name"])
        await m.stop()
    asyncio.run(body())


def test_stop_during_the_start_up_fetch_returns_and_installs_nothing(tmp_path, gitleaks_tools, monkeypatch):
    # The stand-in fetch blocks this long unless the test releases it first, and a passing run releases it at once, so
    # the hold costs nothing when the stop is right. The checks ask whether the fetch had finished, not how long a stop
    # took: a stop returns in milliseconds, far inside this hold on any host. A stop that waits for the fetch fails the
    # `returned` check. The wait_for below is only a backstop against a stop that hangs outright.
    hold = 120
    cfg = project_cfg(tmp_path, str(make_repo(tmp_path / "src")))
    monkeypatch.setattr(secret_scan, "tools_dir", lambda cfg: tmp_path / "tools")
    fetching, release, returned = threading.Event(), threading.Event(), threading.Event()

    def fetch(url):
        try:
            fetching.set()
            release.wait(hold)
            return _real_archive(gitleaks_tools)
        finally:
            returned.set()  # the fetch has finished on its own, whatever the stop did
    monkeypatch.setattr(secret_scan, "_download", fetch)

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        assert await asyncio.to_thread(fetching.wait, hold)
        await asyncio.wait_for(m.stop(), hold)
        assert not returned.is_set()  # the stop returned while the fetch was still blocked
        assert m._scanner_boot.done()
        assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []
        return m

    m = asyncio.run(body())
    assert not returned.is_set()  # asyncio.run ended without waiting for the fetch either
    release.set()
    for t in [t for t in threading.enumerate() if t.name == "secret-scanner-fetch"]:
        t.join(hold)
    # the fetch finished after stop(): nothing was installed or recorded
    assert not m.secret_scanner.binary.exists() and not m.secret_scanner.error_file.exists()
    assert not list((tmp_path / "tools").rglob("*.part"))


def _real_archive(tools: Path) -> bytes:
    """The pinned release archive, kept next to the shared test binary so only one download ever happens. A restored CI
    cache already holds it, and a fetch then fails (#1116)."""
    from conftest import archive_fetch, scanner_fetch
    asset = secret_scan.PIN["assets"][secret_scan.asset_key()]
    return archive_fetch(tools, scanner_fetch(os.environ))(secret_scan.PIN["url"].format(name=asset["name"]))


# API: Ask agent to fix, Dismiss (owner only)
@needs_host_git
def test_api_fix_drafts_and_owner_only_dismiss(tmp_path):
    steps = [Completion(tool_calls=[call("write_file", 0, path="app.py", content="VALUE = 2\n")]),
             Completion(content="done"), Completion(content="removed it")]
    client, m, _ = make_client(tmp_path, steps)
    src = make_repo(tmp_path / "src")
    m.cfg.projects["proj"] = Project(name="proj", repo=str(src))
    with client:
        s = client.post("/sessions", json={"prompt": "bump", "project": "proj"}).json()
        sid = s["id"]
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        ws = Path(m.db.sessions.get_session(sid)["workspace"])
        (ws / "deploy.sh").write_text(f"#!/bin/sh\nexport AWS_ACCESS_KEY_ID={KEY}\n")

        changes = client.get(f"/sessions/{sid}/changes")
        assert changes.status_code == 200 and KEY not in changes.text
        finding = changes.json()["secret_scan"]["findings"][0]
        merge = client.post(f"/sessions/{sid}/review/merge")
        assert merge.status_code == 409 and merge.json()["error"]["code"] == "secret_findings"
        assert KEY not in merge.text

        made = client.post(f"/sessions/{sid}/secret-findings/fix")
        assert made.status_code == 201 and len(made.json()["drafts"]) == 1
        assert made.json()["message"].startswith("Drafted 1 review comment;")
        draft = made.json()["drafts"][0]
        assert (draft["path"], draft["start_line"], draft["side"]) == ("deploy.sh", 2, "new")
        assert "aws-access-token" in draft["comment"] and KEY not in made.text
        again = client.post(f"/sessions/{sid}/secret-findings/fix").json()
        assert again["drafts"] == [] and again["already_drafted"] == 1  # no duplicate drafts
        assert again["message"].startswith("The findings in the diff already have draft comments")
        assert client.post(f"/sessions/{sid}/review-comments/send").status_code == 200
        # Final git/checkpoint work continues after the terminal status is written.
        wait_for(lambda: m.db.sessions.get_session(sid)["status"] == "done" and sid not in m.tasks)
        sent = [e["data"]["content"] for e in m.db.sessions.events(sid) if e["type"] == "user_message"][-1]
        assert "deploy.sh, line 2" in sent and "aws-access-token" in sent and KEY not in sent

        app = client.post("/keys", json={"name": "shop", "kind": "app", "scopes": ["sessions", "sessions:all"]}).json()
        auth = {"Authorization": f"Bearer {app['key']}"}
        url = f"/api/v1/sessions/{sid}/secret-findings/{finding['fingerprint']}/dismiss"
        # app tokens never dismiss or draft (403, or 404 where the session isn't theirs to see)
        assert client.post(url, json={"reason": "fixture"}, headers=auth).status_code in (403, 404)
        assert client.post(f"/api/v1/sessions/{sid}/secret-findings/fix", headers=auth).status_code in (403, 404)
        web = f"/sessions/{sid}/secret-findings/{finding['fingerprint']}/dismiss"
        assert client.post(web, json={"reason": ""}).status_code == 400
        done = client.post(web, json={"reason": "fixture key for a test"})
        assert done.status_code == 200 and done.json()["dismissed"]
        assert client.post(f"/sessions/{sid}/review/merge").status_code == 200
        assert KEY not in client.get(f"/sessions/{sid}/transcript").text


# Merge and Push publish exactly the commit that was scanned
async def _published_key_session(tmp_path: Path, action: str):
    """A finished session whose run committed a key, on a local source (merge) or a URL source (push)."""
    if action == "merge":
        src = make_repo(tmp_path / "src")
        cfg = project_cfg(tmp_path, str(src))
    else:
        src = make_repo(tmp_path / "remote.git", bare=True)
        cfg = project_cfg(tmp_path, src.as_uri())
    m = Manager(cfg, chat=edit_steps(f"VALUE = 2\nKEY = '{KEY}'\n"))
    await m.start(maintenance=False)
    s = await finished(m, m.create("bump", project="proj")["id"])
    return m, s, Path(s["workspace"]), src


def _assert_nothing_published(src: Path, action: str, branch: str, base_tip: str) -> None:
    assert sh(src, "rev-parse", "main") == base_tip
    if action == "merge":
        assert KEY not in sh(src, "show", "main:app.py")
    else:
        assert sh(src, "branch", "--list", branch) == ""


@pytest.mark.parametrize("action", ["merge", "push"])
@pytest.mark.parametrize("checkout", ["detached", "other-branch"])
@needs_host_git
def test_review_refuses_unless_the_session_branch_is_checked_out(tmp_path, action, checkout):
    async def body():
        m, s, ws, src = await _published_key_session(tmp_path, action)
        base_tip = sh(src, "rev-parse", "main")
        if checkout == "detached":
            sh(ws, "checkout", "-q", "--detach", s["base_commit"])
        else:
            sh(ws, "checkout", "-q", "-b", "elsewhere", s["base_commit"])
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], action)
        assert e.value.status == 409
        assert m.db.sessions.get_session(s["id"])["review"] == ""
        _assert_nothing_published(src, action, s["branch"], base_tip)
        await m.stop()
    asyncio.run(body())


def _replace_with_tree(ws: Path, commit: str, tree: str, parent: str | None) -> None:
    args = ["commit-tree", tree, "-m", "replacement"] + (["-p", parent] if parent else [])
    sh(ws, "replace", "-f", commit, sh(ws, *args))


@pytest.mark.parametrize("action,replaced", [
    ("merge", "base"), ("push", "base"), ("merge", "base-and-session"), ("push", "base-and-session"),
    ("merge", "session"), ("push", "session"), ("merge", "blob"), ("push", "blob"),
])
@needs_host_git
def test_scan_reads_the_objects_that_get_published(tmp_path, action, replaced):
    async def body():
        m, s, ws, src = await _published_key_session(tmp_path, action)
        base_tip = sh(src, "rev-parse", "main")
        head, base = sh(ws, "rev-parse", "HEAD"), s["base_commit"]
        if replaced == "blob":
            clean = sh(ws, "hash-object", "-w", "--stdin")  # an empty blob
            sh(ws, "replace", "-f", sh(ws, "rev-parse", "HEAD:app.py"), clean)
        else:
            tree = sh(ws, "rev-parse", "HEAD^{tree}")
            if replaced != "session":
                _replace_with_tree(ws, base, tree, None)
            if replaced != "base":
                _replace_with_tree(ws, head, sh(ws, "rev-parse", f"{base}^{{tree}}") if replaced == "session" else tree,
                                   base)
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], action)
        assert (e.value.status, e.value.code) == (409, "secret_findings")
        _assert_nothing_published(src, action, s["branch"], base_tip)
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("action", ["merge", "push"])
@needs_host_git
def test_review_refuses_when_the_workspace_root_is_not_a_repository(tmp_path, action):
    async def body():
        m, s, ws, src = await _published_key_session(tmp_path, action)
        base_tip = sh(src, "rev-parse", "main")
        shutil.rmtree(ws / ".git")
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], action)
        assert e.value.status == 409
        _assert_nothing_published(src, action, s["branch"], base_tip)
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("action", ["merge", "push"])
@needs_host_git
def test_review_refuses_when_the_scan_cannot_read_the_workspace(tmp_path, action):
    async def body():
        m, s, ws, src = await _published_key_session(tmp_path, action)
        base_tip = sh(src, "rev-parse", "main")
        tree = sh(ws, "rev-parse", f"{s['base_commit']}^{{tree}}")
        for pack in (ws / ".git" / "objects" / "pack").glob("*.pack"):  # loosen the clone's packs
            moved = tmp_path / pack.name
            pack.rename(moved)
            pack.with_suffix(".idx").unlink()
            subprocess.run(["git", "-C", str(ws), "unpack-objects", "-q"], stdin=moved.open("rb"), check=True)
        (ws / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], action)
        assert (e.value.status, e.value.code) == (503, "secret_scan_unavailable") and KEY not in str(e.value)
        assert KEY not in json.dumps([ev for ev in m.db.sessions.events(s["id"]) if ev["type"] == "error"])
        _assert_nothing_published(src, action, s["branch"], base_tip)
        await m.stop()
    asyncio.run(body())


def _commit_key_without_checkout(ws: Path, branch: str, *, index: bool = False) -> str:
    """Point `branch` at a new commit that adds a key file, leaving the working tree as it is (and the index too,
    unless `index`)."""
    blob = subprocess.run(["git", "-C", str(ws), "hash-object", "-w", "--stdin"], input=f"KEY = '{KEY}'\n",
                          check=True, capture_output=True, text=True).stdout.strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(ws.parent / f"{ws.name}-scratch-index")}
    git = ["git", "-C", str(ws), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "read-tree", "HEAD"], env=env, check=True)
    subprocess.run([*git, "update-index", "--add", "--cacheinfo", f"100644,{blob},keys.py"], env=env, check=True)
    tree = subprocess.run([*git, "write-tree"], env=env, check=True, capture_output=True, text=True).stdout.strip()
    commit = sh(ws, "commit-tree", tree, "-p", "HEAD", "-m", "keys")
    sh(ws, "update-ref", f"refs/heads/{branch}", commit)
    if index:
        sh(ws, "read-tree", commit)
    return commit


@needs_host_git
def test_merge_scans_the_tree_of_the_commit_it_publishes(tmp_path, monkeypatch):
    from harness import projects

    async def body():
        m, s, ws, src = await _published_key_session(tmp_path, "merge")
        (ws / "app.py").write_text("VALUE = 2\n")  # a clean working tree
        real = projects.snapshot

        def snapshot(workspace, message):
            done = real(workspace, message)
            _commit_key_without_checkout(ws, s["branch"])  # the branch moves between the snapshot and the scan
            return done

        monkeypatch.setattr(projects, "snapshot", snapshot)
        base_tip = sh(src, "rev-parse", "main")
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "merge")
        assert (e.value.status, e.value.code) == (409, "secret_findings")
        _assert_nothing_published(src, "merge", s["branch"], base_tip)
        assert "keys.py" not in sh(src, "ls-tree", "--name-only", "main")
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("action", ["merge", "push"])
@needs_host_git
def test_review_refuses_while_the_session_container_is_still_running(tmp_path, monkeypatch, action):
    from harness import sandbox as sandbox_mod

    async def body():
        if action == "merge":
            src = make_repo(tmp_path / "src")
            cfg = project_cfg(tmp_path, str(src))
        else:
            src = make_repo(tmp_path / "remote.git", bare=True)
            cfg = project_cfg(tmp_path, src.as_uri())
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        base_tip = sh(src, "rev-parse", "main")
        sb = m.runner.sandbox(s)
        sb.container_id = "c" * 64
        stop_code = [1]

        async def run_cmd(args, *a, **k):
            assert args[:2] == ["docker", "stop"]
            return stop_code[0], "", "the daemon did not answer"

        monkeypatch.setattr(sandbox_mod, "run_cmd", run_cmd)
        await sb.stop()
        assert sb.stop_failed
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], action)
        assert (e.value.status, e.value.code) == (409, "session_container_running")
        assert "send the session a message" in str(e.value)  # its run ends with a stop that clears this
        _assert_nothing_published(src, action, s["branch"], base_tip)

        stop_code[0] = 0
        await sb.stop()
        assert not sb.stop_failed
        assert (await m.review(s["id"], action))["review"] == ("merged" if action == "merge" else "pushed")
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_review_event_names_the_published_commit(tmp_path, monkeypatch):
    from harness import projects
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        ws = Path(s["workspace"])
        scanned = sh(ws, "rev-parse", "HEAD")
        real = projects.merge

        def merge(*args, **kwargs):
            result = real(*args, **kwargs)
            (ws / "later.txt").write_text("later\n")  # the workspace moves on after the publish
            sh(ws, "add", "later.txt")
            sh(ws, "commit", "-qm", "later")
            return result

        monkeypatch.setattr(projects, "merge", merge)
        assert (await m.review(s["id"], "merge"))["review"] == "merged"
        [event] = [e for e in m.db.sessions.events(s["id"]) if e["type"] == "review"]
        assert event["data"]["head"] == scanned[:12]
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("docker", ["running", "no-install-label", "unreachable", "other-install", "none"])
@needs_host_git
def test_review_asks_docker_whether_a_session_container_runs(tmp_path, monkeypatch, docker):
    from harness import sandbox as sandbox_mod
    real = getattr(sandbox_mod, "_running_session_containers", None)
    if real is not None:  # the suite's stub answers "none running"; this test drives the real query
        monkeypatch.setattr(sandbox_mod, "running_session_containers", real)
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        await m.stop()
        install = sandbox_mod.install_identity(cfg.data_dir)
        cid = "a" * 64
        listed = {"running": f"{cid} {install}\n", "no-install-label": f"{cid} \n",
                  "other-install": f"{cid} iother\n", "none": ""}
        asked = []

        async def run_cmd(args, *a, **k):
            if args[:2] == ["docker", "ps"]:
                asked.append(args)
                if docker == "unreachable":
                    return 1, "", "Cannot connect to the Docker daemon"
                return 0, listed[docker], ""
            return 0, "", ""

        monkeypatch.setattr(sandbox_mod, "run_cmd", run_cmd)
        m = Manager(cfg, chat=edit_steps())  # a new process: it holds no sandbox object for the session
        await m.start(maintenance=False)
        base_tip = sh(src, "rev-parse", "main")
        if docker in ("running", "no-install-label", "unreachable"):
            for action in ("merge", "push"):
                with pytest.raises(HarnessError) as e:
                    await m.review(s["id"], action)
                expected = (409, "session_container_running") if docker != "unreachable" else \
                    (503, "session_container_unknown")
                assert (e.value.status, e.value.code) == expected
            assert sh(src, "rev-parse", "main") == base_tip
            assert any(f"label=agent-harness.session={s['id']}" in a for a in asked)
            assert any("status=running" in a for a in asked)
            assert any("status=paused" in a and "status=restarting" in a for a in asked)
        else:
            assert (await m.review(s["id"], "merge"))["review"] == "merged"
        await m.stop()
    asyncio.run(body())


def test_removing_the_container_clears_a_failed_stop(tmp_path, monkeypatch):
    from harness import sandbox as sandbox_mod
    from harness.sandbox import Sandbox
    from harness.config import SandboxConfig

    async def run_cmd(args, *a, **k):
        return (1, "", "the daemon did not answer") if args[:2] == ["docker", "stop"] else (0, "", "")

    async def body():
        monkeypatch.setattr(sandbox_mod, "run_cmd", run_cmd)
        sb = Sandbox("0123456789", tmp_path, SandboxConfig(), install="itest")
        sb.container_id = "b" * 64
        await sb.stop()
        assert sb.stop_failed
        await sb._discard()
        assert not sb.stop_failed and sb.container_id == ""
    asyncio.run(body())


class _Engine:
    """A Docker engine for one session's containers: `ps` honours label and status filters, `rm -f` removes, and
    `stop`, `rm` and `kill` fail while it is `broken`. `calls` records every docker argv."""

    def __init__(self):
        self.containers: dict[str, dict] = {}
        self.broken = False
        self.calls: list[list[str]] = []

    async def run_cmd(self, args, *a, **k):
        self.calls.append(list(args))
        verb = args[1] if len(args) > 1 else ""
        if verb == "ps":
            filters = [args[i + 1] for i, x in enumerate(args) if x == "--filter"]
            labels = [f[len("label="):].split("=", 1) for f in filters if f.startswith("label=")]
            statuses = {f[len("status="):] for f in filters if f.startswith("status=")}
            if not statuses and "-a" not in args:
                statuses = {"running"}
            lines = []
            for cid, c in self.containers.items():
                if any(c["labels"].get(key) != value for key, value in labels):
                    continue
                if statuses and c["status"] not in statuses:
                    continue
                with_owner = "agent-harness.install" in args[-1]
                lines.append(f"{cid} {c['labels'].get('agent-harness.install', '')}" if with_owner else cid)
            return 0, "".join(f"{line}\n" for line in lines), ""
        if verb == "container" and args[2] == "inspect":
            c = self.containers.get(args[3])
            if c is None:
                return 1, "", f"Error response from daemon: No such container: {args[3]}"
            return 0, json.dumps([{"Id": args[3], "Config": {"Labels": c["labels"]}, "Mounts": [],
                                   "State": {"Status": c["status"]}}]), ""
        if verb in ("stop", "rm", "kill") and self.broken:
            return 1, "", "the daemon did not answer"
        if verb == "stop":
            self.containers[args[-1]]["status"] = "exited"
        if verb == "rm":
            self.containers.pop(args[-1], None)
        return 0, "", ""


@pytest.mark.parametrize("left", ["sandbox", "no-install-label", "paused", "restarting", "after-a-run"])
@needs_host_git
def test_a_text_only_run_removes_the_container_a_refused_merge_found(tmp_path, monkeypatch, left):
    from harness import sandbox as sandbox_mod
    real = getattr(sandbox_mod, "_running_session_containers", None)
    if real is not None:  # the suite's stub answers "none running"; this test drives the real query
        monkeypatch.setattr(sandbox_mod, "running_session_containers", real)
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))
    engine = _Engine()

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        sid = s["id"]
        install = sandbox_mod.install_identity(cfg.data_dir)
        cid = "d" * 64
        labels = {"agent-harness.session": sid}  # a provider CLI container carries only the session label
        if left != "no-install-label":
            labels.update({"agent-harness.sandbox": sid, "agent-harness.install": install})
        status = left if left in ("paused", "restarting") else "running"
        engine.containers[cid] = {"labels": labels, "status": status}
        monkeypatch.setattr(sandbox_mod, "run_cmd", engine.run_cmd)

        sb = m.runner.sandbox(s)  # the run's stop fails, and the daemon restarts with the container still there
        sb.container_id = cid
        engine.broken = True
        await sb.stop()
        assert sb.stop_failed
        await m.stop()
        engine.broken = False
        engine.containers[cid]["status"] = status

        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        if left == "after-a-run":  # a run after the restart leaves the server holding a sandbox object
            await m.send(sid, "anything else?")
            await finished(m, sid)
            assert cid in engine.containers
        base_tip = sh(src, "rev-parse", "main")
        with pytest.raises(HarnessError) as e:
            await m.review(sid, "merge")
        assert (e.value.status, e.value.code) == (409, "session_container_running")
        assert sh(src, "rev-parse", "main") == base_tip

        engine.calls.clear()
        await m.send(sid, "thanks")  # the model answers with text only: nothing touches the sandbox
        await finished(m, sid)
        assert not any(c[1] in ("create", "run", "exec", "start") for c in engine.calls)
        assert ["docker", "rm", "-f", cid] in engine.calls
        assert cid not in engine.containers
        assert (await m.review(sid, "merge"))["review"] == "merged"
        await m.stop()
    asyncio.run(body())


def test_an_idle_stop_leaves_the_running_containers_of_the_session(tmp_path, monkeypatch):
    from harness import sandbox as sandbox_mod
    from harness.config import SandboxConfig
    from harness.sandbox import Sandbox
    real = getattr(sandbox_mod, "_running_session_containers", None)
    if real is not None:
        monkeypatch.setattr(sandbox_mod, "running_session_containers", real)
    engine = _Engine()
    sid, current, cli = "0123456789", "e" * 64, "f" * 64
    engine.containers[current] = {"status": "running", "labels": {
        "agent-harness.session": sid, "agent-harness.sandbox": sid, "agent-harness.install": "itest"}}
    engine.containers[cli] = {"status": "running", "labels": {"agent-harness.session": sid}}

    async def body():
        monkeypatch.setattr(sandbox_mod, "run_cmd", engine.run_cmd)
        sb = Sandbox(sid, tmp_path, SandboxConfig(), install="itest")
        sb.container_id = current
        sb.mark_left_running()  # a refused Merge found a container; then a run started its provider CLI
        assert await sb.stop_if_idle()  # the idle stop in the middle of that run
        assert engine.containers[current]["status"] == "exited"
        assert cli in engine.containers
        await sb.stop()  # the run's end
        assert cli not in engine.containers
    asyncio.run(body())
