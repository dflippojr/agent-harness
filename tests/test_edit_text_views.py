"""Close the normalized-read/raw-write class across edit validation and presentation (#1105)."""

import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from harness import delegate_edit
from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps, ToolError
from harness_modules.memory_library.service import MAX_FILE_CHARS, MemoryLibrary, sensitive_hits
from test_daemon import needs_pinned_dirs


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
@pytest.mark.parametrize("original, snippet", [
    (b"one\r\ntwo\r\n", "one\ntwo"),
    (b"one\r\r\ntwo\r\r\n", "one\r\ntwo"),
    (b"one\rtwo\r\nthree\r", "one\rtwo"),
    (b"one\rtwo\r", "one\rtwo"),
])
def test_no_change_does_not_rewrite_raw_newlines(tmp_path, kind, original, snippet):
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(original)
    args = {"path": path, "old_text": snippet, "new_text": snippet, "summary": "no change"}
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


def _pushed_to_a_remote(tmp_path, library):
    """Make the library's folder, as it is, the clone of a repository of its own: a save only writes what is pushed."""
    remote = tmp_path.with_name(tmp_path.name + "-remote.git")
    library.cfg.repo = str(remote)
    _run_git(tmp_path, ["init", "-q", "--bare", "-b", "main", str(remote)], ["init", "-q", "-b", "main"],
             ["config", "user.name", "t"], ["config", "user.email", "t@t"], ["config", "core.autocrlf", "false"],
             ["remote", "add", "origin", str(remote)], ["add", "."], ["commit", "-qm", "one"],
             ["push", "-qu", "origin", "main"])


def _run_git(folder, *commands):
    for args in commands:
        subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


@pytest.mark.parametrize("original", [b"one\rline\r\ntwo\r\n", b"one\rtwo\n"])
@needs_pinned_dirs
def test_memory_approval_staleness_uses_the_exact_bytes(tmp_path, monkeypatch, original):
    """A newline change made after the card stops the write, whether or not the card's text view would show it."""
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(original)
    approval = {}
    db = SimpleNamespace(sessions=SimpleNamespace(approval_for_exact_call=lambda *a: approval))
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]), db)
    _pushed_to_a_remote(tmp_path, library)
    args = {"path": path, "old_text": "two", "new_text": "TWO", "summary": "edit"}

    async def check():
        detail, _, binding = await library.preview_bound("memory_edit", args)
        approval.update(status="approved", detail=detail, binding=binding)
        # CRLF to LF leaves the card's text view as it was; a bare CR to LF does not. Both stop the write.
        changed = original.replace(b"\r\n", b"\n") if b"\r\n" in original else original.replace(b"\r", b"\n")
        target.write_bytes(changed)
        _run_git(tmp_path, ["commit", "-qam", "changed"], ["push", "-q"])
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


@pytest.mark.parametrize("raw, view", [(b"one\rtwo", "one\rtwo"),
                                      (b"one\r\r\ntwo", "one\r\ntwo"),
                                      (b"one\r\ntwo", "one\ntwo")])
def test_profile_display_preserves_internal_cr_and_uses_normalized_size(tmp_path, raw, view):
    cfg = MemoryLibraryConfig(clone_dir=str(tmp_path), profile_path="profile.md", profile_max_chars=len(view))
    (tmp_path / "profile.md").write_bytes(raw)
    assert MemoryLibrary(cfg).profile_text() == view


def test_delegated_staleness_accepts_equivalent_raw_crlf_changes(tmp_path):
    target = tmp_path / "a.txt"
    original = b"one\rpart\r\ntwo\r\n"
    target.write_bytes(original)
    files = FileOps(tmp_path, 8000)
    texts = delegate_edit.read_inputs(files, ["a.txt"], 8000)
    _, proposal = delegate_edit.new_proposal(texts, [{"path": "a.txt", "old_text": "two", "new_text": "TWO"}],
                                             "key", "edit")
    changed = original.replace(b"\r\n", b"\n")
    target.write_bytes(changed)
    delegate_edit.apply(files, proposal)
    assert target.read_bytes() == changed.replace(b"two", b"TWO")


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


WRITE_ARGS = {"path": "categories/work/a.txt", "content": "one\r\ntwo\n", "summary": "replace"}


