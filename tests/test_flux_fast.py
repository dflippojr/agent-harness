"""Issue #92: optional flux-fast mode. No GPU, no multi-GB downloads — tiny fixtures only."""

from __future__ import annotations

from harness_modules.images.store import ImageStore

import asyncio
import hashlib
import json
import os
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from harness.config import ImagesConfig
from harness.fileops import ToolError
from harness_modules.images.service import workflow
from harness_modules.images import models as images_models_mod
from harness_modules.images.models import (
    RESERVE_BYTES, doctor_warning, download_file, exclusively_owned_by_flux_fast, file_state,
    install_flux_fast, inspect_flux_fast, load_manifest, pin_registry, preflight_graphs,
    promote_comfyui, redact_url, remove_flux_fast, rollback_comfyui, stage_comfyui, validate_comfyui,
)

from test_phase6 import PNG, image_manager, wait_for
from waits import scaled


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tiny_manifest(url_base: str, payloads: dict[str, bytes]) -> dict:
    manifest = load_manifest()
    for key, asset in manifest["assets"].items():
        body = payloads[key]
        asset["bytes"] = len(body)
        asset["sha256"] = _sha(body)
        asset["url"] = f"{url_base}/{key}"
    return manifest


def plant_comfy(root: Path, nodes=None, clip_type: str = "flux2") -> None:
    (root / "python_embeded").mkdir(parents=True, exist_ok=True)
    (root / "python_embeded" / "python.exe").write_bytes(b"")
    cu = root / "ComfyUI"
    cu.mkdir(parents=True, exist_ok=True)
    (cu / "main.py").write_text("# fixture\n", encoding="utf-8")
    names = nodes if nodes is not None else load_manifest()["required_nodes"]
    body = "\n".join(f"class {name}:\n    pass\n" for name in names)
    if clip_type:
        body += f'\nTYPES = ["{clip_type}"]\n'
    (cu / "nodes_flux2.py").write_text(body, encoding="utf-8")


def plant_asset(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def object_info_for(nodes=None) -> dict:
    names = list(nodes if nodes is not None else load_manifest()["required_nodes"])
    info = {name: {} for name in names}
    info["CLIPLoader"] = {"input": {"required": {"type": [["flux2", "lumina2"]]}}}
    return info


class FixtureHandler(BaseHTTPRequestHandler):
    payloads: dict[str, bytes] = {}
    hits: list = []

    def log_message(self, fmt, *args):  # noqa: A003
        return

    def do_GET(self):
        self.hits.append((self.path, self.headers.get("Range"), self.headers.get("Authorization")))
        name = self.path.lstrip("/")
        body = self.payloads.get(name)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        start, end = 0, len(body)
        status = 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng.split("=", 1)[1]
            a, _, b = spec.partition("-")
            start = int(a or 0)
            end = int(b) + 1 if b else len(body)
            if start >= len(body):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(body)}")
                self.end_headers()
                return
            status = 206
        chunk = body[start:end]
        self.send_response(status)
        self.send_header("Content-Length", str(len(chunk)))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{start + len(chunk) - 1}/{len(body)}")
        self.end_headers()
        self.wfile.write(chunk)


def start_fixture(payloads: dict[str, bytes]):
    FixtureHandler.payloads = payloads
    FixtureHandler.hits = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    FixtureHandler.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "https://huggingface.co"
    return server, url


@pytest.fixture(autouse=True)
def route_download_fixture(monkeypatch):
    """Route allowed-origin downloads to the real local HTTP fixture after validation."""
    original = httpx.HTTPTransport.handle_request

    def handle(transport, request):
        if request.url.host == "huggingface.co" and request.url.path.lstrip("/") in FixtureHandler.payloads:
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=FixtureHandler.port)
        return original(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)


def stop_fixture(server):
    server.shutdown()
    server.server_close()


def cfg_for(tmp_path: Path, **extra) -> ImagesConfig:
    return ImagesConfig(enabled=True, work_dir=str(tmp_path / "img"),
                        comfy_dir=str(tmp_path / "comfy"), models_dir=str(tmp_path / "models"), **extra)


# --- graph ---

def test_flux_fast_graph_is_four_step_distilled():
    graph = workflow("flux-fast", "a red cube", 1024, 1024, 42, "harness/abc",
                     encoder_name="qwen_3_4b_flux2.safetensors")
    assert graph["9"]["inputs"]["filename_prefix"] == "harness/abc"
    assert graph["62"]["class_type"] == "Flux2Scheduler"
    assert graph["62"]["inputs"]["steps"] == 4
    assert graph["62"]["inputs"]["width"] == 1024
    assert graph["62"]["inputs"]["height"] == 1024
    assert graph["61"]["inputs"]["sampler_name"] == "euler"
    assert graph["63"]["inputs"]["cfg"] == 1.0
    assert graph["69"]["inputs"]["noise_seed"] == 42
    assert graph["70"]["inputs"]["unet_name"] == "flux-2-klein-4b-fp8.safetensors"
    assert graph["71"]["inputs"]["clip_name"] == "qwen_3_4b_flux2.safetensors"
    assert graph["71"]["inputs"]["type"] == "flux2"
    assert graph["72"]["inputs"]["vae_name"] == "flux2-vae.safetensors"
    assert graph["76"]["class_type"] == "ConditioningZeroOut"
    assert graph["66"]["class_type"] == "EmptyFlux2LatentImage"
    assert "KSampler" not in {n["class_type"] for n in graph.values()}
    fast = workflow("fast", "x", 1024, 1024, 1, "p")
    assert next(n["inputs"]["steps"] for n in fast.values() if n["class_type"] == "KSampler") == 8


def test_flux_fast_graph_keeps_existing_fast_and_quality_shapes():
    fast = workflow("fast", "x", 1344, 768, 7, "p")
    quality = workflow("quality", "x", 1328, 1328, 7, "p")
    assert fast["3"]["inputs"]["sampler_name"] == "res_multistep"
    assert quality["230"]["inputs"]["steps"] == 50
    with pytest.raises(ToolError, match="model must be"):
        workflow("flux", "x", 1024, 1024, 1, "p")


# --- capability ---

def test_capability_missing_corrupt_shared_and_missing_nodes(tmp_path):
    cfg = cfg_for(tmp_path)
    payloads = {"checkpoint": b"ckpt", "vae": b"vae-bytes", "encoder": b"enc-shared"}
    manifest = tiny_manifest("http://unused", payloads)
    plant_comfy(Path(cfg.comfy_dir))
    missing = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
    assert missing["available"] is False
    assert "missing" in missing["unavailable_reason"]
    assert "install flux-fast" in missing["remediation"]
    assert doctor_warning(missing)

    root = Path(cfg.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", b"not-the-encoder")
    corrupt = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
    assert corrupt["available"] is False
    assert corrupt["encoder_plan"] == "install-alt"
    assert not corrupt["encoder_shared"]
    assert "qwen_3_4b_flux2.safetensors" in corrupt["unavailable_reason"]

    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
    shared = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
    assert shared["available"]
    assert shared["encoder_shared"]
    assert shared["encoder_name"] == "qwen_3_4b.safetensors"

    nodes = [n for n in load_manifest()["required_nodes"] if n != "Flux2Scheduler"]
    plant_comfy(Path(cfg.comfy_dir), nodes=nodes)
    missing_node = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for(nodes))
    assert missing_node["available"] is False
    assert "Flux2Scheduler" in missing_node["unavailable_reason"]
    ready = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
    assert ready["available"]
    assert doctor_warning(ready) is None


