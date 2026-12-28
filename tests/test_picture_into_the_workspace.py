"""generate_image saves the picture in the workspace once it is made, minutes after it was asked for. What the agent's
commands change on its way meanwhile never leads it to another place."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import stat
from pathlib import Path

import pytest

from harness import fileops
from harness.config import Project
from harness.fileops import MAX_PUT_BYTES, FileOps
from harness.llm import Completion
from harness.policy import Policy
from harness.tools import ToolError
from harness_modules.images.service import workspace_png_name
from test_fileops_checked_open import _dir_link
from test_phase6 import PNG, call, events, image_manager


def save(tmp_path: Path, ws: Path, filename: str, meanwhile=lambda: None, picture: bytes | None = None) -> str:
    """The tool's answer for a picture of this name; `meanwhile` runs while the job does."""
    async def body() -> str:
        m, _, _ = image_manager(tmp_path)
        await m.start(maintenance=False)
        real = m.images.wait

        async def wait(job_id: str, *args, **kwargs):
            done = await real(job_id, *args, **kwargs)
            if picture is not None:
                m.images.path(done).write_bytes(picture)
            meanwhile()
            return done
        m.images.wait = wait
        try:
            return await m.images.call("generate_image", {"prompt": "an icon", "filename": filename}, workspace_root=ws)
        finally:
            await m.stop()
    return asyncio.run(body())


@pytest.fixture
def ws(tmp_path) -> Path:
    path = tmp_path / "ws"
    path.mkdir()
    return path


@pytest.fixture
def outside(tmp_path) -> Path:
    path = tmp_path / "outside"
    path.mkdir()
    (path / "icon.png").write_bytes(b"theirs")
    return path


def contents(folder: Path) -> dict[str, bytes | None]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() else None for p in folder.rglob("*")}


def refused(tmp_path: Path, ws: Path, filename: str, meanwhile) -> None:
    with pytest.raises(ToolError) as error:
        save(tmp_path, ws, filename, meanwhile)
    said = str(error.value)
    assert "was not saved in the workspace" in said and "Images screen" in said and str(tmp_path) not in said


@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("filename", ["assets/icon.png", "assets/new/deep/icon.png"])
def test_a_folder_that_becomes_a_link_does_not_lead_the_picture_out(tmp_path, ws, outside, filename, there):
    if there:
        (ws / "assets").mkdir()

    def link() -> None:
        if there:
            (ws / "assets").rename(ws / "before")
        _dir_link(ws / "assets", outside)
    refused(tmp_path, ws, filename, link)
    assert contents(outside) == {"icon.png": b"theirs"}


@pytest.mark.parametrize("name", ["icon.png", "none.png"])
def test_a_file_that_becomes_a_link_does_not_lead_the_picture_out(tmp_path, ws, outside, name):
    refused(tmp_path, ws, "icon.png", lambda: (ws / "icon.png").symlink_to(outside / name))
    assert contents(outside) == {"icon.png": b"theirs"}
    assert (ws / "icon.png").is_symlink()


def test_a_folder_that_becomes_a_link_does_not_lead_the_picture_to_another_one_of_the_workspace(tmp_path, ws):
    (ws / "other").mkdir()
    refused(tmp_path, ws, "assets/icon.png", lambda: _dir_link(ws / "assets", ws / "other"))
    assert contents(ws / "other") == {}


def test_the_picture_is_saved_in_new_folders_and_over_an_older_one(tmp_path, ws):
    assert save(tmp_path / "1", ws, "a/b/icon").startswith("Saved a/b/icon.png (")
    icon = ws / "a" / "b" / "icon.png"
    assert contents(ws) == {"a": None, "a/b": None, "a/b/icon.png": PNG}
    icon.write_bytes(b"an older picture, longer than the new one" * 100)
    icon.chmod(0o640)
    mode = stat.S_IMODE(icon.stat().st_mode)
    save(tmp_path / "2", ws, "a/b/icon.png")
    assert contents(ws) == {"a": None, "a/b": None, "a/b/icon.png": PNG}
    assert stat.S_IMODE(icon.stat().st_mode) == mode


def test_another_name_of_the_older_picture_keeps_it(tmp_path, ws):
    (ws / "icon.png").write_bytes(b"older")
    (ws / "copy.png").hardlink_to(ws / "icon.png")
    save(tmp_path, ws, "icon.png")
    assert contents(ws) == {"icon.png": PNG, "copy.png": b"older"}


def test_a_folder_that_was_a_link_inside_the_workspace_before_still_takes_the_picture(tmp_path, ws):
    (ws / "real").mkdir()
    _dir_link(ws / "assets", ws / "real")
    save(tmp_path, ws, "assets/icon.png")
    assert (ws / "real" / "icon.png").read_bytes() == PNG


