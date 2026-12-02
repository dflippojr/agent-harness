"""Compare real daemon/supervisor config readers without starting a server or touching weights (#1112)."""

import json
import logging
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from harness import config

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "ops" / "llama-server" / "run-qwen.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
RETIRED = "qwen3.8-35b-a3b-distill"
SHIPPED_DEFAULT = "qwen3.6-35b-a3b"
EXPLICIT_SPEC = {
    "base_url": "http://127.0.0.1:8090", "context_tokens": 16384, "max_tokens": 2048,
    "sampling": {"temperature": 0.25, "top_p": 0.8},
}

# Evaluate only the real model table, common arguments and Get-* functions. Model weights are declared available
# by the probe; config files use the real Test-Path. Nothing evaluates the script's supervisor loop or C: paths.
PROBE = r"""
param([string]$ConfigDir, [string]$Supervisor)
$ErrorActionPreference = 'Stop'
$Model = ''
$ast = [Management.Automation.Language.Parser]::ParseFile($Supervisor, [ref]$null, [ref]$null)
foreach ($node in $ast.EndBlock.Statements) {
    $text = $node.Extent.Text
    if ($text -match '^\$(localModels|fallbackModel|commonArgs) =' -or $text -match '^function Get-') {
        Invoke-Expression $text
    }
}
function Test-Path {
    param([string]$Path)
    foreach ($spec in $localModels.Values) {
        if ($Path -eq $spec.path) { return $true }
    }
    return Microsoft.PowerShell.Management\Test-Path -LiteralPath $Path
}
function Log($msg) { throw "Unexpected supervisor fallback: $msg" }
$configured = Get-ConfiguredModel
$serverArgs = @(Get-ServerArgs)
@{ configured = $configured; args = $serverArgs } | ConvertTo-Json -Compress
"""


def _supervisor_selection(tmp_path, cfg_dir):
    probe = tmp_path / "probe.ps1"
    probe.write_text(PROBE, encoding="utf-8")
    assert POWERSHELL is not None
    result = subprocess.run(
        [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(probe),
         "-ConfigDir", str(cfg_dir), "-Supervisor", str(SUPERVISOR)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _assert_readers_agree(tmp_path, cfg_dir, caplog, expected):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="harness.config"):
        cfg = config.load(cfg_dir, data_dir=tmp_path / "data")
    served = _supervisor_selection(tmp_path, cfg_dir)
    args = served["args"]
    assert args.count("--alias") == 1
    assert cfg.default_model == served["configured"] == args[args.index("--alias") + 1] == expected
    assert cfg.models[cfg.default_model].name == expected
    warnings = [record for record in caplog.records if record.name == "harness.config"
                and record.levelno == logging.WARNING]
    assert len(warnings) == (1 if expected == RETIRED else 0)
    if warnings:
        assert RETIRED in warnings[0].getMessage()
        assert SHIPPED_DEFAULT in warnings[0].getMessage()
    return cfg


@pytest.mark.skipif(POWERSHELL is None, reason="needs PowerShell to execute the real supervisor config readers")
@pytest.mark.parametrize("scenario", ["shipped", "legacy", "explicit", "rollback"])
def test_daemon_and_real_supervisor_agree_on_selected_model(tmp_path, caplog, scenario):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "harness.yaml").write_text(
        (ROOT / "config" / "harness.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    local = cfg_dir / "harness.local.yaml"
    if scenario != "shipped":
        overlay = {"default_model": RETIRED}
        if scenario == "explicit":
            overlay["models"] = {RETIRED: EXPLICIT_SPEC}
        local.write_text(yaml.safe_dump(overlay), encoding="utf-8")
    expected = SHIPPED_DEFAULT if scenario == "shipped" else RETIRED
    cfg = _assert_readers_agree(tmp_path, cfg_dir, caplog, expected)
    if scenario == "explicit":
        assert asdict(cfg.models[RETIRED]) == {"name": RETIRED, **EXPLICIT_SPEC}
    if scenario == "rollback":
        local.unlink()
        cfg = _assert_readers_agree(tmp_path, cfg_dir, caplog, SHIPPED_DEFAULT)
    if scenario in ("shipped", "rollback"):
        assert RETIRED not in cfg.models
