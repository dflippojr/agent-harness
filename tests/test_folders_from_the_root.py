"""The file tools make missing folders one by one from the opened workspace, whatever a name on the way becomes."""

from __future__ import annotations

import base64
import os
import shutil
import stat
from pathlib import Path

import pytest

from harness import delegate_edit, fileops
from harness.fileops import FileOps, ToolError, write_text_within
from harness_modules.images.service import ImageService
from mac_runner_support import harness_runner
from test_fileops_checked_open import _dir_link

SESSION = "0123456789"


@pytest.fixture
def ws(tmp_path) -> Path:
    path = fileops.resolve_path(tmp_path) / "workspaces" / SESSION
    (path / "sub").mkdir(parents=True)
    return path


@pytest.fixture
def outside(tmp_path) -> Path:
    path = fileops.resolve_path(tmp_path) / "outside"
    path.mkdir()
    return path


def swap(ws: Path, target: Path) -> None:
    """ws/sub becomes a link to `target`; the folder that was there goes on as ws/aside."""
    (ws / "sub").rename(ws / "aside")
    _dir_link(ws / "sub", target)


def tree(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


def nothing_in(outside: Path) -> None:
    """Without dir_fd (Windows) folders are made by their path, so only files are looked for there."""
    assert [p for p in outside.rglob("*") if fileops._DIR_FD or not p.is_dir()] == []


def before(monkeypatch, owner, name: str, act) -> list:
    """Run `act` once, right before the first call of `owner`.`name`; the returned list is filled once it ran."""
    real, ran = getattr(owner, name), []

    def held(*args, **kwargs):
        if not ran:
            ran.append(True)
            act()
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, held)
    return ran


def edit(ws: Path) -> None:
    FileOps(ws, 8000).edit_file("sub/new/deep/a.txt", "old", "new")


def put_file(ws: Path) -> None:
    runner = harness_runner.Executor(ws.parent, [], None, ws.parent.parent)
    try:
        runner.handle("r1", "put_file", {"session": SESSION, "path": "sub/new/deep/a.txt",
                                         "content_b64": base64.b64encode(b"new").decode()})
    except harness_runner.OpError as e:
        assert e.kind == "tool"
        raise ToolError(str(e)) from None


def picture(ws: Path) -> None:
    files, name, made = FileOps(ws, 8000), "sub/new/deep/a.txt", ws.parent.parent / "made.png"
    made.write_bytes(b"new")
    ImageService._save(files, files.resolve(name), name, made)


def delegated(ws: Path) -> None:
    files, name = FileOps(ws, 8000), "sub/new/deep/a.txt"
    _, proposal = delegate_edit.new_proposal({name: "old\n"}, [{"path": name, "old_text": "old", "new_text": "new"}],
                                             "k", "one")
    delegate_edit.apply(files, proposal)


CALLERS = {
    "write_file": lambda ws: FileOps(ws, 8000).write_file("sub/new/deep/a.txt", "new"),
    "edit_file": edit, "put_file": put_file, "generate_image": picture, "delegate_edit": delegated,
}


@pytest.mark.parametrize("caller", CALLERS)
def test_a_link_put_there_before_the_folders_are_made_leads_no_caller_out(ws, outside, monkeypatch, caller):
    if caller in ("edit_file", "delegate_edit"):
        (ws / "sub" / "new" / "deep").mkdir(parents=True)
        (ws / "sub" / "new" / "deep" / "a.txt").write_bytes(b"old\n")
    ran = before(monkeypatch, FileOps, "write_replacing", lambda: swap(ws, outside))
    with pytest.raises(ToolError, match="path escapes the workspace: sub/new/deep/a.txt"):
        CALLERS[caller](ws)
    assert ran
    nothing_in(outside)


def test_a_link_put_there_before_the_folders_are_made_leads_no_text_write_out(ws, outside, monkeypatch):
    real = fileops._resolved

    def resolved_then_swapped(p, shown):
        found = real(p, shown)
        swap(ws, outside)
        return found
    monkeypatch.setattr(fileops, "_resolved", resolved_then_swapped)
    with pytest.raises(ToolError, match="is outside"):
        write_text_within(ws, ws / "sub" / "new" / "deep" / "a.txt", "new")
    nothing_in(outside)


def test_a_link_in_place_of_the_workspace_is_not_followed(ws, outside):
    files = FileOps(ws, 8000)
    target = files.resolve("sub/new/a.txt")
    ws.rename(ws.parent / "aside")
    _dir_link(ws, outside)
    with pytest.raises(ToolError, match="path escapes the workspace: sub/new/a.txt"):
        files.write_replacing(target, "sub/new/a.txt", b"new")
    nothing_in(outside)


