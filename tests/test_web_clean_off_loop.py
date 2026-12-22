"""web_fetch does its work on a whole page off the event loop's thread (#1235).

The time for it grows with the page, so the tests record which thread does each step and time nothing.
"""

from __future__ import annotations

import asyncio
import re
import threading
from types import SimpleNamespace

import httpx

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

    def sub(pattern, repl, string, *args, **kwargs):
        if len(string) > size // 2:  # a substitution over the whole page
            ran.append(("re.sub", threading.get_ident()))
        return re.sub(pattern, repl, string, *args, **kwargs)

    monkeypatch.setattr(web_tools, "re", SimpleNamespace(**{**vars(re), "sub": sub}))
    url = "https://example.com/big.txt"
    web, loop_thread = _fetch(url, body)

    cleaned = ("A paragraph of an ordinary page.\n\n[IMAGE: logo]\n\n" * count + tail).strip()
    assert web._pages[url][2] == cleaned
    # the newline collapse and both image substitutions, so the record is not empty by accident
    assert [name for name, _ in ran] == ["_extract_text", "re.sub", "re.sub", "re.sub"]
    assert [name for name, thread in ran if thread == loop_thread] == []


def test_a_github_file_at_the_size_limit_is_turned_into_text_off_the_loop(monkeypatch):
    body = b"x" * WebConfig().max_bytes
    ran: list[tuple[str, int]] = []
    _record_thread(monkeypatch, "github_text", ran)  # decodes the whole file
    url = "https://github.com/o/r/blob/main/big.txt"
    web, loop_thread = _fetch(url, body)

    assert web._pages[url][2] == f"File big.txt at main in o/r\n\n{body.decode()}"
    assert [name for name, _ in ran] == ["github_text"]
    assert [name for name, thread in ran if thread == loop_thread] == []