def test_a_picture_larger_than_a_runner_takes_is_saved_here(tmp_path, ws):
    large = PNG + bytes(MAX_PUT_BYTES)
    save(tmp_path, ws, "large.png", picture=large)
    assert (ws / "large.png").read_bytes() == large


# ---------------------------------------------------------------- a rule judges the name that is written

def session(tmp_path: Path, filename: str, rules=(), meanwhile=lambda ws: None) -> tuple[str, str, Path]:
    """A whole session that asks for one picture: its status, what the tool said and its workspace."""
    steps = [Completion(tool_calls=[call("generate_image", 0, prompt="an icon", filename=filename)]),
             Completion(content="made it")]

    async def body() -> tuple[str, str, Path]:
        m, _, _ = image_manager(tmp_path, steps=steps)
        m.cfg.projects["p"] = Project(name="p", rules=list(rules))
        await m.start(maintenance=False)
        real, sid = m.images.wait, ""

        async def wait(job_id: str, *args, **kwargs):
            done = await real(job_id, *args, **kwargs)
            meanwhile(Path(m.db.sessions.get_session(sid)["workspace"]))
            return done
        m.images.wait = wait
        try:
            sid = m.create("make", project="p")["id"]
            for _ in range(1500):
                row = m.db.sessions.get_session(sid)
                if row["status"] in ("done", "failed", "waiting_approval"):
                    break
                await asyncio.sleep(0.02)
            said = [e["output"] for e in events(m, sid, "tool_result")]
            return row["status"], said[0] if said else "", Path(row["workspace"])
        finally:
            await m.stop()
    return asyncio.run(body())


@pytest.mark.parametrize("action", ["deny", "ask"])
@pytest.mark.parametrize("filename", ["protected/x.png", "/protected/x", "/workspace/protected/x.png", "/ protected/x.png",
                                      "\\ protected/x.png", "/workspace/ protected/x.png"])
def test_no_spelling_of_the_name_gets_past_a_rule_on_its_folder(tmp_path, filename, action):
    status, said, ws = session(tmp_path, filename, [{"tool": "generate_image", "path": "protected/**", "action": action}])
    assert not [p for p in ws.rglob("*.png")]
    assert status == "waiting_approval" or said.startswith(("Error", "Denied", "denied")), said


@pytest.mark.parametrize("action", ["deny", "ask"])
def test_a_rule_on_the_whole_name_covers_the_name_without_its_ending(tmp_path, action):
    status, _, ws = session(tmp_path, "assets/logo", [{"tool": "generate_image", "path": "assets/logo.png", "action": action}])
    assert not [p for p in ws.rglob("*.png")] and (status == "waiting_approval") == (action == "ask")


@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize("filename", ["a/b", "/a/b.png", "/workspace/a/b", "a\\b.PNG", " a/b ", "/workspace", "./a", "", "a/b/"])
def test_the_policy_judges_the_name_that_is_written(tmp_path, ws, filename, remote):
    name = workspace_png_name(filename)
    files = FileOps(ws, 8000, prefixes=())
    lands = files.rel(files.resolve(name))
    policy = Policy([{"tool": "generate_image", "path": lands, "action": "deny"}], remote=remote,
                    workspace_root=None if remote else ws)
    assert policy.decide("generate_image", {"filename": filename}).action == "deny"


@pytest.mark.parametrize("filename", ["/ protected/x.png", "\\ protected/x.png", "/workspace/ x.png"])
def test_a_name_that_would_be_read_in_two_ways_goes_to_no_runner(tmp_path, filename):
    sent = []

    async def put_bytes(name: str, data: bytes) -> None:
        sent.append(name)

    async def body() -> None:
        m, _, _ = image_manager(tmp_path)
        await m.start(maintenance=False)
        try:
            await m.images.call("generate_image", {"prompt": "an icon", "filename": filename}, put_bytes=put_bytes)
        finally:
            await m.stop()
    with pytest.raises(ToolError):
        asyncio.run(body())
    assert sent == []


# ---------------------------------------------------------------- what else can be there when the picture is made

@pytest.fixture(params=["as this Python does", "as Python 3.13 does"])
def loops(request, monkeypatch):
    """Up to Python 3.12 `Path.resolve` raises for links that lead in a circle; later it gives the path back."""
    if request.param != "as this Python does":
        monkeypatch.setattr(fileops, "resolve_path", lambda p: Path(os.path.realpath(p)))


class WindowsError1921(OSError):
    """What `os.stat` raises on Windows for a link in a circle: a number of Windows' own, and as errno only EINVAL."""

    def __init__(self, path):
        super().__init__(errno.EINVAL, "The name of the file cannot be resolved by the system", str(path))
        self.winerror = 1921