def test_a_new_file_that_is_not_in_the_workspace_is_refused_before_it_has_content(ws, outside, monkeypatch):
    real, written = os.open, []

    def open_(path, flags, *args, **kwargs):
        if flags & os.O_CREAT:
            (ws / "sub").rename(outside / "sub")
        return real(path, flags, *args, **kwargs)
    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(fileops, "_write_all", lambda _fd, data: written.append(data))
    with pytest.raises(ToolError if fileops._DIR_FD else FileNotFoundError):    # by its path there is no such folder
        FileOps(ws, 8000).write_file("sub/a.txt", "new")
    assert written == [] and tree(outside) == ["sub"]


@pytest.mark.parametrize("then", ["a folder", "nothing"])
def test_a_link_that_is_gone_when_it_is_looked_at_was_a_link(ws, outside, monkeypatch, then):
    files = FileOps(ws, 8000)
    target = files.resolve("sub/new/a.txt")
    swap(ws, outside)
    real, looked = os.stat, []

    def stat_(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == "sub" and not looked:
            looked.append(path)
            (ws / "sub").unlink()
            if then == "a folder":
                (ws / "sub").mkdir()
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "stat", stat_)
    with pytest.raises(ToolError, match="path escapes the workspace: sub/new/a.txt"):
        files.write_replacing(target, "sub/new/a.txt", b"new")
    assert looked or not fileops._DIR_FD
    nothing_in(outside)


@pytest.mark.parametrize("call", range(4))
def test_a_link_put_there_right_before_any_folder_is_made_leads_nothing_out(ws, outside, monkeypatch, call):
    """The write may go on in the folder it has open, which is still in the workspace, or be refused."""
    real, calls = os.mkdir, []

    def mkdir(path, *args, **kwargs):
        if len(calls) == call:
            calls.append(path)
            monkeypatch.setattr(os, "mkdir", real)
            swap(ws, outside)
        else:
            calls.append(path)
        return real(path, *args, **kwargs)
    files = FileOps(ws, 8000)
    target = files.resolve("sub/1/2/3/4/a.txt")
    monkeypatch.setattr(os, "mkdir", mkdir)
    try:
        files.write_replacing(target, "sub/1/2/3/4/a.txt", b"new")
    except ToolError as e:
        assert str(e) == "path escapes the workspace: sub/1/2/3/4/a.txt"
    else:
        assert (ws / "aside" / "1" / "2" / "3" / "4" / "a.txt").read_bytes() == b"new"
    assert len(calls) == call + 1
    nothing_in(outside)


@pytest.mark.parametrize("write", ["write_replacing", "write_text_within"])
def test_no_temporary_file_is_outside_at_any_moment(ws, outside, monkeypatch, write):
    """The nested folders are there on both sides of the link; the look outside comes right after each file is made."""
    for folder in (ws / "sub", outside):
        (folder / "new" / "deep").mkdir(parents=True)
    real, seen = os.open, []

    def look(path, flags, *args, **kwargs):
        fd = real(path, flags, *args, **kwargs)
        if flags & os.O_CREAT:
            seen.extend(p for p in tree(outside) if p not in ("new", "new/deep"))
        return fd
    before(monkeypatch, fileops, "_replace_within", lambda: swap(ws, outside))
    monkeypatch.setattr(os, "open", look)
    files, target = FileOps(ws, 8000), ws / "sub" / "new" / "deep" / "a.txt"
    with pytest.raises(ToolError, match="escapes the workspace|is outside"):
        if write == "write_replacing":
            files.write_replacing(target, "sub/new/deep/a.txt", b"new")
        else:
            write_text_within(ws, target, "new")
    assert tree(outside) == ["new", "new/deep"]
    if fileops._DIR_FD:
        assert seen == []


def test_folders_through_links_that_were_there_before_are_made_where_they_lead(ws):
    (ws / "real").mkdir()
    _dir_link(ws / "sub" / "alias", ws / "real")
    files = FileOps(ws, 8000)
    assert files.write_file("sub/alias/new/deep/a.txt", "one") == "wrote 3 characters to real/new/deep/a.txt"
    files.edit_file("sub/alias/new/deep/a.txt", "one", "two")
    written = write_text_within(ws, ws / "sub" / "alias" / "other" / "b.txt", "three")
    assert written == ws / "real" / "other" / "b.txt" and written.read_text(encoding="utf-8") == "three"
    assert (ws / "real" / "new" / "deep" / "a.txt").read_text(encoding="utf-8") == "two"
    (ws / "gone").mkdir()
    _dir_link(ws / "later", ws / "gone")
    (ws / "gone").rmdir()   # the link leads to a place in the workspace where nothing is yet
    files.write_file("later/new/c.txt", "four")
    assert (ws / "gone" / "new" / "c.txt").read_text(encoding="utf-8") == "four"


