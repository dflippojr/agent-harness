"""Issue #1177: the quality-fast LoRA is hashed in a worker thread, once, before a job is queued or run."""

from __future__ import annotations

import asyncio
import threading

import httpx
import pytest

from harness import local_owner
from harness.api import create_app
from harness.fileops import ToolError
from harness_modules.images import service
from harness_modules.images.store import ImageStore

from test_phase6 import image_manager
from waits import scaled


class HeldHash:
    """Stands in for the hash of the LoRA: holds its caller's thread until the test lets it go."""

    def __init__(self, monkeypatch, error: str = "", hold: bool = True):
        self.entered, self.release = threading.Event(), threading.Event()
        self.error, self.calls = error, 0
        self.released: list[bool] = []  # False: nothing else ran while the hash was held
        if not hold:
            self.release.set()
        monkeypatch.setattr(service, "verify_lightning_candidates", self)

    def __call__(self, cfg) -> str:
        self.calls += 1
        self.entered.set()
        self.released.append(self.release.wait(scaled(5)))
        return self.error

    async def wait_entered(self) -> None:
        async with asyncio.timeout(scaled(10)):
            while not self.entered.is_set():
                await asyncio.sleep(0.01)


@pytest.fixture
def lora_present(monkeypatch):
    """The LoRA is on disk with the right size. Only its hash is unknown."""
    status = service.lightning_lora_status
    monkeypatch.setattr(service, "lightning_lora_status",
                        lambda cfg: {**status(cfg), "available": True, "reason": "ok", "setup": ""})


def api(m) -> httpx.AsyncClient:
    app = create_app(m)
    app.state.manager = m
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://127.0.0.1:{m.cfg.port}",
                             headers={local_owner.HEADER: m.local_owner_token})


async def app_headers(client) -> dict:
    key = (await client.post("/keys", json={"name": "imager", "kind": "app", "scopes": ["images"]})).json()
    return {"Authorization": f"Bearer {key['key']}"}


async def ask(m, client, way: str, tmp_path) -> str:
    """Ask for a quality-fast image by one of the three ways in; returns "" or the refusal."""
    body = {"prompt": "a poster", "model": "quality-fast"}
    if way == "tool":
        try:
            await m.images.call("generate_image", {**body, "filename": "poster"}, workspace_root=tmp_path)
        except ToolError as e:
            return str(e)
        return ""
    path, headers = ("/images", {}) if way == "owner" else ("/api/v1/images", await app_headers(client))
    answer = await client.post(path, json=body, headers=headers)
    assert answer.status_code in (201, 400), answer.text
    return "" if answer.status_code == 201 else answer.json()["detail"]


WAYS = ["owner", "app", "tool"]


@pytest.mark.parametrize("way", WAYS)
def test_submitting_hashes_the_lora_off_the_event_loop(tmp_path, monkeypatch, lora_present, way):
    async def body():
        m, _, _ = image_manager(tmp_path)
        await m.start(maintenance=False)
        held = HeldHash(monkeypatch)
        async with api(m) as client:
            asking = asyncio.create_task(ask(m, client, way, tmp_path))
            await held.wait_entered()
            assert ImageStore(m.db).list_images() == []  # nothing is queued before the check has passed
            held.release.set()  # this coroutine runs while the hash is held
            assert await asking == ""
        job = await m.images.wait(ImageStore(m.db).list_images()[0]["id"])
        assert (job["status"], job["model"]) == ("done", "quality-fast")
        assert held.released == [True]  # and the job itself used the remembered result
        await m.stop()
    asyncio.run(body())


def recovered_job(m) -> dict:
    """A quality-fast job queued before a daemon restart: this process has not checked the LoRA."""
    m.images._lora_hash_ok = True
    job = m.images.submit("a poster", model="quality-fast")
    m.images._lora_hash_ok = None
    return job