def _count_sha256(monkeypatch):
    calls = {"n": 0}
    real = images_models_mod.sha256_file

    def counting(path, expected=None):
        calls["n"] += 1
        return real(path, expected)

    monkeypatch.setattr(images_models_mod, "sha256_file", counting)
    return calls


def test_file_state_caches_hash_and_invalidates_on_change(tmp_path, monkeypatch):
    images_models_mod.clear_file_state_cache()
    calls = _count_sha256(monkeypatch)
    path = tmp_path / "asset.bin"
    body = b"hello-asset"
    path.write_bytes(body)
    digest = _sha(body)
    assert file_state(path, digest, len(body)) == "ok"
    assert calls["n"] == 1
    assert file_state(path, digest, len(body)) == "ok"
    assert calls["n"] == 1
    assert file_state(path, digest, len(body) + 1) == "corrupt"
    assert calls["n"] == 1
    path.write_bytes(b"HELLO-ASSET")
    os.utime(path, ns=(time.time_ns(), time.time_ns()))
    assert file_state(path, digest, len(body)) == "corrupt"
    assert calls["n"] == 2
    path.unlink()
    assert file_state(path, digest, len(body)) == "missing"
    assert calls["n"] == 2
    path.write_bytes(body)
    os.utime(path, ns=(time.time_ns(), time.time_ns()))
    assert file_state(path, digest, len(body), hash_if_needed=False) == "verifying"
    assert calls["n"] == 2