@pytest.mark.parametrize("write", ["write_file", "write_text_within"])
def test_a_folder_another_writer_makes_at_the_same_moment_is_used(ws, monkeypatch, write):
    real = os.mkdir

    def mkdir(path, *args, **kwargs):
        real(path, *args, **kwargs)     # the other writer's
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "mkdir", mkdir)
    if write == "write_file":
        FileOps(ws, 8000).write_file("sub/new/deep/a.txt", "x")
    else:
        write_text_within(ws, ws / "sub" / "new" / "deep" / "a.txt", "x")
    assert tree(ws) == ["sub", "sub/new", "sub/new/deep", "sub/new/deep/a.txt"]


@pytest.mark.parametrize("name", ["sub/file/a.txt", "sub/file/new/deep/a.txt"])
def test_a_file_where_a_folder_should_be_is_said(ws, name):
    (ws / "sub" / "file").write_bytes(b"mine")
    with pytest.raises(ToolError) as error:
        FileOps(ws, 8000).write_file(name, "x")
    assert str(error.value) == f"{name} was not written: a file is where one of its folders should be"
    with pytest.raises((FileExistsError, NotADirectoryError)):
        write_text_within(ws, ws / name, "x")
    assert tree(ws) == ["sub", "sub/file"] and (ws / "sub" / "file").read_bytes() == b"mine"


@pytest.mark.parametrize("by_path", [False, True])
def test_a_workspace_that_is_gone_is_not_made_again(ws, monkeypatch, by_path):
    if by_path:     # as on Windows
        monkeypatch.setattr(fileops, "_DIR_FD", False)
    files = FileOps(ws, 8000)
    target = files.resolve("sub/new/a.txt")
    shutil.rmtree(ws)
    with pytest.raises(ToolError, match="sub/new/a.txt was not written: the workspace is gone"):
        files.write_replacing(target, "sub/new/a.txt", b"x")
    with pytest.raises(ToolError, match="was not written: its folder .* is gone"):
        write_text_within(ws, target, "x")
    assert not ws.exists()


def test_a_workspace_removed_right_before_the_write_is_not_made_again(ws, monkeypatch):
    files = FileOps(ws, 8000)
    target = files.resolve("sub/new/a.txt")
    before(monkeypatch, fileops, "_replace_within", lambda: shutil.rmtree(ws))
    if fileops._DIR_FD:     # without it the folders are made by their path, the workspace's too
        with pytest.raises(ToolError, match="sub/new/a.txt was not written: the workspace is gone"):
            files.write_replacing(target, "sub/new/a.txt", b"x")
        assert not ws.exists()


def test_new_folders_get_the_rights_any_new_folder_gets(ws):
    FileOps(ws, 8000).write_file("sub/new/deep/a.txt", "x")
    (ws / "plain").mkdir()
    rights = {stat.S_IMODE(p.stat().st_mode) for p in (ws / "plain", ws / "sub" / "new", ws / "sub" / "new" / "deep")}
    assert len(rights) == 1


def test_a_folder_that_can_be_entered_but_not_listed_is_passed(ws):
    if fileops._O_PATH:     # elsewhere it can't be opened, and Windows has no such folder
        (ws / "sub").chmod(0o300)
    try:
        FileOps(ws, 8000).write_file("sub/new/a.txt", "x")
        assert (ws / "sub" / "new" / "a.txt").read_bytes() == b"x"
    finally:
        (ws / "sub").chmod(0o700)


def test_a_finished_folder_is_moved_into_one_that_can_be_entered_but_not_listed(ws):
    if fileops._O_PATH:     # as above
        made, files = ws.parent / "made", FileOps(ws, 8000)
        made.mkdir()
        (ws / "sub").chmod(0o300)
        try:
            files.move_in(made, ws / "sub" / "new" / "here")
            assert (ws / "sub" / "new" / "here").is_dir() and not made.exists()
        finally:
            (ws / "sub").chmod(0o700)


@pytest.mark.parametrize("use", ["write_replacing", "move_in"])
@pytest.mark.parametrize("name", ["sub/new/deep/a.txt", "sub/link/new/a.txt", "sub/file/new/a.txt"])
def test_every_folder_opened_on_the_way_is_closed(ws, outside, monkeypatch, name, use):
    _dir_link(ws / "sub" / "link", outside)
    (ws / "sub" / "file").write_bytes(b"")
    (ws.parent / "made").mkdir()
    real_open, real_close, opened = os.open, os.close, []

    def open_(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def close(fd):
        opened.remove(fd)
        real_close(fd)
    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "close", close)
    try:
        if use == "move_in":
            FileOps(ws, 8000).move_in(ws.parent / "made", ws / name)
        else:
            FileOps(ws, 8000).write_replacing(ws / name, name, b"x")
    except ToolError:
        pass
    assert opened == []
    nothing_in(outside)
