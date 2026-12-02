"""Numbered file tools use the same LF boundaries as grep and sed (#1105)."""

import pytest

from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps
from harness_modules.memory_library.service import MemoryLibrary


@pytest.fixture(params=["workspace", "memory"])
def numbered_file(tmp_path, request):
    if request.param == "workspace":
        tools = FileOps(tmp_path, 8000)
        path = "a.txt"
        return tmp_path / path, path, tools.read_file, tools.search, "\t"
    cfg = MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"])
    tools = MemoryLibrary(cfg)
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    return target, path, tools.memory_read, tools.memory_search, ": "


@pytest.mark.parametrize("sep", ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_line_numbers_agree_with_newline_counting(numbered_file, sep, newline):
    target, path, read, search, marker = numbered_file
    # Bytes avoid the host's text newline translation, including on Windows.
    target.write_bytes(f"one{sep}still line one{newline}NEEDLE{newline}".encode("utf-8"))
    assert search("NEEDLE") == f"{path}:2: NEEDLE"
    assert read(path) == f"1{marker}one{sep}still line one\n2{marker}NEEDLE"
    assert read(path, start_line=2, end_line=2) == f"2{marker}NEEDLE"
    assert search("one.*still") == f"{path}:1: one{sep}still line one"


@pytest.mark.parametrize("content, lines", [
    (b"", []),
    (b"\n", [""]),
    (b"\n\n", ["", ""]),
    (b"one\n\n", ["one", ""]),
    (b"one\nlast", ["one", "last"]),
    (b"one\r\n\r\n", ["one", ""]),
    (b"one\r", ["one\r"]),
    (b"one\r\r\nlast\r\r\n", ["one\r", "last\r"]),
])
def test_empty_final_and_unterminated_lines(numbered_file, content, lines):
    target, path, read, search, marker = numbered_file
    target.write_bytes(content)
    assert read(path) == ("\n".join(f"{n}{marker}{line}" for n, line in enumerate(lines, 1)) or "(empty file)")
    assert search("^") == ("\n".join(f"{path}:{n}: {line}" for n, line in enumerate(lines, 1)) or "no matches")


def test_checked_reads_and_edits_preserve_bare_carriage_returns(tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\rstill one\r\ntwo\n")
    files = FileOps(tmp_path, 8000)
    assert files.read_checked(target, "a.txt") == "one\rstill one\ntwo\n"
    files.edit_file("a.txt", "one\rstill one", "ONE\rstill one")
    assert target.read_bytes() == b"ONE\rstill one\r\ntwo\n"