def _writable_library(tmp_path, monkeypatch, newline, db=None):
    """A writable memory library in tmp_path whose sync, git and push steps succeed without a remote, on a platform
    whose line separator is `newline`; WRITE_ARGS's file holds "old". Returns the library, the bytes a memory_write
    of WRITE_ARGS must put on disk, and the line its diff shows for the first line."""
    monkeypatch.setattr("harness.fileops.os.linesep", newline)
    target = tmp_path / WRITE_ARGS["path"]
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old\n")
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"], writes=True), db)
    _pushed_to_a_remote(tmp_path, library)
    expected_raw = WRITE_ARGS["content"].replace("\n", newline).encode()
    _, _, _, planned_raw = library._proposal("memory_write", WRITE_ARGS)
    assert planned_raw.encode() == expected_raw
    return library, expected_raw, "+one\r\n" if newline == "\r\n" else "+one\n"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_memory_owner_write_predicts_platform_write_bytes_and_view(tmp_path, monkeypatch, newline):
    """The owner's save writes the bytes its proposal planned, and the proposal's diff shows them as a read does. The
    save takes the ordinary write path, so this holds on every platform."""
    library, expected_raw, expected_line = _writable_library(tmp_path, monkeypatch, newline)
    _, rel, before, after = library._proposal("memory_write", WRITE_ARGS)
    assert expected_line in library._diff(rel, before, after)
    asyncio.run(library.owner_write(WRITE_ARGS["path"], WRITE_ARGS["content"], WRITE_ARGS["summary"]))
    assert (tmp_path / WRITE_ARGS["path"]).read_bytes() == expected_raw


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@needs_pinned_dirs
def test_memory_write_proposal_predicts_platform_write_bytes_and_view(tmp_path, monkeypatch, newline):
    """An approved memory_write's card shows the planned bytes as a read does, and the write puts exactly those bytes
    on disk."""
    approval = {}
    db = SimpleNamespace(sessions=SimpleNamespace(approval_for_exact_call=lambda *a: approval))
    library, expected_raw, expected_line = _writable_library(tmp_path, monkeypatch, newline, db)

    async def check():
        detail, _, binding = await library.preview_bound("memory_write", WRITE_ARGS)
        assert expected_line in detail
        approval.update(status="approved", detail=detail, binding=binding)
        await library.apply("memory_write", WRITE_ARGS, "session", "call")
        assert (tmp_path / WRITE_ARGS["path"]).read_bytes() == expected_raw

    asyncio.run(check())


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_memory_write_no_change_is_a_normalized_view_decision(tmp_path, monkeypatch, newline):
    monkeypatch.setattr("harness.fileops.os.linesep", newline)
    target = tmp_path / "categories/work/a.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"one\r\ntwo\r\n")
    library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))
    with pytest.raises(ToolError, match="makes no difference"):
        library._proposal("memory_write", {"path": "categories/work/a.txt", "content": "one\ntwo\n",
                                          "summary": "no change"})


@pytest.mark.parametrize("kind", ["profile", "category"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_memory_write_size_and_error_measure_the_resulting_read_view(tmp_path, monkeypatch, kind, newline):
    monkeypatch.setattr("harness.fileops.os.linesep", newline)
    cfg = MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"], profile_path="profile.md")
    library = MemoryLibrary(cfg)
    path = "profile.md" if kind == "profile" else "categories/work/a.txt"
    limit = cfg.profile_max_chars if kind == "profile" else MAX_FILE_CHARS
    content = "A\r\n" + "x" * (limit - 2)
    args = {"path": path, "content": content, "summary": "replace"}
    if newline == "\n":
        _, _, _, raw = library._proposal("memory_write", args)
        assert raw == content
        assert len(raw.replace("\r\n", "\n")) == limit
        args["content"] += "x"
    with pytest.raises(ToolError, match=f"would be {limit + 1} characters; the limit is {limit}"):
        library._proposal("memory_write", args)


@pytest.mark.parametrize("content, count", [("one\r\ntwo\r", 8), ("one\r\r\ntwo\r\n", 9)])
def test_write_file_character_report_measures_the_read_view(tmp_path, content, count):
    files = FileOps(tmp_path, 8000)
    assert files.write_file("a.txt", content) == f"wrote {count} characters to a.txt"
    assert (tmp_path / "a.txt").read_bytes() == content.encode()
