"""The host's small readers of workspace files (the run's file digests, the repository map, the guidance file) read
nothing through a link that leads out of the workspace, also when it appears while they work."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from host_git import needs_host_git

from harness import fileops, repomap, state, workspace_guidance

pytestmark = needs_host_git        # for its links and pipes; the readers themselves run everywhere
OUTSIDE = "def kept_outside():\n    pass\n"


@pytest.fixture
def ws(tmp_path) -> Path:
    for folder, text in (("ws", "def mine():\n    pass\n"), ("outside", OUTSIDE)):
        (tmp_path / folder / "a").mkdir(parents=True)
        for name in ("a/f.py", "AGENTS.md"):
            (tmp_path / folder / name).write_text(text, encoding="utf-8")
    return tmp_path / "ws"


def guidance(ws: Path) -> str:
    return workspace_guidance.read_workspace_file(ws, "a/f.py")


def symbols(ws: Path) -> str:
    parsers = repomap._load_parsers()
    assert parsers is not None
    return repr(repomap.parse_file(ws, "a/f.py", parsers))


def digest(ws: Path) -> str | None:
    return state._file_digest(ws, "a/f.py")


READERS = {"guidance": guidance, "map": symbols, "digest": digest}


@pytest.mark.parametrize("what", ["a", "a/f.py"])
@pytest.mark.parametrize("reader", READERS)
def test_a_link_put_there_before_the_file_is_opened_is_not_followed(ws, monkeypatch, reader, what):
    """The link appears after every look at the path, at the moment the file is opened."""
    before, outside = READERS[reader](ws), READERS[reader](ws.parent / "outside")
    assert before and outside and before != outside
    done = []

    def swap(path) -> None:
        if not done and str(path).endswith("f.py"):
            done.append(path)
            os.rename(ws / what, ws.parent / "held")
            (ws / what).symlink_to(ws.parent / "outside" / what)
    for module, name in ((os, "open"), (Path, "open"), (Path, "read_text"), (Path, "read_bytes")):
        real = getattr(module, name)
        monkeypatch.setattr(module, name, lambda path, *args, real=real, **kwargs: (
            swap(path), real(path, *args, **kwargs))[1])
    assert READERS[reader](ws) != outside
    assert done


def test_what_can_be_read_inside(ws):
    (ws / "inner").symlink_to("a/f.py")
    (ws / "outer").symlink_to(ws.parent / "outside" / "a" / "f.py")
    os.mkfifo(ws / "pipe")
    assert fileops.read_inside(ws, "a/f.py") == fileops.read_inside(ws, "inner") == b"def mine():\n    pass\n"
    for name in ("outer", "pipe", "a", "not there", "../outside/a/f.py", str(ws.parent / "outside" / "a" / "f.py")):
        assert fileops.read_inside(ws, name) is None


def test_the_digest_of_a_link_is_that_of_the_link(ws):
    """Git tracks a link's target text, not what is there."""
    (ws / "link").symlink_to(ws.parent / "outside" / "a" / "f.py")
    first = state._file_digest(ws, "link")
    (ws.parent / "outside" / "a" / "f.py").write_text("other\n", encoding="utf-8")
    assert first and state._file_digest(ws, "link") == first
    (ws / "link").unlink()
    (ws / "link").symlink_to("a/f.py")
    assert state._file_digest(ws, "link") not in (None, first)
