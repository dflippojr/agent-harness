"""The scan of ComfyUI's source behind flux-fast's availability is read once and reused until a file changes (#1175).

Small fake trees in a temporary folder: no GPU and no ComfyUI.
"""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

import pytest

from harness_modules.images import models as images_models
from harness_modules.images.models import inspect_flux_fast, load_manifest

from test_flux_fast import enable_flux, plant_comfy, tiny_manifest
from test_phase6 import image_manager

PAYLOADS = {"checkpoint": b"C", "vae": b"V", "encoder": b"E"}


@pytest.fixture
def flux(tmp_path):
    """An images service with the flux-fast files installed and verified, which has to scan ComfyUI's source."""
    m = image_manager(tmp_path)[0]
    enable_flux(m, tmp_path, PAYLOADS, tiny_manifest("https://huggingface.co", PAYLOADS))
    m.images.object_info = None
    yield m.images
    m.db.close()


@pytest.fixture
def reads(flux, monkeypatch) -> Counter:
    """How often each Python file of the ComfyUI tree was read."""
    counts, real, root = Counter(), Path.read_text, Path(flux.cfg.comfy_dir)

    def read_text(self, *args, **kwargs):
        if self.suffix == ".py" and self.is_relative_to(root):
            counts[self.name] += 1
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read_text)
    return counts


def _source(flux, name: str) -> Path:
    return Path(flux.cfg.comfy_dir) / "ComfyUI" / name


def _offered(flux) -> bool:
    """Whether the image tool's schema offers flux-fast."""
    return "flux-fast" in flux.schemas()[0]["function"]["parameters"]["properties"]["model"]["description"]


def test_two_schema_builds_read_the_comfyui_source_once(flux, reads):
    _source(flux, "nodes.py").write_text("class KSampler:\n    pass\n", encoding="utf-8")
    assert _offered(flux) and _offered(flux)
    assert reads == {"nodes.py": 1, "nodes_flux2.py": 1}


def test_a_changed_added_or_removed_file_is_scanned_again(flux, reads):
    source = _source(flux, "nodes_flux2.py")
    complete = source.read_text(encoding="utf-8")
    node = load_manifest()["required_nodes"][0]
    assert _offered(flux)

    # changed, to a text of the same length: only the modification time tells
    stat = source.stat()
    source.write_text(complete.replace(f"class {node}:", f"klass {node}:"), encoding="utf-8")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert source.stat().st_size == stat.st_size
    assert not _offered(flux)

    extra = _source(flux, "extra_flux.py")
    extra.write_text(f"class {node}:\n    pass\n", encoding="utf-8")
    assert _offered(flux)

    extra.unlink()
    assert not _offered(flux)

    # changed, with the old modification time kept: only the size tells
    stat = source.stat()
    source.write_text(complete + "# longer\n", encoding="utf-8")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert _offered(flux)

    before = reads.copy()
    assert _offered(flux) and reads == before


@pytest.mark.parametrize("tree", ["complete", "missing-node", "no-clip-type", "no-source"])
def test_the_report_is_the_same_with_and_without_a_cached_scan(flux, tree):
    if tree == "missing-node":
        plant_comfy(Path(flux.cfg.comfy_dir), nodes=load_manifest()["required_nodes"][1:])
    elif tree == "no-clip-type":
        plant_comfy(Path(flux.cfg.comfy_dir), clip_type="")
    elif tree == "no-source":
        _source(flux, "nodes_flux2.py").unlink()
    first = inspect_flux_fast(flux.cfg, manifest=flux.flux_manifest)
    cached = inspect_flux_fast(flux.cfg, manifest=flux.flux_manifest)
    images_models._COMFY_SCANS.clear()
    fresh = inspect_flux_fast(flux.cfg, manifest=flux.flux_manifest)
    assert first == cached == fresh
    assert fresh["available"] is (tree == "complete")


def test_a_scan_that_could_not_read_a_file_is_not_kept(flux, monkeypatch):
    """The file may be readable again with the same time and size, so its absence must not stick."""
    real = Path.read_text

    def locked(self, *args, **kwargs):
        if self.name == "nodes_flux2.py":
            raise PermissionError("locked")
        return real(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", locked)
        assert not _offered(flux)
    assert _offered(flux)


def test_one_scan_is_kept_per_root(flux, tmp_path):
    images_models._COMFY_SCANS.clear()
    other = tmp_path / "staged"
    plant_comfy(other, nodes=["Other"])
    for text in ("class A:\n", "class Bc:\n", "class Def:\n"):
        _source(flux, "nodes.py").write_text(text, encoding="utf-8")
        assert text[6:-2] in images_models.scan_node_classes(Path(flux.cfg.comfy_dir))
        assert images_models.scan_node_classes(other) == {"Other"}
    assert set(images_models._COMFY_SCANS) == {Path(flux.cfg.comfy_dir), other}