def test_running_a_job_hashes_the_lora_off_the_event_loop(tmp_path, monkeypatch, lora_present):
    async def body():
        m, _, _ = image_manager(tmp_path)
        job = recovered_job(m)
        held = HeldHash(monkeypatch)
        await m.start(maintenance=False)
        await held.wait_entered()
        assert m.images.active_job == job["id"]
        held.release.set()
        assert (await m.images.wait(job["id"]))["status"] == "done"
        assert held.released == [True]
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("way", WAYS)
def test_a_bad_lora_is_refused_on_submit(tmp_path, monkeypatch, lora_present, way):
    async def body():
        m, _, _ = image_manager(tmp_path)
        held = HeldHash(monkeypatch, error="quality-fast LoRA SHA-256 is wrong", hold=False)
        async with api(m) as client:
            assert await ask(m, client, way, tmp_path) == "quality-fast LoRA SHA-256 is wrong"
            assert await ask(m, client, way, tmp_path) == "quality-fast LoRA SHA-256 is wrong"
        assert held.calls == 2  # only a passed check is remembered
        assert ImageStore(m.db).list_images() == []
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("way", WAYS)
def test_a_missing_lora_is_refused_on_submit_without_a_hash(tmp_path, monkeypatch, way):
    async def body():
        m, _, _ = image_manager(tmp_path)
        held = HeldHash(monkeypatch, hold=False)
        async with api(m) as client:
            assert await ask(m, client, way, tmp_path) == service.lightning_lora_setup(m.images.cfg)
        assert held.calls == 0
        assert ImageStore(m.db).list_images() == []
        await m.stop()
    asyncio.run(body())


def test_a_bad_or_missing_lora_fails_a_job_at_run_time(tmp_path, monkeypatch):
    async def body(root, present: bool) -> tuple[str, str, str]:
        m, _, state = image_manager(root)
        with monkeypatch.context() as patch:
            patch.setattr(service, "lightning_lora_status", lambda cfg: {"available": True, "setup": ""})
            job = recovered_job(m)
            if present:
                HeldHash(patch, error="quality-fast LoRA SHA-256 is wrong", hold=False)
            else:
                patch.setattr(service, "lightning_lora_status",
                              lambda cfg: {"available": False, "setup": service.lightning_lora_setup(cfg)})
            await m.start(maintenance=False)
            ended = await m.images.wait(job["id"])
            assert state["graphs"] == []
            await m.stop()
        return ended["status"], ended["error"], service.lightning_lora_setup(m.images.cfg)

    status, error, _ = asyncio.run(body(tmp_path / "bad", True))
    assert (status, error) == ("failed", "quality-fast LoRA SHA-256 is wrong")
    status, error, setup = asyncio.run(body(tmp_path / "missing", False))
    assert (status, error) == ("failed", setup)


def test_two_jobs_submitted_at_once_hash_the_lora_once(tmp_path, monkeypatch, lora_present):
    async def body():
        m, _, _ = image_manager(tmp_path)
        held = HeldHash(monkeypatch)
        asking = [asyncio.create_task(m.images.prepare_submit("a poster", "quality-fast")) for _ in range(3)]
        await held.wait_entered()
        await asyncio.sleep(0)
        asking[0].cancel()  # the others keep their answer when the one that began the hash goes away
        await asyncio.gather(asking[0], return_exceptions=True)
        assert asking[0].cancelled()
        held.release.set()
        await asyncio.gather(*asking[1:])
        await m.images.prepare_submit("a later poster", "quality-fast")
        assert held.calls == 1
        await m.stop()
    asyncio.run(body())


def test_an_invalid_request_is_refused_before_the_hash(tmp_path, monkeypatch, lora_present):
    m, _, _ = image_manager(tmp_path)
    held = HeldHash(monkeypatch, hold=False)
    for prompt, model, message in ((" ", "quality-fast", "prompt is empty"), ("a poster", "nope", "model must be one of")):
        with pytest.raises(ToolError, match=message):
            asyncio.run(m.images.prepare_submit(prompt, model))
    assert held.calls == 0
