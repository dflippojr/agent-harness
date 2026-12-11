"""What the stage 1 functions share: the refusal they raise and the environment they read."""

from __future__ import annotations

import os
from collections.abc import Mapping


class ReviewConfigError(ValueError):
    """A workflow input the runner refuses. The message is the one run-review.ps1 throws for the same input."""


def environment(env: Mapping[str, str] | None) -> Mapping[str, str]:
    """The given variables, or the process environment when none are given."""
    return os.environ if env is None else env
