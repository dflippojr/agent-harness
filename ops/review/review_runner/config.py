"""Backend, model, effort and spec-mode resolution from the workflow's inputs (run-review.ps1, #993 stage 1)."""

from __future__ import annotations

from collections.abc import Mapping

from . import budgets
from ._dotnet import compile_dotnet, is_blank, lower_invariant, trim
from .errors import ReviewConfigError, environment as _environment

__all__ = ["ReviewConfigError"]

KNOWN_BACKENDS = ("cursor", "codex", "claude")
DEFAULT_BACKENDS = ("codex", "claude")
KNOWN_MODES = ("auto", "full")
SPEC_MODES = ("off", "on")
# $script:ReviewModelPattern, matched with -match, so case-insensitively: the Kelvin sign counts as a letter.
_MODEL_PATTERN = compile_dotnet("^[A-Za-z0-9\u212a][A-Za-z0-9\u212a._:+/\\-]*$")
EFFORT_VALUES = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("low", "medium", "high", "xhigh", "max"),
}
_MODEL_VARIABLES = {"cursor": "REVIEW_MODEL_CURSOR", "codex": "REVIEW_MODEL_CODEX", "claude": "REVIEW_MODEL_CLAUDE"}
_EFFORT_VARIABLES = {"codex": "REVIEW_EFFORT_CODEX", "claude": "REVIEW_EFFORT_CLAUDE"}


def resolve_backends(requested_backend: str | None, configured_backends: str | None) -> list[str]:
    """Resolve-ReviewBackends: the backends to try, in order."""
    requested_backend = requested_backend or ""
    requested = lower_invariant(trim(requested_backend))
    if is_blank(requested):
        requested = "auto"
    if requested != "auto":
        if requested not in KNOWN_BACKENDS:
            raise ReviewConfigError(f"unsupported review backend '{requested_backend}'")
        return [requested]

    if is_blank(configured_backends):
        return list(DEFAULT_BACKENDS)

    resolved: list[str] = []
    for item in (configured_backends or "").split(","):
        name = lower_invariant(trim(item))
        if is_blank(name):
            continue
        if name not in KNOWN_BACKENDS:
            raise ReviewConfigError(f"unsupported review backend '{name}' in REVIEW_BACKENDS")
        if name not in resolved:
            resolved.append(name)
    if not resolved:
        raise ReviewConfigError("REVIEW_BACKENDS does not contain a supported backend")
    return resolved


def resolve_model(backend: str, requested_model: str | None) -> str | None:
    """Resolve-ReviewModel: the trimmed model name, or None when none is requested."""
    if requested_model is None or is_blank(requested_model):
        return None
    model = trim(requested_model)
    if not _MODEL_PATTERN.search(model):
        raise ReviewConfigError(f"invalid review model '{requested_model}' for backend '{backend}'")
    return model


def model_from_environment(backend: str, env: Mapping[str, str] | None = None) -> str | None:
    """Get-ReviewModelFromEnvironment: REVIEW_MODEL_<BACKEND>, checked, or None."""
    name = lower_invariant(trim(backend))
    variable = _MODEL_VARIABLES.get(name)
    if variable is None:
        return None
    return resolve_model(name, _environment(env).get(variable, ""))


def effort_from_environment(backend: str, env: Mapping[str, str] | None = None) -> str | None:
    """Get-ReviewEffortFromEnvironment: REVIEW_EFFORT_<BACKEND>, lower-cased and checked, or None."""
    name = lower_invariant(trim(backend))
    variable = _EFFORT_VARIABLES.get(name)
    if variable is None:
        return None
    requested = _environment(env).get(variable, "")
    if is_blank(requested):
        return None
    effort = lower_invariant(trim(requested))
    if effort not in EFFORT_VALUES[name]:
        raise ReviewConfigError(f"invalid review effort '{requested}' for backend '{name}'")
    return effort


def assert_model_configuration(env: Mapping[str, str] | None = None) -> None:
    """Assert-ReviewModelConfiguration: every model, effort and budget input is valid, or the first bad one throws."""
    for backend in KNOWN_BACKENDS:
        model_from_environment(backend, env)
        effort_from_environment(backend, env)
    budgets.max_diff_bytes_from_environment(env)
    budgets.max_spec_bytes_from_environment(env)


def resolve_spec_mode(spec: str | None) -> str:
    """Resolve-ReviewSpecMode: 'on' or 'off' (the default)."""
    spec = spec or ""
    mode = lower_invariant(trim(spec))
    if is_blank(mode):
        return "off"
    if mode not in SPEC_MODES:
        raise ReviewConfigError(f"unsupported review spec mode '{spec}' (expected on or off)")
    return mode
