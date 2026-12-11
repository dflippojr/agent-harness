"""Edits match the numbered read view and preserve untouched newline bytes (#1105, review r1)."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from harness import delegate_edit
from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps, ToolError
from harness_modules.memory_library.service import MAX_FILE_CHARS, MemoryLibrary
from test_daemon import needs_pinned_dirs


@pytest.fixture(params=["direct", "delegated", pytest.param("memory", marks=needs_pinned_dirs)])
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
                detail, _, binding = await library.preview_bound("memory_edit", args)
                approval.update(status="approved", detail=detail, binding=binding)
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
    b"one\r\ntwo\r\n",
])
@pytest.mark.parametrize("platform_newline", ["\n", "\r\n"])
def test_two_edits_preserve_untouched_bytes_and_numbered_reads(editor, content, monkeypatch, platform_newline):
    monkeypatch.setattr("harness.fileops.os.linesep", platform_newline)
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
    assert target.read_bytes() == content.replace(b"one", b"ONE").replace(b"two", b"TWO")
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


def test_multiple_delegated_spans_preserve_unicode_and_mixed_endings(tmp_path):
    target = tmp_path / "a.txt"
    original = "α\r\r\none\r\nβ\rtwo\r\r\nlast\r".encode()
    target.write_bytes(original)
    files = FileOps(tmp_path, 8000)
    texts = delegate_edit.read_inputs(files, ["a.txt"], 8000)
    edits = [{"path": "a.txt", "old_text": old, "new_text": old.upper()} for old in ("two", "one")]
    _, proposal = delegate_edit.new_proposal(texts, edits, "key", "summary")
    delegate_edit.apply(files, proposal)
    assert target.read_bytes() == original.replace(b"one", b"ONE").replace(b"two", b"TWO")


def test_delegated_bare_cr_content_change_makes_proposal_stale(tmp_path):
    target = tmp_path / "a.txt"
    target.write_bytes(b"one\rtwo\r\n")
    files = FileOps(tmp_path, 8000)
    texts = delegate_edit.read_inputs(files, ["a.txt"], 8000)
    _, proposal = delegate_edit.new_proposal(
        texts, [{"path": "a.txt", "old_text": "two", "new_text": "TWO"}], "key", "summary")
    target.write_bytes(b"one\ntwo\r\n")
    assert delegate_edit.preview(files, proposal) == ""
    with pytest.raises(ToolError, match="stale proposal"):
        delegate_edit.apply(files, proposal)
    assert target.read_bytes() == b"one\ntwo\r\n"


def test_normalized_multiline_snippets_preserve_untouched_crlf(editor):
    target, read, _, edit, _ = editor
    target.write_bytes(b"prefix\r\none\r\ntwo\r\nsuffix\r\n")
    before = read()
    edit("one\ntwo", "ONE\nTWO")
    assert target.read_bytes() == b"prefix\r\nONE\nTWO\r\nsuffix\r\n"
    assert read() == before.replace("one", "ONE").replace("two", "TWO")


@pytest.mark.parametrize("kind", ["direct", "delegated", "memory"])
def test_approval_diffs_follow_the_normalized_lf_layout(tmp_path, kind):
    # The close-the-class decision extends the numbered-read convention to approval diffs.
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"one\rtwo\r\nthree\r")
    args = {"path": path, "old_text": "one\rtwo", "new_text": "ONE\rTWO", "summary": "edit"}
    files = FileOps(tmp_path, 8000)
    if kind == "direct":
        diff = files.preview_diff("edit_file", args)
    elif kind == "delegated":
        texts = delegate_edit.read_inputs(files, [path], 8000)
        _, proposal = delegate_edit.new_proposal(texts, [args], "key", "summary")
        diff = delegate_edit.preview(files, proposal)
    else:
        library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))
        _, rel, old, new = library._proposal("memory_edit", args)
        diff = library._diff(rel, old, new)
    assert diff == (f"--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n"
                    "-one\rtwo\n+ONE\rTWO\n three\r\n\\ No newline at end of file")


@pytest.mark.parametrize("kind", ["profile", "category"])
@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r"])
def test_memory_edit_at_character_limit_counts_the_read_view(tmp_path, monkeypatch, kind, separator):
    from harness.fileops import write_text_within

    cfg = MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"], profile_path="profile.md")
    library = MemoryLibrary(cfg)
    path = "profile.md" if kind == "profile" else "categories/work/a.txt"
    limit = cfg.profile_max_chars if kind == "profile" else MAX_FILE_CHARS
    content = "A" + separator + "x" * (limit - 1 - len(separator))
    # The existing writer translates LF on Windows; CR in content remains literal.
    monkeypatch.setattr("harness.fileops.os.linesep", "\r\n")
    target = write_text_within(tmp_path, tmp_path / path, content)
    original = target.read_bytes()
    assert original == content.replace("\n", "\r\n").encode()
    if kind == "profile":
        assert len(library.profile_text()) == limit
    args = {"path": path, "old_text": "A", "new_text": "B", "summary": "same-size edit"}
    _, _, old, new = library._proposal("memory_edit", args)
    assert old.encode() == original
    assert new.encode() == original.replace(b"A", b"B")
    assert new.replace("\r\n", "\n") == content.replace("A", "B")
    assert target.read_bytes() == original  # proposing does not write
    with pytest.raises(ToolError, match=f"would be {limit + 1} characters; the limit is {limit}"):
        library._proposal("memory_edit", {**args, "new_text": "BB"})


@pytest.mark.parametrize("kind", ["profile", "category"])
def test_memory_write_limit_counts_the_normalized_result(tmp_path, kind, monkeypatch):
    monkeypatch.setattr("harness.fileops.os.linesep", "\n")
    cfg = MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"], profile_path="profile.md")
    library = MemoryLibrary(cfg)
    path = "profile.md" if kind == "profile" else "categories/work/a.txt"
    limit = cfg.profile_max_chars if kind == "profile" else MAX_FILE_CHARS
    content = "A\r\n" + "x" * (limit - 2)
    args = {"path": path, "content": content, "summary": "at limit"}
    _, _, _, raw = library._proposal("memory_write", args)
    assert len(raw.replace("\r\n", "\n")) == limit
    with pytest.raises(ToolError, match=f"would be {limit + 1} characters; the limit is {limit}"):
        library._proposal("memory_write", {**args, "content": content + "x"})
