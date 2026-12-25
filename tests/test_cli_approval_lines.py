"""The final CLI approval consumer preserves LF rows and visibly escapes file content (#1105 owner card)."""

import asyncio

import pytest

from harness import cli, delegate_edit
from harness.config import MemoryLibraryConfig
from harness.fileops import FileOps
from harness_modules.memory_library.service import MemoryLibrary
from test_daemon import needs_pinned_dirs


@pytest.fixture(params=["direct", "delegated", pytest.param("memory", marks=needs_pinned_dirs)])
def approval(tmp_path, request):
    path = "categories/work/a.txt"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    files = FileOps(tmp_path, 8000)

    def make(content, old, new):
        target.write_bytes(content.encode("utf-8"))
        args = {"path": path, "old_text": old, "new_text": new}
        if request.param == "direct":
            detail = files.preview_diff("edit_file", args)
            tool = "edit_file"
        elif request.param == "delegated":
            texts = delegate_edit.read_inputs(files, [path], 8000)
            patch_id, proposal = delegate_edit.new_proposal(texts, [args], "key", "edit")
            detail = delegate_edit.preview(files, proposal)
            tool, args = "apply_delegated_edit", {"patch_id": patch_id}
        else:
            library = MemoryLibrary(MemoryLibraryConfig(clone_dir=str(tmp_path), categories=["work"]))

            async def no_refresh(*args):
                pass

            library._refresh = no_refresh
            args["summary"] = "edit"
            detail, _ = asyncio.run(library.preview("memory_edit", args))
            tool = "memory_edit"
        return {"id": "a-1", "tool": tool, "reason": "review", "args": args, "detail": detail}

    return make


def render(data, capsys):
    cli._print_approval_request(data)
    output = capsys.readouterr().out
    # Assert the rendered diff, not copies of OLD/NEW in the JSON arguments above it.
    return output[output.index("    --- a/"):]


def test_five_row_form_feed_approval_shows_old_and_new(approval, capsys):
    prefix = "part\f" * 90
    data = approval(prefix + "OLD\n", "OLD", "NEW")
    diff = data["detail"][data["detail"].index("--- a/"):]
    assert len(diff.split("\n")) == 5
    output = render(data, capsys)
    escaped = "part\\f" * 90
    assert f"    -{escaped}OLD\n" in output
    assert f"    +{escaped}NEW\n" in output
    assert "more lines" not in output
    assert "\f" not in output


def test_literal_cr_removal_is_visible_without_second_normalization(approval, capsys):
    data = approval("one\r\r\ntwo\r\n", "one\r", "one")
    output = render(data, capsys)
    assert "    -one\\r\n    +one\n" in output
    assert "\r" not in output


@pytest.mark.parametrize("separator, escaped", [("\u2028", "\\u2028"), ("\u2029", "\\u2029")])
def test_unicode_line_separators_remain_inside_visible_rows(approval, capsys, separator, escaped):
    output = render(approval(f"one{separator}OLD\n", "OLD", "NEW"), capsys)
    assert f"    -one{escaped}OLD\n    +one{escaped}NEW\n" in output
    assert separator not in output


@pytest.mark.parametrize("separator, escaped", [
    ("\v", "\\v"), ("\x1c", "\\x1c"), ("\x1d", "\\x1d"), ("\x1e", "\\x1e"), ("\x85", "\\x85"),
])
def test_other_control_separators_are_visible_data(approval, capsys, separator, escaped):
    output = render(approval(f"one{separator}OLD\n", "OLD", "NEW"), capsys)
    assert f"    -one{escaped}OLD\n    +one{escaped}NEW\n" in output
    assert separator not in output


def test_real_lf_rows_determine_the_approval_cap(approval, capsys):
    content = "".join(f"part\fOLD{n}\n" for n in range(39))
    data = approval(content, content, content.replace("OLD", "NEW"))
    remaining = len(data["detail"].split("\n")) - 80
    assert remaining > 0
    output = render(data, capsys)
    assert f"    ... ({remaining} more lines)\n" in output
    assert "    -part\\fOLD0\n" in output
    assert "    +part\\fNEW0\n" in output


def test_literal_backslash_and_escaped_cr_remain_distinguishable(approval, capsys):
    data = approval("one\\r\n", "\\r", "\r")
    output = render(data, capsys)
    assert "    -one\\\\r\n    +one\\r\n" in output


@pytest.mark.parametrize("char, shown", [("\u202e", "\\u202e"), ("\u2066", "\\u2066"), ("\u200b", "\\u200b"),
                                         ("\x1b", "\\x1b"), ("\ufeff", "\\ufeff"), ("\U000e0041", "\\U000e0041")])
def test_a_character_that_does_not_show_is_written_out_everywhere_on_the_request(capsys, char, shown):
    cli._print_approval_request({"id": "a-1", "tool": f"to{char}ol", "reason": f"rea{char}son",
                                 "args": {"content": f"x{char}y"}, "detail": f"--- a/f\n+++ b/f\n+x{char}y"})
    output = capsys.readouterr().out
    for color in (cli.RESET, cli.YELLOW, cli.BOLD):
        output = output.replace(color, "")
    assert char not in output
    assert output.count(shown) >= 3
