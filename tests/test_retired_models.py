"""Qwen3.8 is retired from shipped choices, but local configurations remain usable (#1112)."""

import asyncio
import logging
from pathlib import Path

import pytest
import yaml

from harness import config

ROOT = Path(__file__).resolve().parents[1]
SHIPPED_DEFAULT = "qwen3.6-35b-a3b"
RETIRED = "qwen3.8-35b-a3b-distill"


def test_shipped_config_has_no_qwen38_model():
    raw = yaml.safe_load((ROOT / "config" / "harness.yaml").read_text(encoding="utf-8"))
    assert raw["default_model"] == SHIPPED_DEFAULT
    assert not any(name.startswith("qwen3.8-") for name in raw["models"])


def _write_base(tmp_path, name=SHIPPED_DEFAULT):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    raw = {"default_model": name, "models": {name: {"base_url": "http://127.0.0.1:8090"}}}
    (cfg_dir / "harness.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return cfg_dir


@pytest.mark.parametrize(("names", "select_retired"), [
    ([RETIRED], True),
    (["qwen3.8-local-test"], True),
    (["qwen3.8-local-test"], False),
    ([RETIRED, "qwen3.8-local-test"], True),
])
def test_local_qwen38_override_loads_and_warns_once(tmp_path, caplog, names, select_retired):
    cfg_dir = _write_base(tmp_path)
    models = {name: {"base_url": "http://127.0.0.1:18090", "context_tokens": 4096} for name in names}
    default = names[0] if select_retired else SHIPPED_DEFAULT
    overlay = {"default_model": default, "models": models}
    (cfg_dir / "harness.local.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="harness.config"):
        cfg = config.load(cfg_dir, data_dir=tmp_path / "data")

    assert cfg.default_model == default
    for name in names:
        assert cfg.models[name].base_url == models[name]["base_url"]
        assert cfg.models[name].context_tokens == 4096
    warnings = [record for record in caplog.records if record.name == "harness.config"
                and record.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert all(name in message for name in names)
    assert SHIPPED_DEFAULT in message
    assert "retired" in message.lower()


def test_qwen38_default_warns_even_when_local_models_are_disabled(tmp_path, caplog):
    cfg_dir = _write_base(tmp_path)
    overlay = {"default_model": RETIRED, "modules": {"local_model": False, "endpoint": False,
               "images": False, "image_edit": False, "gpu_guard": False}}
    (cfg_dir / "harness.local.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="harness.config"):
        cfg = config.load(cfg_dir, data_dir=tmp_path / "data")
    assert cfg.default_model == ""
    assert cfg.models == {}
    warnings = [record for record in caplog.records if record.name == "harness.config"
                and record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert RETIRED in warnings[0].getMessage()
    assert SHIPPED_DEFAULT in warnings[0].getMessage()


@pytest.mark.parametrize("name", [RETIRED, "qwen3.8-local-test"])
def test_undefined_retired_default_falls_back_and_warns(tmp_path, caplog, name):
    cfg_dir = _write_base(tmp_path)
    (cfg_dir / "harness.yaml").write_text(
        (ROOT / "config" / "harness.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (cfg_dir / "harness.local.yaml").write_text(f"default_model: {name}\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="harness.config"):
        cfg = config.load(cfg_dir, data_dir=tmp_path / "data")
    assert cfg.default_model == SHIPPED_DEFAULT
    assert set(cfg.models) == {SHIPPED_DEFAULT}
    warnings = [record for record in caplog.records if record.name == "harness.config"
                and record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert name in warnings[0].getMessage()
    assert SHIPPED_DEFAULT in warnings[0].getMessage()
    assert "falling back" in warnings[0].getMessage().lower()


def test_previously_documented_one_line_override_starts_daemon(tmp_path, caplog):
    from harness.manager import Manager

    cfg_dir = _write_base(tmp_path)
    (cfg_dir / "harness.local.yaml").write_text(f"default_model: {RETIRED}\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="harness.config"):
        cfg = config.load(cfg_dir, data_dir=tmp_path / "data")

    assert len([record for record in caplog.records if record.name == "harness.config"
                and record.levelno == logging.WARNING]) == 1

    async def body():
        manager = Manager(cfg)
        try:
            await manager.start()
            assert manager.cfg.default_model == SHIPPED_DEFAULT
            assert manager.settings is not None
        finally:
            await manager.stop()
            manager.db.close()

    asyncio.run(body())


def test_undefined_other_default_still_fails_validation(tmp_path):
    cfg_dir = _write_base(tmp_path)
    (cfg_dir / "harness.local.yaml").write_text("default_model: unknown-model\n", encoding="utf-8")
    with pytest.raises(ValueError, match="default_model 'unknown-model' is not in models"):
        config.load(cfg_dir, data_dir=tmp_path / "data")


@pytest.mark.parametrize("name", [SHIPPED_DEFAULT, "qwen3.80-local-test"])
def test_other_models_do_not_warn(tmp_path, caplog, name):
    cfg_dir = _write_base(tmp_path, name)
    with caplog.at_level(logging.WARNING, logger="harness.config"):
        cfg = config.load(cfg_dir, data_dir=tmp_path / "data")
    assert cfg.default_model == name
    assert not [record for record in caplog.records if record.name == "harness.config"
                and record.levelno >= logging.WARNING]
