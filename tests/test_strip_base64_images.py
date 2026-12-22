"""`strip_base64_images` turns inline image data into `[IMAGE]` markers, in time linear in the page text.

The timing cases run in a child process with a timeout, so a slow call can't hang the test run.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from harness.web_tools import strip_base64_images

ROOT = Path(__file__).resolve().parent.parent

# Outputs recorded from the function before the bound (main 291add31): the bound must not change them.
SAME_AS_BEFORE = [
    ("x data:image/gif;base64,R0lGOD= y", "x [IMAGE] y"),
    ("![logo](data:image/png;base64,iVBORw0KGgo=) hello", "[IMAGE: logo] hello"),
    ("![](data:image/png;base64,AAAA)", "[IMAGE]"),
    ("![  ](data:image/png;base64,AAAA)", "[IMAGE]"),
    ("![a logo here](data:image/svg+xml;base64,PHN2Zz4=)", "[IMAGE: a logo here]"),
    ("![x](\n  data:image/jpeg;base64,AAAA\nBBBB==\n)", "[IMAGE: x]"),
    ("![a](data:image/png;base64,AA) and ![b](data:image/gif;base64,BB)", "[IMAGE: a] and [IMAGE: b]"),
    ("plain data:image/png;base64, text", "plain data:image/png;base64, text"),
    ("data:image/png;charset=utf-8;base64,AAAA", "data:image/png;charset=utf-8;base64,AAAA"),
    ("![a [b](data:image/png;base64,AAAA)", "[IMAGE: a [b]"),
    ("![a [b] c](data:image/png;base64,AAAA)", "![a [b] c]([IMAGE])"),
    ("![a](https://x/y.png) data:image/webp;base64,UklGR", "![a](https://x/y.png) [IMAGE]"),
    ("![a\nb](data:image/png;base64,QQ==)", "[IMAGE: a\nb]"),
    ("[![a](data:image/png;base64,QQ==)](https://x)", "[[IMAGE: a]](https://x)"),
    ("data:image/png ;base64,AAAA", "[IMAGE]"),
    ("data:image/;base64,AAAA", "data:image/;base64,AAAA"),
    ("wow! ![b!](data:image/png;base64,AA)", "wow! [IMAGE: b!]"),
]


@pytest.mark.parametrize(("text", "expected"), SAME_AS_BEFORE)
def test_output_is_unchanged_on_ordinary_pages(text, expected):
    assert strip_base64_images(text) == expected


def test_media_type_and_alt_text_are_bounded():
    # A media type is at most 40 characters; longer ones are left as they are.
    assert strip_base64_images(f"data:image/{'x' * 40};base64,AAAA") == "[IMAGE]"
    assert strip_base64_images(f"data:image/{'x' * 41};base64,AAAA") == f"data:image/{'x' * 41};base64,AAAA"
    # Alt text ends at the next `![`: the inner image is the one replaced.
    assert strip_base64_images("![a ![b](data:image/png;base64,AA)") == "![a [IMAGE: b]"


# The alt-text repeat is possessive; neither alternative matches `]`, so the backtracking form matches the same text.
_BACKTRACKING_ALT = re.compile(
    r"!\[((?:[^\]!]|!(?!\[))*)\]\(\s*data:image/[^;]{1,40};base64,[A-Za-z0-9+/=\s]+\)")
_PIECES = ["!", "[", "]", "(", ")", "\n", " ", "a", "data:image/png;base64,QQ==", "![", "](", "](data:image/png;base64,QQ==)"]


def _with_backtracking_alt(text: str) -> str:
    text = _BACKTRACKING_ALT.sub(
        lambda m: f"[IMAGE: {m.group(1).strip()}]" if m.group(1).strip() else "[IMAGE]", text)
    return re.sub(r"data:image/[^;]{1,40};base64,[A-Za-z0-9+/=]+", "[IMAGE]", text)


def test_possessive_alt_text_matches_the_same_text():
    rng = random.Random(0)
    for _ in range(20_000):
        text = "".join(rng.choice(_PIECES) for _ in range(rng.randint(1, 14)))
        assert strip_base64_images(text) == _with_backtracking_alt(text), text


_TIMED = (
    "import json, sys, time\n"
    "from harness.web_tools import strip_base64_images\n"
    "unit, size = json.loads(sys.argv[1])\n"
    "text = unit * (size // len(unit))\n"
    "start = time.perf_counter()\n"
    "strip_base64_images(text)\n"
    "print(time.perf_counter() - start)\n"
)


def _seconds(unit: str, size: int, timeout: float) -> float:
    try:
        result = subprocess.run([sys.executable, "-B", "-c", _TIMED, json.dumps([unit, size])],
                                cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{size} characters of {unit!r} took longer than {timeout} s")
    assert result.returncode == 0, result.stderr
    return float(result.stdout.strip().splitlines()[-1])


# Repeated openers with no closing `;` or `]` finish well inside the bound.
@pytest.mark.parametrize(("unit", "size"), [
    ("data:image/", 160_000),
    ("![", 40_000),
    ("![](data:image/", 160_000),
    ("![a](  ", 160_000),
])
def test_repeated_openers_finish_quickly(unit, size):
    assert _seconds(unit, size, timeout=30) < 0.5


# A page at the 5 MB fetch limit stays linear.
@pytest.mark.parametrize("unit", [
    "data:image/",
    "![",
    "!!!![",
    "![](data:image/",
    "![](data:image/png;base64,AAAA",
    "![a]( data:image/png;base64,AAAA ",
])
def test_five_megabyte_page_stays_linear(unit):
    assert _seconds(unit, 5_000_000, timeout=60) < 5


# Memory: a long run inside one repeat must not keep state per character. The child reports its own resident
# high-water mark, VmHWM from /proc/self/status, which starts fresh at exec; ru_maxrss would carry over the size of the
# pytest process that started it and hide a regression. It runs with and without the call, under an address-space
# limit, so a failing run can't take the host's memory. Where /proc/self/status is missing the test skips.
_MEASURED = (
    "import json, resource, sys\n"
    "limit = 1536 * 2**20\n"
    "resource.setrlimit(resource.RLIMIT_AS, (limit, limit))\n"
    "from harness.web_tools import strip_base64_images\n"
    "prefix, unit, suffix, size, call = json.loads(sys.argv[1])\n"
    "text = prefix + unit * (size // len(unit)) + suffix\n"
    "if call:\n"
    "    strip_base64_images(text)\n"
    "with open('/proc/self/status') as status:\n"
    "    kb = next(line.split()[1] for line in status if line.startswith('VmHWM:'))\n"
    "print(int(kb) * 1024)\n"
)
MEMORY_MARGIN = 50 * 2**20  # above the same child without the call; the text itself is about 5 MB


def _peak_bytes(prefix: str, unit: str, suffix: str, size: int, call: bool) -> int:
    try:
        result = subprocess.run([sys.executable, "-B", "-c", _MEASURED, json.dumps([prefix, unit, suffix, size, call])],
                                cwd=ROOT, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{size} characters of {unit!r} after {prefix!r} took longer than 60 s")
    assert result.returncode == 0, result.stderr[-2000:]
    return int(result.stdout.strip().splitlines()[-1])


# One long run per repeat in the two patterns: alt text, whitespace after `(`, and the base64 body with and without
# a closing `)`.
@pytest.mark.parametrize(("prefix", "unit", "suffix", "size"), [
    ("![", "a", "", 1_000_000),
    ("![", "a", "", 5_000_000),
    ("![", "! ", "", 5_000_000),
    ("![", "[", "", 5_000_000),
    ("![a](", " ", "", 5_000_000),
    ("![a](data:image/png;base64,", "A", "", 5_000_000),
    ("![a](data:image/png;base64,", "A", ")", 5_000_000),
    ("data:image/png;base64,", "A", "", 5_000_000),
])
def test_long_runs_use_bounded_memory(prefix, unit, suffix, size):
    if not Path("/proc/self/status").is_file():
        pytest.skip("no /proc/self/status to read the child's own peak RSS from")
    baseline = _peak_bytes(prefix, unit, suffix, size, call=False)
    peak = _peak_bytes(prefix, unit, suffix, size, call=True)
    assert peak - baseline < MEMORY_MARGIN, f"peak {peak >> 20} MB, baseline {baseline >> 20} MB"
