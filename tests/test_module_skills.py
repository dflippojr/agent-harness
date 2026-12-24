"""Skills package presence, settings, tool isolation and review lifecycle."""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from harness import cli, local_owner
from harness.api import create_app
from harness.manager import Manager
from harness_modules.skills.settings import check_skills
from test_daemon import make_cfg
from test_modules import route_paths
from waits import scaled


def make(tmp_path, enabled=True):
    cfg = make_cfg(tmp_path)
    cfg.skills.enabled = enabled
    cfg.skills.local_review = False
    cfg.memory_library.enabled = False
    cfg.remote_control.enabled = False
    cfg.runners = {}
    cfg.notify.enabled = False
    cfg.gpu_guard.enabled = False
    return Manager(cfg)


def test_registration_and_eligibility(tmp_path):
    m = make(tmp_path)
    rt = m.modules.get("skills")
    assert rt.service is m.skills
    gate, kit = next((g, k) for g, k in m.modules.toolkits() if k is m.skills)
    session = {"id": "s", "owner_id": "owner", "app_id": "", "job_id": ""}
    assert gate.eligible(kit, session) and not gate.mcp
    for key, value in (("app_id", "app"), ("job_id", "job"), ("owner_id", "member"), ("kind", "chat")):
        assert not gate.eligible(kit, {**session, key: value})
    paths = route_paths(create_app(m))
    assert {"/skills", "/skills/{slug}/projects"} <= paths
    with TestClient(create_app(m)) as client:
        assert client.get("/api/admin/v1/skills").status_code == 200
    assert any(row[0] == "skills install" for row in cli.admin_commands())
    assert check_skills(m.cfg) == []


def test_review_lifecycle_and_gpu_idle(tmp_path):
    m = make(tmp_path)
    rt = m.modules.get("skills")
    assert rt.idle()
    m.scheduler.paused = True
    assert not rt.idle()
    m.scheduler.paused = False
    m.runner.generating.add("s")
    assert not rt.idle()
    m.runner.generating.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m.modules, "busy", lambda: True)
        assert not rt.idle()
    m.guard = SimpleNamespace(active=True, manual=False)
    assert not rt.idle()
    m.guard = None
    rt.service = Mock(reviewer=Mock(stop=AsyncMock()))
    rt.start()
    rt.service.reconcile.assert_called_once()
    rt.service.reviewer.start.assert_called_once()
    asyncio.run(rt.stop())
    rt.service.reviewer.stop.assert_awaited_once()
    rt.service.reviewer = None
    rt.start()
    asyncio.run(rt.stop())


@pytest.mark.parametrize("with_key", [False, True])
def test_hosted_review_uses_config_and_temp_key(tmp_path, monkeypatch, with_key):
    m = make(tmp_path)
    m.cfg.skills.reviewer_base_url = "https://review.invalid/"
    m.cfg.skills.reviewer_model = "reviewer"
    if with_key:
        key = tmp_path / "key"
        key.write_text("test-key\n", encoding="utf-8")
        m.cfg.skills.reviewer_api_key_file = str(key)
    async def post(client, url, **kwargs):
        assert url == "https://review.invalid/v1/chat/completions"
        assert kwargs["json"]["model"] == "reviewer"
        assert kwargs["headers"] == ({"Authorization": "Bearer test-key"} if with_key else {})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert asyncio.run(m.modules.get("skills").hosted_review([])).content == "ok"


def test_owner_proposal_lifecycle_on_admin_api(tmp_path):
    from test_skills import EXAMPLES, SKILL_MD
    from harness_modules.skills.service import in_process_sandbox
    m = make(tmp_path)
    store = m.skills
    store._run_sandbox = in_process_sandbox
    session = {"id": "s", "owner_id": "owner", "app_id": "", "job_id": ""}
    import json
    asyncio.run(store.propose_from_tool({"slug": "commit-style", "title": "Commit style",
        "purpose": "Keep git commit messages conventional and short.",
        "skill_md": SKILL_MD, "examples": json.dumps(EXAMPLES)}, session))
    row = store.db.list_skill_proposals()[0]
    base = "/api/admin/v1/skills"
    proposal = base + "/proposals/" + row["id"]
    with TestClient(create_app(m)) as client:
        assert client.get(proposal).status_code == 200
        assert client.post(proposal + "/review").status_code == 400
        assert client.post(proposal + "/reject", json={"reason": "revise"}).status_code == 200
        assert client.post(proposal + "/reopen").status_code == 200
        assert client.post(proposal + "/install", json={"content_hash": row["content_hash"]}).status_code == 200
        slug = base + "/commit-style"
        assert client.post(slug + "/enable").status_code == 200
        assert client.put(slug + "/projects", json={"projects": ["scratch"]}).status_code == 200
        assert client.get(base + "/enabled").json()[0]["slug"] == "commit-style"
        assert client.get(slug + "/export").status_code == 200
        assert client.post(slug + "/rollback").status_code == 409
        assert client.post(slug + "/disable").status_code == 200
        assert client.post(slug + "/uninstall").status_code == 200
        assert client.delete(proposal).status_code == 409
        asyncio.run(store.propose_from_tool({"slug": "another-style", "title": "Another style",
            "purpose": "Keep messages concise.", "skill_md": SKILL_MD,
            "examples": json.dumps(EXAMPLES)}, session))
        draft = next(p for p in store.db.list_skill_proposals() if p["slug"] == "another-style")
        draft_url = base + "/proposals/" + draft["id"]
        assert client.delete(draft_url).status_code == 204
        assert client.get(draft_url).status_code == 404


