"""The Mac runner in tests: each request it takes is answered before `dispatch` returns."""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import old_mac_runner

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "macrunner"))
import harness_runner  # noqa: E402


class _InlineThread:
    def __init__(self, target, args=(), name="", daemon=None):
        self.target, self.args = target, args

    def start(self) -> None:
        self.target(*self.args)


def answer_inline(monkeypatch) -> None:
    """The runner's threads run where they are started, so a test need not find and join them among the Server's."""
    inline = SimpleNamespace(**{**vars(threading), "Thread": _InlineThread})
    for module in (harness_runner, old_mac_runner):
        monkeypatch.setattr(module, "threading", inline)