def test_repeated_inspect_and_status_do_not_rehash_unchanged_files(tmp_path, monkeypatch):
    images_models_mod.clear_file_state_cache()
    calls = _count_sha256(monkeypatch)
    cfg = cfg_for(tmp_path)
    payloads = {"checkpoint": b"ckpt-data", "vae": b"vae-bytes", "encoder": b"enc-shared"}
    manifest = tiny_manifest("http://unused", payloads)
    plant_comfy(Path(cfg.comfy_dir))
    root = Path(cfg.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
    first = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
    assert first["available"]
    hashed = calls["n"]
    assert hashed >= 1
    for _ in range(5):
        again = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
        assert again["available"]
    assert calls["n"] == hashed

    from test_phase6 import image_manager
    m, _, _ = image_manager(tmp_path / "svc")
    m.cfg.images.models_dir = str(root)
    m.cfg.images.comfy_dir = str(cfg.comfy_dir)
    m.images.cfg.models_dir = str(root)
    m.images.cfg.comfy_dir = str(cfg.comfy_dir)
    m.images.flux_manifest = manifest
    m.images.object_info = object_info_for()
    before_status = calls["n"]
    for _ in range(8):
        listing = m.images.status()
        flux = listing["modes"]["flux-fast"]
        assert flux["available"] is True
    assert calls["n"] == before_status

    ckpt = root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors"
    ckpt.write_bytes(b"XXXX-data")
    os.utime(ckpt, ns=(time.time_ns(), time.time_ns()))
    broken = inspect_flux_fast(cfg, manifest=manifest, object_info=object_info_for())
    assert broken["available"] is False
    assert "corrupt" in broken["unavailable_reason"]
    assert calls["n"] > hashed
    listing = m.images.status()
    flux = listing["modes"]["flux-fast"]
    assert flux["available"] is False


# --- install / remove ---

def test_install_hash_failure_space_shared_and_idempotent_remove(tmp_path):
    payloads = {"checkpoint": b"CKPT-DATA", "vae": b"VAE-DATA", "encoder": b"ENC-DATA"}
    server, url = start_fixture({**{k: v for k, v in payloads.items()}, "checkpoint": b"WRONG"})
    try:
        cfg = cfg_for(tmp_path)
        plant_comfy(Path(cfg.comfy_dir))
        manifest = tiny_manifest(url, payloads)
        with pytest.raises(RuntimeError, match="SHA-256|size"):
            install_flux_fast(cfg, manifest=manifest, free_bytes=lambda p: 10 * 1024 ** 3)
        dest = Path(cfg.models_dir) / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors"
        assert not dest.exists()
        assert not dest.with_name(dest.name + ".part").exists()
    finally:
        stop_fixture(server)

    server, url = start_fixture(payloads)
    try:
        cfg = cfg_for(tmp_path)
        plant_comfy(Path(cfg.comfy_dir))
        manifest = tiny_manifest(url, payloads)
        with pytest.raises(RuntimeError, match="refusing to download"):
            install_flux_fast(cfg, manifest=manifest, free_bytes=lambda p: 100)
        assert not any(Path(cfg.models_dir).rglob("*")) or not list(Path(cfg.models_dir).rglob("*.safetensors"))

        # shared encoder already present with the pinned hash: reuse, do not download encoder
        plant_asset(Path(cfg.models_dir) / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
        FixtureHandler.hits.clear()
        out = install_flux_fast(cfg, manifest=manifest, free_bytes=lambda p: 10 * 1024 ** 3)
        assert out["encoder_shared"] is True
        encoder_urls = [h for h in FixtureHandler.hits if h[0].rstrip("/").endswith("encoder")]
        assert encoder_urls == []
        again = install_flux_fast(cfg, manifest=manifest, free_bytes=lambda p: 10 * 1024 ** 3)
        assert all(f["action"] in ("skip", "reuse", "keep") for f in again["files"])

        first = remove_flux_fast(cfg, manifest=manifest)
        shared = Path(cfg.models_dir) / "text_encoders" / "qwen_3_4b.safetensors"
        assert shared.read_bytes() == payloads["encoder"]
        assert not (Path(cfg.models_dir) / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors").exists()
        second = remove_flux_fast(cfg, manifest=manifest)
        assert shared.exists()
        assert second["recovered_bytes"] == 0
        assert any("shared" in s["reason"] for s in first["skipped"])
    finally:
        stop_fixture(server)


def test_pin_registry_owns_shared_encoder_for_zimage_and_flux():
    manifest = load_manifest()
    pins = pin_registry(manifest)
    assert ("fast", "text_encoders", "qwen_3_4b.safetensors") in pins
    assert ("flux-fast", "text_encoders", "qwen_3_4b.safetensors") in pins
    assert ("flux-fast", "text_encoders", "qwen_3_4b_flux2.safetensors") in pins
    assert not exclusively_owned_by_flux_fast(manifest, "text_encoders", "qwen_3_4b.safetensors")
    assert exclusively_owned_by_flux_fast(manifest, "text_encoders", "qwen_3_4b_flux2.safetensors")
    assert exclusively_owned_by_flux_fast(manifest, "diffusion_models", "flux-2-klein-4b-fp8.safetensors")


@pytest.mark.parametrize("dest_present,part_present", [
    (False, True),
    (True, False),
    (False, False),
    (True, True),
])
def test_remove_flux_fast_never_deletes_shared_encoder_or_part(tmp_path, dest_present, part_present):
    """Z-Image may be mid-download as qwen_3_4b.safetensors.part; remove flux-fast must leave it."""
    payloads = {"checkpoint": b"CKPT-DATA", "vae": b"VAE-DATA", "encoder": b"ENC-DATA"}
    cfg = cfg_for(tmp_path)
    plant_comfy(Path(cfg.comfy_dir))
    manifest = tiny_manifest("http://unused", payloads)
    root = Path(cfg.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    dest = root / "text_encoders" / "qwen_3_4b.safetensors"
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest_present:
        dest.write_bytes(payloads["encoder"])
    if part_present:
        part.write_bytes(b"partial-encoder-bytes")
    out = remove_flux_fast(cfg, manifest=manifest)
    assert dest.exists() is dest_present
    if dest_present:
        assert dest.read_bytes() == payloads["encoder"]
    assert part.exists() is part_present
    if part_present:
        assert part.read_bytes() == b"partial-encoder-bytes"
    assert not (root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors").exists()
    assert not (root / "vae" / "flux2-vae.safetensors").exists()
    if dest_present or part_present:
        assert any("qwen_3_4b.safetensors" in s["path"] for s in out["skipped"])
    assert not any(Path(p).name.startswith("qwen_3_4b.safetensors") for p in out["removed"])


def test_remove_flux_fast_deletes_alt_encoder_part_but_not_shared_part(tmp_path):
    payloads = {"checkpoint": b"C", "vae": b"V", "encoder": b"E-PIN"}
    cfg = cfg_for(tmp_path)
    plant_comfy(Path(cfg.comfy_dir))
    manifest = tiny_manifest("http://unused", payloads)
    root = Path(cfg.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", b"z-image-original")
    shared_part = root / "text_encoders" / "qwen_3_4b.safetensors.part"
    alt = root / "text_encoders" / "qwen_3_4b_flux2.safetensors"
    alt_part = alt.with_name(alt.name + ".part")
    shared_part.parent.mkdir(parents=True, exist_ok=True)
    shared_part.write_bytes(b"z-image-resume")
    alt.write_bytes(payloads["encoder"])
    alt_part.write_bytes(b"flux-only-partial")
    out = remove_flux_fast(cfg, manifest=manifest)
    shared = root / "text_encoders" / "qwen_3_4b.safetensors"
    assert shared.read_bytes() == b"z-image-original"
    assert shared_part.read_bytes() == b"z-image-resume"
    assert not alt.exists()
    assert not alt_part.exists()
    assert any(str(shared_part) == s["path"] or s["path"].endswith("qwen_3_4b.safetensors.part")
               for s in out["skipped"])


def test_install_alt_encoder_when_shared_hash_differs(tmp_path):
    payloads = {"checkpoint": b"C", "vae": b"V", "encoder": b"E-PIN"}
    server, url = start_fixture(payloads)
    try:
        cfg = cfg_for(tmp_path)
        plant_comfy(Path(cfg.comfy_dir))
        plant_asset(Path(cfg.models_dir) / "text_encoders" / "qwen_3_4b.safetensors", b"z-image-original")
        manifest = tiny_manifest(url, payloads)
        out = install_flux_fast(cfg, manifest=manifest, free_bytes=lambda p: 10 * 1024 ** 3)
        assert out["encoder_shared"] is False
        shared = Path(cfg.models_dir) / "text_encoders" / "qwen_3_4b.safetensors"
        alt = Path(cfg.models_dir) / "text_encoders" / "qwen_3_4b_flux2.safetensors"
        assert shared.read_bytes() == b"z-image-original"
        assert alt.read_bytes() == b"E-PIN"
        remove_flux_fast(cfg, manifest=manifest)
        assert shared.read_bytes() == b"z-image-original"
        assert not alt.exists()
    finally:
        stop_fixture(server)


def test_download_file_promotes_complete_part_without_reget(tmp_path):
    """A .part already at the pinned size must not send Range: bytes={size}- (HTTP 416)."""
    body = b"complete-encoder-bytes"
    dest = tmp_path / "qwen_3_4b_flux2.safetensors"
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(body)
    hits = []

    def handler(request: httpx.Request):
        hits.append(request.headers.get("range") or request.headers.get("Range"))
        return httpx.Response(416, content=b"",
                              headers={"Content-Range": f"bytes */{len(body)}"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = download_file("https://huggingface.co/encoder", dest, _sha(body), len(body), client=client)
    assert dest.read_bytes() == body
    assert not part.exists()
    assert out["bytes"] == len(body)
    assert hits == []


def test_download_file_416_on_complete_part_still_promotes(tmp_path, monkeypatch):
    """Defense: if a GET already went out, HTTP 416 must not delete a complete .part."""
    body = b"already-finished-stream"
    dest = tmp_path / "unet.safetensors"
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(body)
    remaining = {"n": 2}
    real = Path.stat

    def short_then_real(self, *args, **kwargs):
        info = real(self, *args, **kwargs)
        if self == part and remaining["n"] > 0:
            remaining["n"] -= 1
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink,
                                   info.st_uid, info.st_gid, 1, int(info.st_atime),
                                   int(info.st_mtime), int(info.st_ctime)))
        return info

    monkeypatch.setattr(Path, "stat", short_then_real)

    def handler(request: httpx.Request):
        assert (request.headers.get("range") or request.headers.get("Range")) == "bytes=1-"
        return httpx.Response(416, content=b"",
                              headers={"Content-Range": f"bytes */{len(body)}"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = download_file("https://huggingface.co/unet", dest, _sha(body), len(body), client=client)
    assert dest.read_bytes() == body
    assert not part.exists()
    assert out["bytes"] == len(body)


def test_download_file_resumes_short_part_with_206(tmp_path):
    body = b"hello-world-payload"
    dest = tmp_path / "vae.safetensors"
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(body[:5])

    def handler(request: httpx.Request):
        rng = request.headers.get("range") or request.headers.get("Range")
        assert rng == "bytes=5-"
        return httpx.Response(206, content=body[5:],
                              headers={"Content-Range": f"bytes 5-{len(body) - 1}/{len(body)}"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    download_file("https://huggingface.co/vae", dest, _sha(body), len(body), client=client)
    assert dest.read_bytes() == body
    assert not part.exists()


def test_install_promotes_leftover_complete_parts(tmp_path):
    payloads = {"checkpoint": b"CKPT-DATA", "vae": b"VAE-DATA", "encoder": b"ENC-DATA"}
    server, url = start_fixture(payloads)
    try:
        cfg = cfg_for(tmp_path)
        plant_comfy(Path(cfg.comfy_dir))
        manifest = tiny_manifest(url, payloads)
        root = Path(cfg.models_dir)
        for key, asset in manifest["assets"].items():
            dest = root / asset["subdir"] / asset["filename"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.with_name(dest.name + ".part").write_bytes(payloads[key])
        FixtureHandler.hits.clear()
        out = install_flux_fast(cfg, manifest=manifest, free_bytes=lambda p: 10 * 1024 ** 3)
        assert all(f["action"] == "installed" for f in out["files"])
        for key, asset in manifest["assets"].items():
            dest = root / asset["subdir"] / asset["filename"]
            assert dest.read_bytes() == payloads[key]
            assert not dest.with_name(dest.name + ".part").exists()
        assert FixtureHandler.hits == []
    finally:
        stop_fixture(server)


def test_redact_url_strips_query_and_fragment():
    assert redact_url("https://example/file?token=secret#x") == "https://example/file"
    assert "secret" not in redact_url("https://huggingface.co/x?authorization=Bearer+abc")


# --- HTTP / tool selection ---

def enable_flux(m, tmp_path, payloads, manifest):
    plant_comfy(Path(m.cfg.images.comfy_dir))
    root = Path(m.cfg.images.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
    m.images.flux_manifest = manifest
    m.images.object_info = object_info_for()
    inspect_flux_fast(m.images.cfg, manifest=manifest, object_info=object_info_for(), hash_if_needed=True)


def test_http_and_tool_select_flux_fast_without_fallback(tmp_path):
    from fastapi.testclient import TestClient
    from harness.api import create_app

    payloads = {"checkpoint": b"C", "vae": b"V", "encoder": b"E"}
    m, server, state = image_manager(tmp_path)
    m.cfg.images.models_dir = str(tmp_path / "models")
    m.cfg.images.comfy_dir = str(tmp_path / "comfy")
    m.images.cfg.models_dir = m.cfg.images.models_dir
    m.images.cfg.comfy_dir = m.cfg.images.comfy_dir
    manifest = tiny_manifest("http://unused", payloads)

    with TestClient(create_app(m)) as client:
        listing = client.get("/images").json()["status"]
        flux = listing["modes"]["flux-fast"]
        assert flux["available"] is False
        assert flux["label"].startswith("FLUX.2 klein 4B")
        assert client.post("/images", json={"prompt": "a cat", "model": "flux-fast"}).status_code == 400
        enable_flux(m, tmp_path, payloads, manifest)
        r = client.post("/images", json={"prompt": "a cat", "model": "flux-fast", "resolution": "high"})
        assert r.status_code == 400
        assert "does not support" in r.json()["detail"]
        job = client.post("/images", json={"prompt": "a cat", "model": "flux-fast"}).json()
        wait_for(lambda: client.get(f"/images/{job['id']}").json()["status"] == "done", timeout=scaled(5))
        done = client.get(f"/images/{job['id']}").json()
        assert done["status"] == "done"
        assert done["model"] == "flux-fast"
        assert done["provenance"]["steps"] == 4
        assert done["provenance"]["scheduler"] == "Flux2Scheduler"
        graph = state["graphs"][-1]
        assert graph["62"]["inputs"]["steps"] == 4
        assert graph["70"]["inputs"]["unet_name"] == "flux-2-klein-4b-fp8.safetensors"

    async def body():
        m2, _, state2 = image_manager(tmp_path / "b")
        m2.cfg.images.models_dir = str(tmp_path / "b" / "models")
        m2.cfg.images.comfy_dir = str(tmp_path / "b" / "comfy")
        m2.images.cfg.models_dir = m2.cfg.images.models_dir
        m2.images.cfg.comfy_dir = m2.cfg.images.comfy_dir
        enable_flux(m2, tmp_path / "b", payloads, manifest)
        await m2.start(maintenance=False)
        with pytest.raises(ToolError, match="does not support"):
            await m2.images.call("generate_image",
                                        {"prompt": "x", "filename": "a.png", "model": "flux-fast",
                                         "resolution": "high"},
                                        workspace_root=tmp_path / "b" / "ws")
        (tmp_path / "b" / "ws").mkdir()
        out = await m2.images.call("generate_image",
                                          {"prompt": "icon", "filename": "logo.png", "model": "flux-fast"},
                                          workspace_root=tmp_path / "b" / "ws")
        assert "flux-fast" in out
        assert state2["graphs"][-1]["62"]["inputs"]["steps"] == 4
        await m2.stop()
    asyncio.run(body())


def test_api_root_and_health_stay_responsive_during_cold_flux_hash(tmp_path, monkeypatch):
    """A cold SHA-256 of flux-fast assets must not run on GET /api/v1 or /health."""
    from fastapi.testclient import TestClient
    from harness.api import create_app

    images_models_mod.clear_file_state_cache()
    payloads = {"checkpoint": b"CKPT-DATA", "vae": b"VAE-DATA", "encoder": b"ENC-DATA"}
    m, _, _ = image_manager(tmp_path)
    m.cfg.images.models_dir = str(tmp_path / "models")
    m.cfg.images.comfy_dir = str(tmp_path / "comfy")
    m.images.cfg.models_dir = m.cfg.images.models_dir
    m.images.cfg.comfy_dir = m.cfg.images.comfy_dir
    manifest = tiny_manifest("http://unused", payloads)
    plant_comfy(Path(m.cfg.images.comfy_dir))
    root = Path(m.cfg.images.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
    m.images.flux_manifest = manifest
    m.images.object_info = object_info_for()

    real = images_models_mod.sha256_file
    hashing = threading.Event()
    release = threading.Event()

    def slow_hash(path, expected=None):
        hashing.set()
        # Held until the requests below finish; a hash that blocks the event
        # loop would stall them for the full 5 s and blow the bound.
        release.wait(scaled(5))
        return real(path, expected)

    monkeypatch.setattr(images_models_mod, "sha256_file", slow_hash)

    def hash_in_background():
        inspect_flux_fast(m.images.cfg, manifest=manifest, object_info=object_info_for(), hash_if_needed=True)

    thread = threading.Thread(target=hash_in_background, daemon=True)
    thread.start()
    assert hashing.wait(scaled(2))
    with TestClient(create_app(m)) as client:
        started = time.monotonic()
        health = client.get("/health")
        root_json = client.get("/api/v1").json()
        elapsed = time.monotonic() - started
        assert health.status_code == 200
        assert health.json()["ok"] is True
        release.set()
        # Generous on purpose: loaded runners took ~1 s here, a blocked loop takes >= 5 s.
        assert elapsed < scaled(2.5)
        flux = root_json["image_modes"]["flux-fast"]
        assert flux["available"] is False
        assert flux["verifying"] is True or "verifying" in (flux.get("unavailable_reason") or "")
    thread.join(timeout=scaled(8))


def test_flux_status_hashes_files_installed_while_daemon_running(tmp_path):
    """Pinned files that appear after start() must become available without a restart."""
    async def body():
        images_models_mod.clear_file_state_cache()
        payloads = {"checkpoint": b"CKPT-DATA", "vae": b"VAE-DATA", "encoder": b"ENC-DATA"}
        m, _, _ = image_manager(tmp_path)
        m.cfg.images.models_dir = str(tmp_path / "models")
        m.cfg.images.comfy_dir = str(tmp_path / "comfy")
        m.images.cfg.models_dir = m.cfg.images.models_dir
        m.images.cfg.comfy_dir = m.cfg.images.comfy_dir
        manifest = tiny_manifest("http://unused", payloads)
        m.images.flux_manifest = manifest
        m.images.object_info = object_info_for()
        await m.start(maintenance=False)
        assert m.images.flux_status()["available"] is False
        plant_comfy(Path(m.cfg.images.comfy_dir))
        root = Path(m.cfg.images.models_dir)
        plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
        plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
        plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
        flux = None
        for _ in range(80):
            flux = m.images.flux_status()
            if flux["available"]:
                break
            await asyncio.sleep(0.05)
        assert flux is not None
        assert flux["available"] is True
        await m.stop()
    asyncio.run(body())


def test_flux_warmup_error_surfaces_then_recovers(tmp_path, monkeypatch):
    """A raised warmup must not stay 'verifying'; the next poll retries and can recover."""
    images_models_mod.clear_file_state_cache()
    payloads = {"checkpoint": b"CKPT-DATA", "vae": b"VAE-DATA", "encoder": b"ENC-DATA"}
    m, _, _ = image_manager(tmp_path)
    m.cfg.images.models_dir = str(tmp_path / "models")
    m.cfg.images.comfy_dir = str(tmp_path / "comfy")
    m.images.cfg.models_dir = m.cfg.images.models_dir
    m.images.cfg.comfy_dir = m.cfg.images.comfy_dir
    manifest = tiny_manifest("http://unused", payloads)
    plant_comfy(Path(m.cfg.images.comfy_dir))
    root = Path(m.cfg.images.models_dir)
    plant_asset(root / "diffusion_models" / "flux-2-klein-4b-fp8.safetensors", payloads["checkpoint"])
    plant_asset(root / "vae" / "flux2-vae.safetensors", payloads["vae"])
    plant_asset(root / "text_encoders" / "qwen_3_4b.safetensors", payloads["encoder"])
    m.images.flux_manifest = manifest
    m.images.object_info = object_info_for()

    real = images_models_mod.inspect_flux_fast
    fail_hash = True

    def boom(cfg, **kwargs):
        if kwargs.get("hash_if_needed", True) and fail_hash:
            raise RuntimeError("hash boom")
        return real(cfg, **kwargs)

    monkeypatch.setattr(images_models_mod, "inspect_flux_fast", boom)
    m.images._flux_verify_backoff = 0.05
    m.images._warm_flux_status()
    flux = m.images.flux_status()
    assert flux["available"] is False
    assert "hash boom" in (flux.get("unavailable_reason") or "")
    assert flux.get("verifying") is False

    fail_hash = False
    wait_for(lambda: m.images.flux_status()["available"], timeout=scaled(4))


def test_quality_fast_and_flux_fast_share_one_gpu_batch(tmp_path):
    """The two optional fast modes keep separate graphs while sharing one GPU occupancy."""
    async def body():
        payloads = {"checkpoint": b"C", "vae": b"V", "encoder": b"E"}
        manifest = tiny_manifest("http://unused", payloads)
        m, server, state = image_manager(tmp_path)
        m.cfg.images.models_dir = str(tmp_path / "models")
        m.cfg.images.comfy_dir = str(tmp_path / "comfy")
        m.images.cfg.models_dir = m.cfg.images.models_dir
        m.images.cfg.comfy_dir = m.cfg.images.comfy_dir
        enable_flux(m, tmp_path, payloads, manifest)
        m.images._lora_available = True
        assert list(m.images.status()["modes"]) == ["fast", "quality", "quality-fast", "flux-fast"]
        model_help = m.images.schemas()[0]["function"]["parameters"]["properties"]["model"]["description"]
        assert "quality-fast" in model_help
        assert "flux-fast" in model_help

        quality = m.images.submit("fast poster", model="quality-fast", seed=11)
        flux = m.images.submit("fast illustration", model="flux-fast", seed=12)
        await m.start(maintenance=False)
        done = [await m.images.wait(job["id"]) for job in (quality, flux)]
        assert [job["model"] for job in done] == ["quality-fast", "flux-fast"]
        assert all(job["status"] == "done" for job in done)
        assert any(node["class_type"] == "LoraLoaderModelOnly" for node in state["graphs"][0].values())
        assert any(node["class_type"] == "Flux2Scheduler" for node in state["graphs"][1].values())
        for _ in range(100):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls == ["stop", "start"]
        await m.stop()

    asyncio.run(body())


def test_old_image_rows_remain_readable(tmp_path):
    from harness.db import Database
    db = Database(tmp_path / "db.sqlite")
    db.conn.execute(
        "INSERT INTO images (id, source, prompt, model, aspect_ratio, width, height, seed, status, created_at) "
        "VALUES ('oldimg', 'phone', 'a lamp', 'fast', '1:1', 1024, 1024, 1, 'done', 1)")
    row = ImageStore(db).get_image("oldimg")
    assert row["model"] == "fast"
    assert row["provenance"] == {}
    db.close()


# --- ComfyUI stage / rollback ---

def test_staged_comfyui_validation_and_rollback(tmp_path):
    cfg = cfg_for(tmp_path)
    prod, staged = Path(cfg.comfy_dir), Path(str(Path(cfg.comfy_dir).resolve()) + ".staged")
    plant_comfy(prod)
    (prod / "ComfyUI" / "extra_model_paths.yaml").write_text("models:\n", encoding="utf-8")
    (prod / "ComfyUI" / "comfyui_version.py").write_text("__version__ = '0.35.0'\n", encoding="utf-8")
    plant_comfy(staged)
    (staged / "ComfyUI" / "comfyui_version.py").write_text("__version__ = '0.36.0'\n", encoding="utf-8")
    info = object_info_for()
    for extra in ("ModelSamplingAuraFlow", "EmptySD3LatentImage", "KSampler"):
        info.setdefault(extra, {})
    checked = validate_comfyui(cfg, object_info=info, root=staged)
    assert checked["ok"]
    assert checked["graphs"]["ok"]
    missing = validate_comfyui(cfg, object_info={"UNETLoader": {}}, root=staged)
    assert not missing["ok"]

    def fake_extract(src, dest):
        plant_comfy(Path(dest))

    # refuse promote when validation failed
    with pytest.raises(RuntimeError, match="failed validation"):
        promote_comfyui(cfg, validated={"ok": False})
    assert (prod / "ComfyUI" / "comfyui_version.py").read_text(encoding="utf-8").find("0.35.0") >= 0

    promoted = promote_comfyui(cfg, validated=checked)
    assert Path(promoted["production"]).joinpath("ComfyUI", "comfyui_version.py").read_text(
        encoding="utf-8").find("0.36.0") >= 0
    rolled = rollback_comfyui(cfg)
    assert Path(rolled["production"]).joinpath("ComfyUI", "comfyui_version.py").read_text(
        encoding="utf-8").find("0.35.0") >= 0

    # staging does not touch production: download refused on low space
    with pytest.raises(RuntimeError, match="refusing ComfyUI"):
        stage_comfyui(cfg, extract=fake_extract, free_bytes=lambda p: 10)

    graphs = preflight_graphs(info)
    assert graphs["ok"]
    bad = preflight_graphs({"UNETLoader": {}})
    assert not bad["ok"]
    assert "fast" in bad["missing"]
    assert "flux-fast" in bad["missing"]


def test_static_scan_finds_plain_and_subclassed_node_classes(tmp_path):
    # Real ComfyUI core nodes are `class KSampler:` in nodes.py; newer ones subclass io.ComfyNode.
    root = tmp_path / "ComfyUI_portable"
    plant_comfy(root, nodes=[])
    graphs = {n for g in ("fast", "quality", "flux-fast") for n in preflight_graphs({})["missing"][g]}
    core = "\n".join(f"class {n}:\n    pass\n" for n in sorted(graphs) if n != "Flux2Scheduler")
    (root / "ComfyUI" / "nodes.py").write_text(core, encoding="utf-8")
    extras = root / "ComfyUI" / "comfy_extras"
    extras.mkdir()
    (extras / "nodes_flux.py").write_text("class Flux2Scheduler(io.ComfyNode):\n    pass\n", encoding="utf-8")
    checked = validate_comfyui(cfg_for(tmp_path), root=root)
    assert checked["graphs"]["ok"], checked["graphs"]["missing"]
    assert checked["ok"]


def test_stage_flattens_the_portable_archive_wrapper_folder(tmp_path):
    # The official .7z extracts to <dest>/ComfyUI_windows_portable/{python_embeded,ComfyUI,...}.
    cfg = cfg_for(tmp_path)
    prod = Path(cfg.comfy_dir)
    plant_comfy(prod)
    (prod / "ComfyUI" / "extra_model_paths.yaml").write_text("models:\n", encoding="utf-8")
    payload = b"fake portable archive"
    manifest = json.loads(json.dumps(load_manifest()))
    pin = manifest["comfyui"]["pinned_portable"]
    pin.update(sha256=hashlib.sha256(payload).hexdigest(), bytes=len(payload))
    staged = Path(str(prod.resolve()) + ".staged")
    (staged.parent / pin["filename"]).write_bytes(payload)

    def wrapped_extract(src, dest):
        plant_comfy(Path(dest) / "ComfyUI_windows_portable")

    stage_comfyui(cfg, manifest=manifest, extract=wrapped_extract, free_bytes=lambda p: 10 ** 12)
    assert (staged / "python_embeded" / "python.exe").is_file()
    assert (staged / "ComfyUI" / "main.py").is_file()
    assert (staged / "ComfyUI" / "extra_model_paths.yaml").is_file()
    assert not (staged / "ComfyUI_windows_portable").exists()
    checked = validate_comfyui(cfg, root=staged)
    assert checked["python"] and checked["main"]


def test_flatten_leaves_flat_and_ambiguous_trees_alone(tmp_path):
    flat = tmp_path / "flat"
    plant_comfy(flat)
    images_models_mod._flatten_portable(flat)
    assert sorted(p.name for p in flat.iterdir()) == ["ComfyUI", "python_embeded"]

    # Two candidate wrappers: nothing is moved, and validation then refuses the tree.
    ambiguous = tmp_path / "ambiguous"
    plant_comfy(ambiguous / "a")
    plant_comfy(ambiguous / "b")
    images_models_mod._flatten_portable(ambiguous)
    assert sorted(p.name for p in ambiguous.iterdir()) == ["a", "b"]
    assert not validate_comfyui(cfg_for(tmp_path), root=ambiguous)["python"]


def test_flatten_lifts_extra_top_level_wrapper_files(tmp_path):
    staged = tmp_path / "staged"
    plant_comfy(staged / "ComfyUI_windows_portable")
    (staged / "ComfyUI_windows_portable" / "run_nvidia_gpu.bat").write_text("@echo off\n", encoding="utf-8")
    images_models_mod._flatten_portable(staged)
    assert sorted(p.name for p in staged.iterdir()) == ["ComfyUI", "python_embeded", "run_nvidia_gpu.bat"]


def test_flatten_refuses_to_overwrite_on_name_clash(tmp_path):
    staged = tmp_path / "staged"
    plant_comfy(staged / "wrapper")
    (staged / "ComfyUI").mkdir()
    (staged / "ComfyUI" / "keep.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(RuntimeError, match="destination exists"):
        images_models_mod._flatten_portable(staged)
    assert (staged / "ComfyUI" / "keep.txt").read_text(encoding="utf-8") == "mine"
    assert (staged / "wrapper" / "python_embeded").is_dir()


def test_flatten_checks_every_name_before_moving_any(tmp_path):
    """A clash on the name that sorts last still moves nothing (#973): every destination is checked first, so the
    result does not depend on the order the entries are listed or moved in."""
    staged = tmp_path / "staged"
    plant_comfy(staged / "wrapper")  # ComfyUI and python_embeded, which sort before the clashing name
    (staged / "wrapper" / "zz_tools").mkdir()
    (staged / "zz_tools").mkdir()
    with pytest.raises(RuntimeError, match="destination exists"):
        images_models_mod._flatten_portable(staged)
    for name in ("ComfyUI", "python_embeded", "zz_tools"):
        assert (staged / "wrapper" / name).is_dir(), name
    assert not (staged / "ComfyUI").exists() and not (staged / "python_embeded").exists()


def test_stage_extraction_error_propagates_and_leaves_production_alone(tmp_path):
    cfg = cfg_for(tmp_path)
    prod = Path(cfg.comfy_dir)
    plant_comfy(prod)
    payload = b"fake portable archive"
    manifest = json.loads(json.dumps(load_manifest()))
    pin = manifest["comfyui"]["pinned_portable"]
    pin.update(sha256=hashlib.sha256(payload).hexdigest(), bytes=len(payload))
    (Path(str(prod.resolve()) + ".staged").parent / pin["filename"]).write_bytes(payload)

    def broken_extract(src, dest):
        raise RuntimeError("7z failed")

    with pytest.raises(RuntimeError, match="7z failed"):
        stage_comfyui(cfg, manifest=manifest, extract=broken_extract, free_bytes=lambda p: 10 ** 12)
    assert (prod / "python_embeded" / "python.exe").is_file()


def test_flatten_ignores_a_missing_wrapper_python_folder(tmp_path):
    staged = tmp_path / "staged"
    (staged / "wrapper" / "ComfyUI").mkdir(parents=True)
    images_models_mod._flatten_portable(staged)
    assert (staged / "wrapper" / "ComfyUI").is_dir()


def test_scan_node_classes_matches_plain_and_derived_classes_only(tmp_path):
    root = tmp_path / "comfy"
    (root / "ComfyUI").mkdir(parents=True)
    source = [
        "class KSampler:", "    pass", "",
        "class SaveImage  :", "    pass", "",
        "class Derived(Base):",
        "    class Inner:", "        pass",
        "    class InnerDerived(Other):", "        pass", "",
        "@register", "class Decorated:", "    pass", "",
        "# class Commented:",
        "x = 'class Stringy:'",
    ]
    (root / "ComfyUI" / "nodes.py").write_text(chr(10).join(source) + chr(10), encoding="utf-8")
    found = images_models_mod.scan_node_classes(root)
    assert {"KSampler", "SaveImage", "Derived", "Decorated"} <= found
    assert not found & {"Inner", "InnerDerived", "Commented", "Stringy"}


def test_scan_node_classes_missing_root_is_empty(tmp_path):
    assert images_models_mod.scan_node_classes(tmp_path / "nope") == set()


# --- queue / GPU handoff ---

def hanging_comfy():
    def handler(request: httpx.Request):
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "hang"})
        if request.url.path.startswith("/history/"):
            return httpx.Response(200, json={})
        if request.url.path == "/view":
            return httpx.Response(200, content=PNG)
        return httpx.Response(404)
    return handler


async def _finished_within(awaitable, budget: float):
    """The result of `awaitable` if it has finished once `budget` seconds have passed, else an AssertionError.

    Unlike asyncio.wait_for, this judges whether the task finished, not which callback ran first. When one
    synchronous step stalls the loop past the deadline, the task's last step and the expired timer run in
    the same loop iteration, and wait_for then raises TimeoutError for a task that already returned (#1034).
    """
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=budget)
    if task not in done:
        message = f"{task!r} still running after {budget} s"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise AssertionError(message)
    return task.result()


def _delayed_interrupt_scenario(tmp_path, cancel_budget: float | None = None, stall_seconds=0.0):
    """Cancel a running ComfyUI job whose interrupt is delayed, then check the next job is untouched.

    stall_seconds > 0 blocks the event loop synchronously when the next job is marked running, the step
    right after the cancelled job's boundary releases cancel(): a loaded runner does the same in any
    synchronous SQLite write (#1034). cancel_budget bounds only cancel(); the next job, which writes its
    image through a thread with fsync, keeps the scaled deadline.
    """
    budget = scaled(2)
    cancel_budget = budget if cancel_budget is None else cancel_budget

    async def body():
        m, _, _ = image_manager(tmp_path)
        if stall_seconds:
            update_image = m.images.db.update_image

            def stalling_update(job_id, **fields):
                result = update_image(job_id, **fields)
                if job_id == second["id"] and fields.get("status") == "running":
                    time.sleep(stall_seconds)
                return result
            m.images.db.update_image = stalling_update
        interrupt_received = asyncio.Event()
        deliver_interrupt = asyncio.Event()
        state = {"prompts": [], "running": "", "interrupted": []}

        async def handler(request: httpx.Request):
            path = request.url.path
            if path == "/prompt":
                prompt_id = f"p{len(state['prompts']) + 1}"
                state["prompts"].append(prompt_id)
                state["running"] = prompt_id
                return httpx.Response(200, json={"prompt_id": prompt_id})
            if path == "/queue":
                running = [[0, state["running"]]] if state["running"] else []
                return httpx.Response(200, json={"queue_running": running, "queue_pending": []})
            if path == "/interrupt":
                interrupt_received.set()
                await deliver_interrupt.wait()
                if state["running"]:
                    state["interrupted"].append(state["running"])
                    state["running"] = ""
                return httpx.Response(200)
            if path.startswith("/history/"):
                prompt_id = path.rsplit("/", 1)[1]
                if prompt_id in state["interrupted"]:
                    return httpx.Response(200, json={prompt_id: {
                        "status": {"status_str": "error", "completed": False, "messages": []}}})
                if prompt_id == "p2":
                    state["running"] = ""
                    return httpx.Response(200, json={prompt_id: {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {"9": {"images": [{"filename": "b.png", "subfolder": "harness",
                                                           "type": "output"}]}}}})
                return httpx.Response(200, json={})
            if path == "/view":
                return httpx.Response(200, content=PNG)
            return httpx.Response(404)

        m.images.transport = httpx.MockTransport(handler)
        await m.start(maintenance=False)
        first = m.images.submit("cancel A")
        second = m.images.submit("finish B")
        for _ in range(100):
            if state["running"] == "p1":
                break
            await asyncio.sleep(0.01)
        assert state["running"] == "p1"

        cancelling = asyncio.create_task(m.images.cancel(first["id"]))
        await asyncio.wait_for(interrupt_received.wait(), timeout=scaled(30))
        assert not cancelling.done()
        assert state["prompts"] == ["p1"]

        deliver_interrupt.set()
        cancelled = await _finished_within(cancelling, cancel_budget)
        completed = await _finished_within(m.images.wait(second["id"]), budget)
        assert cancelled["status"] == "failed"
        assert cancelled["error"] == "cancelled"
        assert completed["status"] == "done"
        assert state["interrupted"] == ["p1"]
        assert state["prompts"] == ["p1", "p2"]
        await m.stop()

    asyncio.run(body())


def test_delayed_interrupt_cannot_cancel_next_comfy_job(tmp_path):
    _delayed_interrupt_scenario(tmp_path)


def test_delayed_interrupt_survives_event_loop_stall_past_the_budget(tmp_path):
    # cancel() finishes in the stalled step's next loop iteration, the same one in which its deadline expires.
    _delayed_interrupt_scenario(tmp_path, cancel_budget=0.2, stall_seconds=0.5)


def test_cancel_deletes_comfy_prompt_while_still_pending(tmp_path):
    async def body():
        m, _, _ = image_manager(tmp_path)
        state = {"pending": ["p1"], "deleted": []}

        async def handler(request: httpx.Request):
            path = request.url.path
            if path == "/history/p1":
                return httpx.Response(200, json={})
            if path == "/queue" and request.method == "GET":
                pending = [[index, prompt_id] for index, prompt_id in enumerate(state["pending"])]
                return httpx.Response(200, json={"queue_running": [], "queue_pending": pending})
            if path == "/queue" and request.method == "POST":
                prompt_ids = json.loads(request.content)["delete"]
                state["deleted"].extend(prompt_ids)
                state["pending"] = [prompt_id for prompt_id in state["pending"]
                                    if prompt_id not in prompt_ids]
                return httpx.Response(200)
            return httpx.Response(404)

        m.images.transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=m.images.transport) as client:
            await m.images._interrupt_comfy_prompt(client, "p1")

        assert state == {"pending": [], "deleted": ["p1"]}

    asyncio.run(body())


def test_queue_gpu_cleanup_on_timeout_cancel_reject_and_restart(tmp_path):
    async def body():
        m, server, _ = image_manager(tmp_path)
        m.images.cfg.job_timeout_seconds = 0.15
        m.images.transport = httpx.MockTransport(hanging_comfy())
        await m.start(maintenance=False)
        timed = m.images.submit("slow")
        timed = await m.images.wait(timed["id"])
        assert timed["status"] == "failed"
        assert "timed out" in timed["error"]
        for _ in range(100):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls[-2:] == ["stop", "start"] or server.calls == ["stop", "start"]
        assert m.images.phase == "idle"
        assert not m.images.gpu_taken
        await m.stop()

        m, server, _ = image_manager(tmp_path / "c")
        m.images.transport = httpx.MockTransport(hanging_comfy())
        await m.start(maintenance=False)
        job = m.images.submit("cancel me")
        for _ in range(100):
            if m.images.active_job == job["id"]:
                break
            await asyncio.sleep(0.01)
        await m.images.cancel(job["id"])
        done = await m.images.wait(job["id"])
        assert done["status"] == "failed"
        assert "cancelled" in done["error"]
        for _ in range(100):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert not m.images.gpu_taken
        await m.stop()

        m, server, state = image_manager(tmp_path / "r", fail_prompts=("nope",))
        await m.start(maintenance=False)
        bad = m.images.submit("nope")
        bad = await m.images.wait(bad["id"])
        assert bad["status"] == "failed"
        assert "CUDA" in bad["error"]
        for _ in range(100):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls == ["stop", "start"]
        await m.stop()

        m, server, _ = image_manager(tmp_path / "d")
        running = {"id": "abcdef012345", "session_id": "", "source": "phone", "prompt": "resume",
                   "model": "fast", "aspect_ratio": "1:1", "resolution": "standard",
                   "width": 1024, "height": 1024, "seed": 1, "provenance": {}}
        ImageStore(m.db).insert_image(running)
        ImageStore(m.db).update_image("abcdef012345", status="running")
        await m.start(maintenance=False)
        done = await m.images.wait("abcdef012345")
        assert done["status"] == "done"
        for _ in range(100):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls == ["stop", "start"]
        await m.stop()
    asyncio.run(body())


def test_cancel_queued_job_does_not_boot_comfy_or_unload_llm(tmp_path):
    async def body():
        m, server, _ = image_manager(tmp_path / "direct")
        job = m.images.submit("never run")
        await m.images.cancel(job["id"])
        await m.images._run_batch(job["id"])
        assert server.calls == []
        assert m.images.phase == "idle"
        assert not m.images.gpu_taken

        m, server, _ = image_manager(tmp_path / "q")
        job = m.images.submit("never run")
        assert job["status"] == "queued"
        cancelled = await m.images.cancel(job["id"])
        assert cancelled["status"] == "failed"
        assert "cancelled" in cancelled["error"]
        await m.start(maintenance=False)
        done = await m.images.wait(job["id"])
        assert done["status"] == "failed"
        for _ in range(50):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls == []
        assert not m.images.gpu_taken
        assert m.images.phase == "idle"
        await m.stop()

        m, server, _ = image_manager(tmp_path / "mix")
        skipped = m.images.submit("skip me")
        kept = m.images.submit("keep me")
        await m.images.cancel(skipped["id"])
        await m.start(maintenance=False)
        assert (await m.images.wait(skipped["id"]))["status"] == "failed"
        assert (await m.images.wait(kept["id"]))["status"] == "done"
        for _ in range(100):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls == ["stop", "start"]
        assert not m.images.gpu_taken
        await m.stop()

        class Hold:
            active = True
            manual = False

        m, server, _ = image_manager(tmp_path / "hold")
        await m.start(maintenance=False)
        m.images.runner.guard = Hold()
        held = m.images.submit("held while queued")
        for _ in range(80):
            if m.images.phase == "waiting":
                break
            await asyncio.sleep(0.02)
        assert m.images.phase == "waiting"
        await m.images.cancel(held["id"])
        Hold.active = False
        m.images._guard_wake.set()
        assert (await m.images.wait(held["id"]))["status"] == "failed"
        for _ in range(50):
            if m.images.phase == "idle":
                break
            await asyncio.sleep(0.02)
        assert server.calls == []
        assert m.images.phase == "idle"
        await m.stop()
    asyncio.run(body())


def test_cancel_during_exclusive_gate_wait_does_not_boot_comfy(tmp_path):
    """A queued job cancelled while waiting for the GPU gate must not unload the LLM."""
    async def body():
        m, server, _ = image_manager(tmp_path / "gate")
        comfy_starts = []

        async def track_start():
            comfy_starts.append("start")

        m.images.comfy.start = track_start

        class BlockingGate:
            def __init__(self):
                self.waiting = asyncio.Event()
                self.allow = asyncio.Event()
                self.releases = 0

            async def acquire_exclusive(self):
                self.waiting.set()
                await self.allow.wait()
                return self

            async def release(self):
                self.releases += 1

        gate = BlockingGate()
        m.images.runner.gate = gate
        job = m.images.submit("behind the language model")
        task = asyncio.create_task(m.images._run_batch(job["id"]))
        await asyncio.wait_for(gate.waiting.wait(), timeout=scaled(30))
        await m.images.cancel(job["id"])
        gate.allow.set()
        await asyncio.wait_for(task, timeout=scaled(30))
        assert (await m.images.wait(job["id"]))["status"] == "failed"
        assert server.calls == []
        assert comfy_starts == []
        assert gate.releases == 1
        assert m.images.phase == "idle"
        assert not m.images.gpu_taken
    asyncio.run(body())


def test_manifest_pins_public_apache_artifacts():
    m = load_manifest()
    assert m["license"] == "Apache-2.0"
    ckpt = m["assets"]["checkpoint"]
    assert ckpt["revision"] == "5b4408e59397a4a37ccb46afe426d8ed86379441"
    assert ckpt["bytes"] == 4070624520
    assert m["steps"] == 4
    assert m["guidance"] == 1.0
    assert m["comfyui"]["pinned_portable"]["tag"] == "v0.38.0"
    assert "latest" not in m["comfyui"]["pinned_portable"]["url"]
    assert RESERVE_BYTES == 5 * 1024 ** 3


def test_scan_node_classes_skips_unreadable_files(tmp_path, monkeypatch):
    root = tmp_path / "comfy"
    (root / "ComfyUI").mkdir(parents=True)
    (root / "ComfyUI" / "nodes.py").write_text("class Good:\n    pass\n", encoding="utf-8")
    (root / "ComfyUI" / "nodes_flux.py").write_text("class Bad:\n    pass\n", encoding="utf-8")
    real = Path.read_text

    def flaky(self, *a, **k):
        if self.name == "nodes_flux.py":
            raise PermissionError("locked")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", flaky)
    assert images_models_mod.scan_node_classes(root) == {"Good"}