@pytest.mark.parametrize("result,code", [
    ((1, "", "failure"), "sandbox"),
    ((1, "not json", ""), "sandbox"),
    ((0, "[]", ""), "sandbox"),
    (FileNotFoundError("docker"), "sandbox-unavailable"),
    (RuntimeError("failed"), "sandbox"),
    ((0, '{"ok": true}', ""), None),
])
def test_sandbox_validator_failure_is_closed(tmp_path, monkeypatch, result, code):
    from harness_modules.skills import service
    m = make(tmp_path)
    def run(argv):
        assert argv[-2].endswith("validate.py")
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(service, "_run_docker_sync", run)
    checked = m.skills._docker_validate(tmp_path)
    if code is None:
        assert checked == {"ok": True}
    else:
        assert checked["ok"] is False
        assert checked["findings"][0]["code"] == code


def test_sandbox_validation_succeeds_at_an_install_path_with_longer_component(tmp_path, monkeypatch):
    from harness_modules.skills import service
    m = make(tmp_path / "data")
    install = tmp_path / "orca" / "workspaces" / "agent-harness"
    proposal = install / "proposal"
    proposal.mkdir(parents=True)
    monkeypatch.setattr(service, "__file__", str(install / "service.py"))
    argvs = []
    def run(argv):
        argvs.append(argv)
        return 0, '{"ok": true}', ""
    monkeypatch.setattr(service, "_run_docker_sync", run)
    assert m.skills._docker_validate(proposal) == {"ok": True}
    assert any(f"source={proposal.resolve()}," in a for a in argvs[0])
    assert any(f"source={(install / 'skill_validate.py').resolve()}," in a for a in argvs[0])


@pytest.mark.parametrize("change,code", [
    ({"files": []}, "skill-md"),
    ({"files": ["invalid"]}, "files"),
    ({"files": {"SKILL.md": 3}}, "skill-md"),
    ({"slug": "x"}, "slug"),
    ({"title": ""}, "title"),
    ({"purpose": ""}, "purpose"),
    ({"activation_suggestion": "x" * 10000}, "activation"),
    ({"examples": [None, None, None]}, "examples"),
    ({"examples": [{"prompt": "", "expected": ""}] * 3}, "examples"),
    ({"examples": [{"prompt": "x" * 10000, "expected": "x"}] * 3}, "examples"),
])
def test_validator_rejects_malformed_instruction_bundle(change, code):
    from test_skills import bundle
    from harness_modules.skills.skill_validate import validate_bundle
    candidate = bundle()
    candidate.update(change)
    result = validate_bundle(candidate)
    assert not result["ok"] and code in result["codes"]


def test_validator_rejects_corrupt_sidecars_and_binary_files(tmp_path):
    from harness_modules.skills.skill_validate import validate_dir, main
    (tmp_path / "SKILL.md").write_bytes(b"\xff")
    (tmp_path / "manifest.json").write_text("not JSON", encoding="utf-8")
    (tmp_path / "script.py").write_text("print('untrusted')", encoding="utf-8")
    result = validate_dir(tmp_path)
    assert {"not-utf8", "manifest", "forbidden-type"} <= set(result["codes"])
    assert main([str(tmp_path)]) == 2


def propose(store, change: str = "") -> dict:
    """Stage a validated proposal for commit-style, with `change` added to its text."""
    from test_skills import EXAMPLES, SKILL_MD
    asyncio.run(store.propose_from_tool(
        {"slug": "commit-style", "title": "Commit style", "purpose": "Keep git commit messages conventional and short.",
         "skill_md": SKILL_MD + change, "examples": json.dumps(EXAMPLES)},
        {"id": "s", "owner_id": "owner", "app_id": "", "job_id": ""}))
    return next(p for p in store.db.list_skill_proposals() if p["status"] == "validated")


def skills_store(tmp_path):
    from harness_modules.skills.service import in_process_sandbox
    m = make(tmp_path)
    m.skills._run_sandbox = in_process_sandbox
    return m, m.skills


