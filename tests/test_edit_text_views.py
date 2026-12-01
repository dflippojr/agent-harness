"""Close the normalized-read/raw-write class across edit validation and presentation (#1105)."""

import asyncio
from types import SimpleNamespace

import pytest

from harness import delegate_edit
from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps, ToolError
from harness_modules.memory_library.service import MemoryLibrary, sensitive_hits


SEPARATORS = ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def preview(kind, root, original, old, new):
    path = "categories/work/a.txt"
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(original)
    files = FileOps(root, 8000)
    args = {"path": path, "old_text": old, "new_text": new, "summary": "edit"}
    if kind == "direct":
        return files.preview_diff("edit_file", args)
    if kind == "delegated":
        texts = delegate_edit.read_inputs(files, [path], 8000)
        _, proposal = delegate_edit.new_proposal(texts, [args], "key", "edit")
        return delegate_edit.preview(files, proposal)
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(root), categories=["work"]))
    _, rel, before, after = library._proposal("memory_edit", args)
    return library._diff(rel, before, after)


@pytest.mark.parametrize("kind", ["direct", "delegated", "memory"])
@pytest.mark.parametrize("separator", SEPARATORS)
def test_approval_lines_keep_all_non_lf_separators_as_content(tmp_path, kind, separator):
    content = f"one{separator}part\r\nsecond\r\n".encode()
    diff = preview(kind, tmp_path, content, "one", "ONE")
    assert diff == ("--- a/categories/work/a.txt\n+++ b/categories/work/a.txt\n@@ -1,2 +1,2 @@\n"
                    f"-one{separator}part\n+ONE{separator}part\n second")


@pytest.mark.parametrize("kind", ["direct", "delegated", "memory"])
def test_approval_normalizes_raw_crlf_once_and_keeps_adjacent_cr(tmp_path, kind):
    diff = preview(kind, tmp_path, b"one\r\r\ntwo\r\r\n", "two", "TWO")
    assert diff == ("--- a/categories/work/a.txt\n+++ b/categories/work/a.txt\n@@ -1,2 +1,2 @@\n"
                    " one\r\n-two\r\n+TWO\r")


@pytest.mark.parametrize("kind", ["direct", "delegated", "memory"])
def test_approval_cannot_hide_removal_of_a_literal_cr(tmp_path, kind):
    diff = preview(kind, tmp_path, b"one\r\r\ntwo\r\n", "one\r", "one")
    assert "-one\r\n+one\n" in diff


@pytest.mark.parametrize("kind", ["direct", "delegated", "memory"])
@pytest.mark.parametrize("ending", ["\n", ""])
def test_approval_shows_final_lf_changes(tmp_path, kind, ending):
    content = ("one\ntwo" + ending).encode()
    old, new = ("two\n", "two") if ending else ("two", "two\n")
    diff = preview(kind, tmp_path, content, old, new)
    assert "-two\n" in diff and "+two" in diff
    assert diff.count("\\ No newline at end of file") == 1


@pytest.mark.parametrize("separator", SEPARATORS)
def test_delegate_summary_counts_only_normalized_lf_lines(separator):
    texts = {"a.txt": f"one{separator}part\n"}
    edits = [{"path": "a.txt", "old_text": texts["a.txt"], "new_text": texts["a.txt"].upper()}]
    new = delegate_edit.apply_to_texts(texts, edits)
    assert delegate_edit.summarize("", edits, new, texts) == "a.txt: 1 edit, +1 -1 lines"


def test_delegate_summary_counts_literal_cr_and_eof_changes():
    for old, new in [("one\r\ntwo\n", "one\ntwo\n"), ("one\n", "one"), ("one\n", "++one\n")]:
        edits = [{"path": "a.txt", "old_text": old, "new_text": new}]
        assert delegate_edit.summarize("", edits, {"a.txt": new}, {"a.txt": old}) == \
            "a.txt: 1 edit, +1 -1 lines"


@pytest.mark.parametrize("separator", SEPARATORS)
def test_memory_warning_reads_entire_added_lf_line(separator):
    diff = f"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+plain{separator}password=example"
    assert "credentials" in sensitive_hits(diff)


def test_memory_warning_does_not_confuse_added_content_with_a_diff_header():
    diff = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+++password=example"
    assert "credentials" in sensitive_hits(diff)


