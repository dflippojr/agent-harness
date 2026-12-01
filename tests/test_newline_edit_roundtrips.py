"""Edits match the numbered read view and preserve untouched newline bytes (#1105, review r1)."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from harness import delegate_edit
from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps, ToolError
from harness_modules.memory_library.service import MemoryLibrary


@pytest.fixture(params=["direct", "delegated", "memory"])
def editor(tmp_path, request, monkeypatch):
    files = FileOps(tmp_path, 8000)
    if request.param == "memory":
        path = "categories/work/a.txt"
        (tmp_path / path).parent.mkdir(parents=True)
        approval = {}
        db = SimpleNamespace(sessions=SimpleNamespace(approval_for_exact_call=lambda *a: approval))
        library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]), db)

        async def no_sync(*args):
            pass

        async def git(*args):
            return 0, "head", ""

        async def pushed():
            return True, ""

        monkeypatch.setattr(library, "_refresh", no_sync)
        monkeypatch.setattr(library, "_sync_for_write", no_sync)
        monkeypatch.setattr(library, "_git", git)
        monkeypatch.setattr(library, "_push", pushed)

        def edit(old, new):
            args = {"path": path, "old_text": old, "new_text": new, "summary": "edit"}

            async def apply():
                detail, _ = await library.preview("memory_edit", args)
                approval.update(status="approved", detail=detail)
                await library.apply("memory_edit", args, "session", "call")

            asyncio.run(apply())

        return tmp_path / path, lambda: library.memory_read(path), library.memory_search, edit, ": "

    path = "a.txt"

    def edit(old, new):
        if request.param == "direct":
            preview = files.preview_diff("edit_file", {"path": path, "old_text": old, "new_text": new})
            files.edit_file(path, old, new)
            assert preview
        else:
            texts = delegate_edit.read_inputs(files, [path], 8000)
            assert texts[path] == (tmp_path / path).read_bytes().decode().replace("\r\n", "\n")
            _, edits = delegate_edit.parse_reply(json.dumps({
                "edits": [{"path": path, "old_text": old, "new_text": new}],
            }), "stop", texts)
            delegate_edit.apply_to_texts(texts, edits)
            _, proposal = delegate_edit.new_proposal(texts, edits, "key", "summary")
            assert proposal["hashes"][path] == delegate_edit.text_digest(texts[path])
            assert delegate_edit.preview(files, proposal)
            delegate_edit.apply(files, proposal)

    return tmp_path / path, lambda: files.read_file(path), files.search, edit, "\t"


@pytest.mark.parametrize("content", [
    b"one\rtwo\rthree\r",
    b"one\r\r\ntwo\r\r\n",
    b"one\rtwo\r\nthree\rfour\nlast\r",
])
def test_two_edits_preserve_untouched_bytes_and_numbered_reads(editor, content):
    target, read, _, edit, _ = editor
    target.write_bytes(content)
    original_read = read()
    edit("two", "TWO")
    assert target.read_bytes() == content.replace(b"two", b"TWO")
    assert read() == original_read.replace("two", "TWO")
    edit("TWO", "two")
    assert target.read_bytes() == content
    assert read() == original_read


@pytest.mark.parametrize("content, snippet", [
    (b"one\rtwo\r", "one\rtwo"),
    (b"one\rtwo\r\nthree\r", "one\rtwo"),
    (b"one\r\r\ntwo\r\r\n", "one\r\ntwo"),
])
def test_copied_snippets_match_and_lf_cannot_replace_a_bare_cr(editor, content, snippet):
    target, read, _, edit, _ = editor
    target.write_bytes(content)
    before = read()
    with pytest.raises(ToolError, match="(exactly once|appears 0)"):
        edit(snippet.replace("\r", "\n"), snippet.upper())
    assert target.read_bytes() == content
    edit(snippet, snippet.upper())
    assert read() == before.replace("one", "ONE").replace("two", "TWO")


@pytest.mark.parametrize("content", [b"one\rtwo\r", b"one\rtwo\r\nthree\r"])
def test_search_anchors_and_unique_match_counting_use_bare_cr_as_content(editor, content):
    target, _, search, edit, _ = editor
    target.write_bytes(content)
    assert search("^two$") == "no matches"
    assert ":1: one\rtwo" in search("one.*two")
    target.write_bytes(b"one\rtwo\none\rtwo\n")
    with pytest.raises(ToolError, match="(found 2|appears 2)"):
        edit("one\rtwo", "new")
    assert target.read_bytes() == b"one\rtwo\none\rtwo\n"


@pytest.mark.parametrize("content, old, new, expected", [
    (b"left\rXright\n", "X", "\n", b"left\r\r\nright\n"),
    (b"leftX\nright\n", "X", "\r", b"left\r\r\nright\n"),
    (b"left\rX\nright\n", "X", "", b"left\r\r\nright\n"),
    (b"leftXright\n", "X", "\r\n", b"left\r\r\nright\n"),
])
def test_replacement_boundaries_cannot_swallow_a_literal_cr(editor, content, old, new, expected):
    target, read, _, edit, marker = editor
    target.write_bytes(content)
    edit(old, new)
    assert target.read_bytes() == expected
    assert read() == f"1{marker}left\r\n2{marker}right"


def test_memory_write_back_avoids_platform_newline_translation(tmp_path, monkeypatch):
    from harness import fileops

    monkeypatch.setattr(fileops.os, "linesep", "\r\n")
    target = tmp_path / "a.txt"
    fileops.write_text_within(tmp_path, target, "one\r\r\ntwo\n", preserve_newlines=True)
    assert target.read_bytes() == b"one\r\r\ntwo\n"
