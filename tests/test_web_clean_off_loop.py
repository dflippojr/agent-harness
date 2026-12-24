"""web_fetch does its work on a whole page off the event loop's thread (#1235) and off the interpreter lock (#1239).

The time for it grows with the page, so the tests record which thread does each step, and whether a scan over the page
gives the lock up while it runs. They time nothing.
"""

from __future__ import annotations

import asyncio
import re
import threading
from types import SimpleNamespace
from typing import NamedTuple

import httpx
import pytest
import regex

from harness import web_tools
from harness.config import WebConfig


async def _public(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


def _record_thread(monkeypatch, name: str, ran: list[tuple[str, int]]) -> None:
    real = getattr(web_tools, name)

    def recorded(*args):
        ran.append((name, threading.get_ident()))
        return real(*args)

    monkeypatch.setattr(web_tools, name, recorded)


MOST_HELD = 2**16  # characters a scan may get while it holds the interpreter lock
# The scanning calls of re and regex, and where a compiled pattern's method takes the text. The module's functions take
# the pattern first, so there it is one further on.
_SCANS = {"sub": 1, "subn": 1, "split": 0, "search": 0, "match": 0, "fullmatch": 0, "findall": 0, "finditer": 0}


class Scan(NamedTuple):
    """One kind of scan over a text longer than MOST_HELD."""
    pattern: str
    concurrent: bool  # the engine releases the lock while it matches; only `regex` can
    thread: int


def _record_scans(monkeypatch, scans: set[Scan]) -> None:
    """Record every page-sized scan web_tools makes, through re, regex or a pattern it compiled at import."""
    def recorded(call, text_at: int, pattern: str | None):
        def scan(*args, **kwargs):
            if len(args[text_at]) > MOST_HELD:
                scans.add(Scan(pattern or str(args[0]), kwargs.get("concurrent") is True, threading.get_ident()))
            return call(*args, **kwargs)
        return scan

    for name, value in list(vars(web_tools).items()):
        if value is re or value is regex:
            calls = {scan: recorded(getattr(value, scan), at + 1, None) for scan, at in _SCANS.items()}
            monkeypatch.setattr(web_tools, name, SimpleNamespace(**{**vars(value), **calls}))
        elif isinstance(value, (re.Pattern, regex.Pattern)):
            calls = {scan: recorded(getattr(value, scan), at, value.pattern) for scan, at in _SCANS.items()}
            monkeypatch.setattr(web_tools, name, SimpleNamespace(**calls))


def _fetch(url: str, body: bytes) -> tuple[web_tools.WebTools, int]:
    """Fetch url, which answers with the body as plain text; (the tools, the event loop's thread)."""
    def server(request):
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=body)

    web = web_tools.WebTools(WebConfig(enabled=True), resolver=_public, transport=httpx.MockTransport(server))

    async def run():
        await web.web_fetch(url)
        return threading.get_ident()

    return web, asyncio.run(run())


def test_a_page_at_the_size_limit_is_decoded_and_cleaned_off_the_loop(monkeypatch):
    size = WebConfig().max_bytes  # the largest page web_fetch accepts
    unit = "A paragraph of an ordinary page.\n\n\n\n![logo](data:image/png;base64,iVBORw0KGgo=)\n\n"
    count = size // len(unit)
    tail = "x" * (size - count * len(unit))
    body = (unit * count + tail).encode()
    assert len(body) == size

    ran: list[tuple[str, int]] = []
    _record_thread(monkeypatch, "_extract_text", ran)  # decodes the whole body
    scans: set[Scan] = set()
    _record_scans(monkeypatch, scans)
    url = "https://example.com/big.txt"
    web, loop_thread = _fetch(url, body)

    cleaned = ("A paragraph of an ordinary page.\n\n[IMAGE: logo]\n\n" * count + tail).strip()
    assert web._pages[url][2] == cleaned
    assert [name for name, _ in ran] == ["_extract_text"] and ran[0][1] != loop_thread
    # the newline collapse and both kinds of image, so the record is not empty by accident
    assert len({scan.pattern for scan in scans}) >= 3
    assert [scan for scan in scans if scan.thread == loop_thread] == []


@pytest.mark.parametrize("unit", [
    pytest.param("!!!![", id="alt-text-openers"),
    pytest.param("a\n\n\n", id="blank-lines"),
    pytest.param("A paragraph of an ordinary page, some words long.\n\n", id="paragraphs"),
])
def test_no_scan_over_a_page_at_the_size_limit_holds_the_interpreter_lock(monkeypatch, unit):
    size = WebConfig().max_bytes
    body = (unit * (size // len(unit) + 1))[:size].encode()
    scans: set[Scan] = set()
    _record_scans(monkeypatch, scans)
    _fetch("https://example.com/big.txt", body)
    assert scans  # the page was scanned, so the record is not empty by accident
    assert sorted(scan.pattern for scan in scans if not scan.concurrent) == []


def test_a_github_file_at_the_size_limit_is_turned_into_text_off_the_loop(monkeypatch):
    body = b"x" * WebConfig().max_bytes
    ran: list[tuple[str, int]] = []
    _record_thread(monkeypatch, "github_text", ran)  # decodes the whole file
    url = "https://github.com/o/r/blob/main/big.txt"
    web, loop_thread = _fetch(url, body)

    assert web._pages[url][2] == f"File big.txt at main in o/r\n\n{body.decode()}"
    assert [name for name, _ in ran] == ["github_text"]
    assert [name for name, thread in ran if thread == loop_thread] == []
