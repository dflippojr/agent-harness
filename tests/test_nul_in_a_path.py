"""A path with a NUL character names no file: every file tool answers with a tool error, here and on a runner."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from harness import delegate_edit
from harness.fileops import FILE_TOOLS, FileOps, ToolError, write_text_within
from harness.llm import Completion
from harness.manager import Manager
from mac_runner_support import harness_runner
from test_phase4 import FakeRunner, Script, executor, fast_hub, mac_cfg, settle  # noqa: F401 - fast_hub is a fixture
from test_phase6 import call, events, image_manager

NUL = "new/a\0b.txt"
SESSION = "0123456789"
ARGS = {
    "list_files": {"path": NUL}, "read_file": {"path": NUL}, "search": {"pattern": "x", "path": NUL},
    "write_file": {"path": NUL, "content": "x"}, "edit_file": {"path": NUL, "old_text": "x", "new_text": "y"},
}


def said(error) -> str:
    text = str(error.value)
    assert "NUL character" in text and "\0" not in text
    return text


def test_every_file_tool_is_tried_here():
    assert set(ARGS) == set(FILE_TOOLS)


@pytest.mark.parametrize("name", FILE_TOOLS)
def test_a_file_tool_refuses_it(tmp_path, name):
    with pytest.raises(ToolError) as error:
        getattr(FileOps(tmp_path, 8000), name)(**ARGS[name])
    assert str(tmp_path) not in said(error) and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("use", [
    lambda files: files.target(NUL), lambda files: files.direct(NUL, "why"), lambda files: files.write_bytes(NUL, b"x"),
    lambda files: delegate_edit.read_inputs(files, [NUL], 1000)])
def test_what_the_tools_are_made_of_refuses_it(tmp_path, use):
    with pytest.raises(ToolError) as error:
        use(FileOps(tmp_path, 8000))
    assert str(tmp_path) not in said(error) and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", [NUL, "a\0b/c.txt"])
def test_a_text_write_names_the_whole_path_it_was_given(tmp_path, name):
    target = Path("w") / name
    with pytest.raises(ToolError) as error:
        write_text_within(tmp_path, target, "x")
    assert said(error).startswith(f"the path {ascii(str(target))} has a NUL") and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("op, params", [
    *(("file", {"name": name, "args": ARGS[name]}) for name in FILE_TOOLS),
    *(("file", {"name": name, "args": ARGS[name], "direct": True}) for name in FILE_TOOLS),
    ("put_file", {"path": NUL, "content_b64": base64.b64encode(b"x").decode()}),
    ("git_clone", {"url": "https://example.com/a/b.git", "dest": NUL}),
    ("git_clone", {"url": "https://example.com/a/b.git", "dest": NUL, "direct": True})])
def test_a_runner_answers_with_a_tool_error(tmp_path, op, params):
    runner = harness_runner.Executor(tmp_path / "workspaces", [], None, tmp_path)
    with pytest.raises(harness_runner.OpError) as error:
        runner.handle("r1", op, {"session": SESSION, **params})
    assert said(error) and error.value.kind == "tool"


@pytest.mark.parametrize("name", [*FILE_TOOLS, "generate_image", "git_clone"])
def test_the_session_goes_on(tmp_path, name):
    args = {"generate_image": {"prompt": "an icon", "filename": NUL},
            "git_clone": {"url": "https://example.com/a/b.git", "dest": NUL}}.get(name) or ARGS[name]
    steps = [Completion(tool_calls=[call(name, 0, **args)]), Completion(content="went on")]

    async def body() -> tuple[str, list[str]]:
        m, _, _ = image_manager(tmp_path, steps=steps)
        await m.start(maintenance=False)
        try:
            sid = m.create("go")["id"]
            for _ in range(1500):
                row = m.db.sessions.get_session(sid)
                if row["status"] in ("done", "failed", "waiting_approval"):
                    break
                await asyncio.sleep(0.02)
            return row["status"], [e["output"] for e in events(m, sid, "tool_result")]
        finally:
            await m.stop()
    status, results = asyncio.run(body())
    assert status == "done" and len(results) == 1 and "\0" not in results[0], results
    assert "NUL character" in results[0] or "control character" in results[0]    # the second from the approval's check


def test_a_session_on_a_runner_goes_on(tmp_path):
    steps = [Completion(tool_calls=[call(name, i, **ARGS[name])]) for i, name in enumerate(FILE_TOOLS)]

    async def body() -> tuple[dict, list[str], list[str]]:
        m = Manager(mac_cfg(tmp_path), chat=Script([*steps, Completion(content="went on")]))
        runner = FakeRunner(m.hub, executor(tmp_path, [])).start()
        await m.start(maintenance=False)
        try:
            row = await settle(m, m.create("go", project="mac-scratch")["id"])
            return row, [e["output"] for e in events(m, row["id"], "tool_result")], runner.seen_ops
        finally:
            await runner.stop()
            await m.stop()
    row, results, ops = asyncio.run(body())
    assert (row["status"], row["answer"]) == ("done", "went on") and "file" in ops
    assert len(results) == len(FILE_TOOLS)
    assert all("NUL character" in r or "control character" in r for r in results), results


def test_no_picture_is_made_for_it(tmp_path):
    """For a runner's session too: the name is refused before the job starts, which takes minutes."""
    sent: list[str] = []

    async def put_bytes(name: str, _data: bytes) -> None:
        sent.append(name)

    async def body(**where) -> list[dict]:
        m, _, _ = image_manager(tmp_path)
        await m.start(maintenance=False)
        try:
            with pytest.raises(ToolError) as error:
                await m.images.call("generate_image", {"prompt": "an icon", "filename": NUL}, **where)
            said(error)
            return m.images.db.list_images()
        finally:
            await m.stop()
    (tmp_path / "ws").mkdir()
    assert asyncio.run(body(put_bytes=put_bytes)) == [] and sent == []
    assert asyncio.run(body(workspace_root=Path(tmp_path / "ws"))) == []
