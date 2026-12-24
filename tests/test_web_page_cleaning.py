"""What web_fetch's cleaning does to a page: the text is exactly what the `re` expressions before #1239 gave, and the
README on a GitHub repository or folder page is cleaned of inline images while a file page is not (#1240)."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import sys
import threading

import httpx
import pytest
import regex

from harness import web_tools
from harness.config import WebConfig

URL = "https://example.com/page.txt"


def _cleaned(text: str) -> str:
    return web_tools._page_text("text/plain", text.encode(), URL, URL)[1]


def _cleaned_before(text: str) -> str:
    """The cleaning as it was at main 0927d97e, kept word for word."""
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"!\[((?:[^\]!]|!(?!\[))*+)\]\(\s*data:image/[^;]{1,40};base64,[A-Za-z0-9+/=\s]+\)",
                  lambda m: f"[IMAGE: {m.group(1).strip()}]" if m.group(1).strip() else "[IMAGE]", text)
    return re.sub(r"data:image/[^;]{1,40};base64,[A-Za-z0-9+/=]+", "[IMAGE]", text).strip()


PIECES = ["!", "[", "]", "(", ")", "![", "](", "data:image/", ";base64,", ";", "png", "x" * 40, "x" * 41, "QUJD", "+/==", "a",
          " ", "\t", "\n", "\n\n\n", "\r", "\x1c", "\x85", "\u2003", "\u200b", "é", "![a](data:image/png;base64,QQ==)",
          "](data:image/png;base64,QQ==)", "data:image/gif;base64,QQ=="]


def test_random_pages_are_cleaned_as_before():
    rng = random.Random(1239)
    changed = 0
    for _ in range(40_000):
        text = "".join(rng.choice(PIECES) for _ in range(rng.randint(1, 16)))
        expected = _cleaned_before(text)
        assert _cleaned(text) == expected, repr(text)
        changed += expected != text.strip()
    assert changed > 10_000  # the pieces do make images and blank lines


BIG = 2 * 2**20
IMAGE = "![a logo](data:image/png;base64,{})"
LONG = {
    "image": IMAGE.format("QUJD" * (BIG // 4)),
    "bare-image": "data:image/png;base64," + "QUJD" * (BIG // 4),
    "image-without-an-end": IMAGE.format("QUJD" * (BIG // 4))[:-1],
    "alt-text": "![" + "a! " * (BIG // 3) + "](data:image/png;base64,QQ==)",
    "alt-text-without-an-end": "![" + "a! " * (BIG // 3),
    "space-before-the-address": "![a](" + " " * BIG + "data:image/png;base64,QQ==)",
    "blank-lines": "\n" * BIG,
}


@pytest.mark.parametrize("name", LONG)
def test_one_very_long_match_is_cleaned_as_before(name):
    text = f"before\n\n\n{LONG[name]}after ![b](data:image/gif;base64,QQ==) end"
    assert _cleaned(text) == _cleaned_before(text)


@pytest.mark.parametrize("match", [IMAGE.format("QUJD"), "data:image/png;base64,QUJD", "\n\n\n\n\n"],
                         ids=["image", "bare-image", "blank-lines"])
@pytest.mark.parametrize("edge", [2**16, 2**20])
def test_a_match_at_any_place_in_a_long_page_is_cleaned_as_before(match, edge):
    """The page is not cut into pieces; a match across a round offset is the case a cut would break."""
    for before in range(len(match) + 1):
        text = "x" * (edge - before) + match + "y" * 100
        cleaned = _cleaned(text)
        assert cleaned == _cleaned_before(text) and len(cleaned) < len(text)


def test_the_written_out_whitespace_is_res_own():
    points = [chr(cp) for cp in range(sys.maxunicode + 1)]
    ours = regex.compile(f"[{web_tools._SPACE}]")
    assert [c for c in points if ours.match(c)] == [c for c in points if re.match(r"\s", c)]


# GitHub pages (#1240)
README = ("# Title\n\n\n\n![logo](data:image/png;base64,iVBORw0KGgo=)\n\nbare data:image/gif;base64,R0lGOD= end\n"
          "![kept](https://example.com/a.png)\n")
CLEANED = "# Title\n\n\n\n[IMAGE: logo]\n\nbare [IMAGE] end\n![kept](https://example.com/a.png)\n"


async def _public(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


def _github(request: httpx.Request) -> httpx.Response:
    if request.headers["host"] == "raw.githubusercontent.com":
        return httpx.Response(200, headers={"content-type": "text/plain"}, text=README)
    path = request.url.path
    if "/readme" in path:
        return httpx.Response(200, json={"path": "README.md", "encoding": "base64",
                                         "content": base64.b64encode(README.encode()).decode()})
    if "/contents" in path:
        return httpx.Response(200, content=json.dumps([{"name": "src", "type": "dir"}, {"name": "a.py", "type": "file"}]))
    return httpx.Response(200, json={"description": "About data:image/gif;base64,R0lGOD=", "language": "Python"})


def _page(url: str) -> tuple[str, int]:
    """(the page's text, the event loop's thread)"""
    web = web_tools.WebTools(WebConfig(enabled=True), resolver=_public, transport=httpx.MockTransport(_github))

    async def run() -> int:
        await web.web_fetch(url)
        return threading.get_ident()
    thread = asyncio.run(run())
    return web._pages[url][2], thread


@pytest.mark.parametrize(("url", "listing"), [
    ("https://github.com/o/r", "## Files in the repository root"),
    ("https://github.com/o/r/tree/main/docs", "## Files in docs (main)"),
], ids=["repository", "folder"])
def test_a_github_readme_loses_its_inline_images_and_the_rest_stays(monkeypatch, url, listing):
    threads, real = [], web_tools.strip_base64_images

    def strip(text: str) -> str:
        threads.append(threading.get_ident())
        return real(text)
    monkeypatch.setattr(web_tools, "strip_base64_images", strip)
    text, loop_thread = _page(url)
    assert text == ("About data:image/gif;base64,R0lGOD=\n- License: none detected\n- Language: Python\n\n"
                    f"{listing}\nsrc/  a.py\n\n## README.md\n\n{CLEANED}")
    assert len(threads) == 1 and threads[0] != loop_thread


@pytest.mark.parametrize("kind", ["blob", "raw"])
def test_a_github_file_keeps_its_inline_images(kind):
    text, _ = _page(f"https://github.com/o/r/{kind}/main/README.md")
    assert text == f"File README.md at main in o/r\n\n{README}"
