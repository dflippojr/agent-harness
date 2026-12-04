"""A find or search pattern the model writes runs with a time limit and leaves the event loop free.

Each tool that matches a model-written pattern against text (web_fetch's find, session_read's find, memory_search and
the file search tool) is driven the way the runner drives it, beside a heartbeat task. A slow pattern must end in a
plain tool error once the time limit passes, and the heartbeat must keep running meanwhile. Ordinary patterns keep
their results (tests/test_phase6.py, tests/test_phase7.py and the module tests cover those).
"""
from __future__ import annotations

import asyncio
import importlib
import time

import httpx
import pytest

from harness.config import WebConfig
from harness.fileops import FileOps, ToolError
from harness.web_tools import WebTools
from harness_modules.memory_library import service as memory_service
from harness_modules.search.service import find_passages
from test_daemon import make_cfg

# On the standard library engine this pattern takes most of a second over this text; a time-limited engine runs past
# the short limit the tests set.
SLOW_PATTERN = r"(a|aa)+$"
SLOW_TEXT = "a" * 30 + "b"
LIMIT_SECONDS = 0.3
HEARTBEAT_SECONDS = 0.005
MAX_GAP_SECONDS = 0.1


async def _public(host, port):
    return ["93.184.216.34"]


@pytest.fixture
def short_limit(monkeypatch):
    try:
        pattern_search = importlib.import_module("harness.pattern_search")
    except ImportError:
        return
    monkeypatch.setattr(pattern_search, "SEARCH_SECONDS", LIMIT_SECONDS)


async def _beside_heartbeat(work):
    """(the work's result or exception, the longest gap between heartbeats while it ran)."""
    gaps: list[float] = []
    stop = asyncio.Event()

    async def heartbeat():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(HEARTBEAT_SECONDS)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(HEARTBEAT_SECONDS * 4)
    gaps.clear()
    try:
        outcome = await work()
    except Exception as e:  # noqa: BLE001 - the test inspects what came back
        outcome = e
    stop.set()
    await beat
    return outcome, max(gaps, default=0.0)


def _web_fetch(text):
    web = WebTools(WebConfig(enabled=True), resolver=_public,
                   transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    return lambda pattern: web.web_fetch("https://example.com/page", find=pattern)


def _session_read(text):
    return lambda pattern: asyncio.to_thread(find_passages, text, pattern)


def _memory_search(text, tmp_path):
    cfg = make_cfg(tmp_path).memory_library
    cfg.clone_dir = str(tmp_path)
    cfg.categories = ["work"]
    (tmp_path / "categories" / "work").mkdir(parents=True)
    (tmp_path / "categories" / "work" / "notes.md").write_text(text + "\n", encoding="utf-8")
    lib = memory_service.MemoryLibrary(cfg)
    return lambda pattern: asyncio.to_thread(lib.memory_search, pattern)  # what call() runs for a read tool


def _file_search(text, tmp_path):
    (tmp_path / "notes.txt").write_text(text + "\n", encoding="utf-8")
    files = FileOps(tmp_path, context_tokens=32000)
    return lambda pattern: asyncio.to_thread(files.search, pattern)


TOOLS = {
    "web_fetch find": lambda text, tmp_path: _web_fetch(text),
    "session_read find": lambda text, tmp_path: _session_read(text),
    "memory_search": _memory_search,
    "file search": _file_search,
}


@pytest.mark.parametrize("tool", list(TOOLS))
def test_a_slow_pattern_ends_in_a_time_limit_error_and_the_loop_keeps_running(tool, tmp_path, short_limit):
    run = TOOLS[tool](SLOW_TEXT, tmp_path)
    outcome, gap = asyncio.run(_beside_heartbeat(lambda: run(SLOW_PATTERN)))
    assert isinstance(outcome, ToolError), f"expected a time limit error, got {outcome!r}"
    assert "time limit" in str(outcome)
    assert gap < MAX_GAP_SECONDS, f"the event loop was held for {gap:.3f}s"


def test_a_find_over_a_large_page_leaves_the_loop_free(tmp_path):
    """Counting every match of a pattern that matches each character of a large page takes a while too; the loop
    must not run it."""
    run = _web_fetch("x" * 2_000_000)
    outcome, gap = asyncio.run(_beside_heartbeat(lambda: run(".")))
    assert isinstance(outcome, (str, ToolError)), outcome
    assert gap < MAX_GAP_SECONDS, f"the event loop was held for {gap:.3f}s"


def test_a_find_with_a_fast_pattern_still_finds_its_passages(tmp_path, short_limit):
    run = _web_fetch("intro\n" + "filler " * 2000 + "\nthe marker sentence\n" + "filler " * 2000)
    outcome, gap = asyncio.run(_beside_heartbeat(lambda: run("MARKER sentence")))
    assert isinstance(outcome, str), outcome
    assert "(1 matches for 'MARKER sentence'" in outcome
    assert "the marker sentence" in outcome