class HeldDocker:
    """Stands in for the validator's `docker run`: holds its caller's thread until the test lets it go."""

    def __init__(self, monkeypatch, store, answer: str = '{"ok": true}'):
        from harness_modules.skills import service
        self.entered, self.release = threading.Event(), threading.Event()
        self.answer, self.released = answer, []  # False: nothing else ran while the container did
        store._run_sandbox = store._docker_validate
        monkeypatch.setattr(service, "_run_docker_sync", self)

    def __call__(self, argv):
        self.entered.set()
        self.released.append(self.release.wait(scaled(5)))
        return 0, self.answer, ""


async def install_at_once(m, row: dict, held: HeldDocker, requests: int = 1) -> list[httpx.Response]:
    """Send the install requests together and release the container only once it runs."""
    app = create_app(m)
    app.state.manager = m
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://127.0.0.1:{m.cfg.port}",
                                 headers={local_owner.HEADER: m.local_owner_token}) as client:
        asking = [asyncio.create_task(client.post(f"/skills/proposals/{row['id']}/install",
                                                  json={"content_hash": row["content_hash"]}))
                  for _ in range(requests)]
        async with asyncio.timeout(scaled(10)):
            while not held.entered.is_set():
                await asyncio.sleep(0.01)
        held.release.set()  # this coroutine runs while the container does
        return await asyncio.gather(*asking)


def test_an_install_leaves_the_event_loop_free(tmp_path, monkeypatch):
    """#1177: the validation container can run for 60 s."""
    m, store = skills_store(tmp_path)
    row = propose(store)
    held = HeldDocker(monkeypatch, store)
    [answer] = asyncio.run(install_at_once(m, row, held))
    assert answer.status_code == 200, answer.text
    assert answer.json()["slug"] == "commit-style"
    assert held.released == [True]


def test_two_installs_at_once_give_one_install_and_the_same_answer(tmp_path, monkeypatch):
    m, store = skills_store(tmp_path)
    row = propose(store)
    held = HeldDocker(monkeypatch, store)
    first, second = asyncio.run(install_at_once(m, row, held, requests=2))
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json() == second.json()
    assert [v["version"] for v in store.db.list_skill_versions("commit-style")] == [1]
    assert len(held.released) == 2  # the second validates again, as it does today


def test_a_refused_install_keeps_its_answer(tmp_path, monkeypatch):
    m, store = skills_store(tmp_path)
    row = propose(store)
    held = HeldDocker(monkeypatch, store, answer='{"ok": false, "codes": ["network"]}')
    [answer] = asyncio.run(install_at_once(m, row, held))
    assert answer.status_code == 409
    assert answer.json()["detail"] == "sandbox validation failed (network); nothing was installed"
    assert store.db.list_skill_installed() == []


class InstallMeanwhile:
    """Starts an install in another thread and gives it a moment to commit. It must wait for the open change."""

    def __init__(self, store, row: dict):
        self.thread = threading.Thread(target=store.install, args=(row["id"], row["content_hash"]))

    def __call__(self) -> None:
        if self.thread.ident is None:
            self.thread.start()
            self.thread.join(0.5)


@pytest.mark.parametrize("change", ["enable", "rollback"])
def test_a_change_does_not_undo_an_install_that_commits_meanwhile(tmp_path, monkeypatch, change):
    """An install runs in its own thread, so it can commit while the owner changes the same skill."""
    _, store = skills_store(tmp_path)
    for text in ("", "\nPrefer `fix:` for bugs.\n"):
        row = propose(store, text)
        store.install(row["id"], row["content_hash"])
    meanwhile = InstallMeanwhile(store, propose(store, "\nPrefer `docs:` for docs.\n"))
    read = type(store.db).skill_installed

    def read_then_install(db, slug):
        found = read(db, slug)
        meanwhile()
        return found
    monkeypatch.setattr(type(store.db), "skill_installed", read_then_install)
    if change == "enable":
        store.set_enabled("commit-style", True)
    else:
        store.rollback("commit-style")
    meanwhile.thread.join(scaled(5))
    assert store.db.skill_installed("commit-style")["current_version"] == 3


def test_an_uninstall_does_not_remove_the_files_of_an_install_that_follows(tmp_path, monkeypatch):
    from harness_modules.skills import service
    _, store = skills_store(tmp_path)
    row = propose(store)
    store.install(row["id"], row["content_hash"])
    meanwhile = InstallMeanwhile(store, row)
    remove = service.shutil.rmtree

    def install_then_remove(path, *args, **kwargs):
        if path == store.installed_dir / "commit-style":
            meanwhile()
        remove(path, *args, **kwargs)
    monkeypatch.setattr(service.shutil, "rmtree", install_then_remove)
    store.uninstall("commit-style")
    meanwhile.thread.join(scaled(5))
    assert store.db.skill_installed("commit-style")["current_version"] == 1
    assert (store.installed_dir / "commit-style" / "v1" / "SKILL.md").is_file()