@pytest.mark.parametrize("kind", ["direct", "delegated", "memory"])
def test_no_change_does_not_rewrite_raw_newlines(tmp_path, kind):
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    original = b"one\r\ntwo\r\n"
    target.write_bytes(original)
    args = {"path": path, "old_text": "one\ntwo", "new_text": "one\ntwo", "summary": "no change"}
    files = FileOps(tmp_path, 8000)
    if kind == "direct":
        files.edit_file(path, args["old_text"], args["new_text"])
    elif kind == "delegated":
        texts = delegate_edit.read_inputs(files, [path], 8000)
        _, proposal = delegate_edit.new_proposal(texts, [args], "key", "no change")
        delegate_edit.apply(files, proposal)
    else:
        library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))
        with pytest.raises(ToolError, match="makes no difference"):
            library._proposal("memory_edit", args)
    assert target.read_bytes() == original


@pytest.mark.parametrize("original, accepted", [(b"one\rline\r\ntwo\r\n", True), (b"one\rtwo\n", False)])
def test_memory_approval_staleness_uses_logical_text(tmp_path, monkeypatch, original, accepted):
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(original)
    approval = {}
    db = SimpleNamespace(sessions=SimpleNamespace(approval_for_exact_call=lambda *a: approval))
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]), db)

    async def no_sync(*a):
        pass

    async def git(*a):
        return 0, "head", ""

    async def pushed():
        return True, ""

    for name in ("_refresh", "_sync_for_write"):
        monkeypatch.setattr(library, name, no_sync)
    monkeypatch.setattr(library, "_git", git)
    monkeypatch.setattr(library, "_push", pushed)
    args = {"path": path, "old_text": "two", "new_text": "TWO", "summary": "edit"}

    async def check():
        detail, _ = await library.preview("memory_edit", args)
        approval.update(status="approved", detail=detail)
        changed = original.replace(b"\r\n", b"\n") if accepted else original.replace(b"\r", b"\n")
        target.write_bytes(changed)
        if accepted:
            await library.apply("memory_edit", args, "session", "call")
            assert target.read_bytes() == changed.replace(b"two", b"TWO")
        else:
            with pytest.raises(ToolError, match="approved diff no longer matches"):
                await library.apply("memory_edit", args, "session", "call")
            assert target.read_bytes() == changed

    asyncio.run(check())


def test_delegate_input_limits_and_errors_count_the_read_view(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"A\r\r\nB\r\n")
    files = FileOps(tmp_path, 8000)
    files.read_chars = 5
    assert delegate_edit.read_inputs(files, ["a.txt"], 5) == {"a.txt": "A\r\nB\n"}
    with pytest.raises(ToolError, match="total 5 characters.*at most 4"):
        delegate_edit.read_inputs(files, ["a.txt"], 4)
    files.read_chars = 4
    with pytest.raises(ToolError, match="is 5 characters.*at most 4"):
        delegate_edit.read_inputs(files, ["a.txt"], 5)


def test_profile_display_preserves_internal_cr_and_uses_normalized_size(tmp_path):
    cfg = MemoryLibraryConfig(clone_dir=str(tmp_path), profile_path="profile.md", profile_max_chars=7)
    (tmp_path / "profile.md").write_bytes(b"one\rtwo")
    assert MemoryLibrary(cfg).profile_text() == "one\rtwo"


def test_memory_index_title_scan_counts_lf_lines_only(tmp_path):
    target = tmp_path / "categories/work/a.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"plain\rnot a title\n" * 10 + b"# Visible title\n")
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))
    assert "Visible title" in library.memory_index()


def test_memory_edit_refuses_to_reencode_invalid_untouched_utf8(tmp_path):
    target = tmp_path / "categories/work/a.txt"
    target.parent.mkdir(parents=True)
    original = b"\xff\r\nold\n"
    target.write_bytes(original)
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))
    with pytest.raises(ToolError, match="not UTF-8"):
        library._proposal("memory_edit", {"path": "categories/work/a.txt", "old_text": "old",
                                         "new_text": "NEW", "summary": "edit"})
    assert target.read_bytes() == original


def test_write_file_preview_uses_the_written_normalized_view(tmp_path):
    files = FileOps(tmp_path, 8000)
    (tmp_path / "a.txt").write_bytes(b"old\r\n")
    diff = files.preview_diff("write_file", {"path": "a.txt", "content": "new\r\n"})
    assert diff == "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new"