@pytest.fixture(params=["with its number", "with another number"])
def windows(request, monkeypatch):
    """Links in a circle as Windows reports them, with a Python that gives their path back; also with an error that nobody
    knows, where only the link that is still there tells. A name through such a link is a missing path there."""
    real = os.stat

    def stat(path, *args, **kwargs):
        try:
            return real(path, *args, **kwargs)
        except OSError as e:
            if e.errno != errno.ELOOP:
                raise
        if not os.path.islink(path):
            raise FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", str(path))
        error = WindowsError1921(path)
        if request.param != "with its number":
            error.winerror = 1
        raise error
    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(fileops, "resolve_path", lambda p: Path(os.path.realpath(p)))


@pytest.mark.parametrize("name", ["l", "l/x", "a", "a/x"])
def test_a_circle_is_refused_as_windows_reports_it(tmp_path, ws, windows, name):
    for link, to in (("l", "l"), ("a", "b"), ("b", "a")):
        os.symlink(to, ws / link)
    with pytest.raises(ToolError, match="lead in a circle") as error:
        FileOps(ws, 8000).write_file(name, "x")
    assert str(tmp_path) not in str(error.value)
    assert os.readlink(ws / "l") == "l" and FileOps(ws, 8000).list_files() == "(empty directory)"


def test_other_links_go_on_as_before_as_windows_reports_circles(ws, windows):
    (ws / "folder").mkdir()
    os.symlink("missing", ws / "to a missing file")
    os.symlink("folder", ws / "to a folder", target_is_directory=True)
    files = FileOps(ws, 8000)
    os.symlink("missing folder", ws / "to a missing folder", target_is_directory=True)
    files.write_file("to a missing file", "one")
    files.write_file("to a missing folder/new", "three")
    files.write_file("to a folder/new", "two")
    assert (ws / "missing").read_text() == "one" and (ws / "folder" / "new").read_text() == "two"
    assert (ws / "missing folder" / "new").read_text() == "three"


def test_a_path_that_can_not_be_looked_at_for_another_reason_is_resolved(ws, monkeypatch):
    """A junction in a circle is no link for Python, so there the number tells; without either, nothing is refused here."""
    raised = OSError(errno.EINVAL, "no")
    monkeypatch.setattr(os, "stat", lambda *_args, **_kwargs: (_ for _ in ()).throw(raised))
    monkeypatch.setattr(fileops, "resolve_path", lambda p: p)
    assert fileops._resolved(ws / "x", "x") == ws / "x"
    raised.winerror = 1921
    with pytest.raises(ToolError, match="x lead in a circle"):
        fileops._resolved(ws / "x", "x")


@pytest.mark.parametrize("filename", ["l/x.png", "l.png"])
def test_links_in_a_circle_are_refused_and_the_session_goes_on(tmp_path, loops, filename):
    status, said, ws = session(tmp_path, filename, meanwhile=lambda ws: os.symlink(
        filename.split("/")[0], ws / filename.split("/")[0]))
    assert status == "done" and "was not saved in the workspace" in said and str(tmp_path) not in said


@pytest.mark.parametrize("use", [lambda f: f.read_file("l/x"), lambda f: f.write_file("l/x", "x"),
                                 lambda f: f.write_file("l", "x"), lambda f: f.edit_file("l", "a", "b"),
                                 lambda f: f.list_files("l"), lambda f: f.search("x", "l")])
def test_the_file_tools_refuse_links_in_a_circle(tmp_path, ws, loops, use):
    os.symlink("l", ws / "l")
    with pytest.raises(ToolError) as error:
        use(FileOps(ws, 8000))
    assert str(tmp_path) not in str(error.value)


def test_links_in_a_circle_are_left_out_of_a_listing_and_a_search(ws, loops):
    os.symlink("l", ws / "l")
    (ws / "text").write_text("found", encoding="utf-8")
    files = FileOps(ws, 8000)
    assert files.list_files() == "text" and files.search("found") == "text:1: found"
    assert fileops.open_inside(ws, "l/x") is None


def test_a_file_where_a_folder_is_needed_is_named_as_the_tool_knows_it(tmp_path, ws):
    with pytest.raises(ToolError) as error:
        save(tmp_path, ws, "a/b/x.png", lambda: (ws / "a").write_text("theirs", encoding="utf-8"))
    assert "a/b/x.png" in str(error.value) and "file" in str(error.value) and str(tmp_path) not in str(error.value)
    with pytest.raises(ToolError) as error:
        FileOps(ws, 8000).write_file("a/b", "x")
    assert str(tmp_path) not in str(error.value)
    assert contents(ws) == {"a": b"theirs"}


def test_a_workspace_that_was_removed_meanwhile_is_not_made_again(tmp_path, ws):
    with pytest.raises(ToolError) as error:
        save(tmp_path, ws, "n/x.png", lambda: shutil.rmtree(ws))
    assert not ws.exists() and str(tmp_path) not in str(error.value)
