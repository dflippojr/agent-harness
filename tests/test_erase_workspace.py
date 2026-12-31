"""An erase is done when the session's own workspace, `<workspaces>/<session id>`, is gone, whatever its row says about
the place. It removes no other session's files, and where it can't tell whose something is, it isn't done."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import fileops, projects, storage
from harness.config import Project
from harness.manager import EraseIncomplete
from test_erase_again import refuse_looks_into, where
from test_app_stores import _session
from test_fileops_checked_open import _dir_link
from test_maintenance_workspace_errors import _cleanup, _expired, _manager
from test_namespace_audit import create, setup  # noqa: F401 - a fixture


@pytest.fixture
def app(setup):  # noqa: F811
    return OneApp(*setup)


class OneApp:
    """An App with sessions that are over. Each workspace has the file `stuck` in it."""

    def __init__(self, m, client, _members, apps, headers):
        self.m, self.client, self.id, self.auth = m, client, apps[0][0]["id"], headers[0]

    def session(self, **fields) -> tuple[str, Path]:
        sid = create(self.client, self.auth)
        folder = where(self.m, sid, "workspace")
        self.m.db.sessions.update_session(sid, status="done", **fields)
        return sid, folder

    def records(self, sid: str, workspace) -> None:
        self.m.db.sessions.update_session(sid, workspace=str(workspace))

    def refused(self, sid: str, other: str) -> None:
        """The erase of `sid` isn't done, and that stops no later one: `other`, of the same App, can be erased."""
        assert self.erase(sid) == 503
        assert self.erase(other) == 204

    def erase(self, sid: str) -> int:
        """The answer's status, which must fit what is known of the session afterwards."""
        answer = self.client.delete(f"/api/v1/sessions/{sid}", headers=self.auth)
        assert answer.status_code in (204, 503), answer.text
        assert (self.m.db.sessions.get_session(sid) is None) == (answer.status_code == 204)
        if answer.status_code == 503:
            assert "erase_incomplete" in answer.text and str(self.m.cfg.data_dir) not in answer.text
        return answer.status_code


@contextlib.contextmanager
def shut(folder: Path, monkeypatch):
    """Nothing in `folder` can be looked at."""
    folder.chmod(0)
    try:
        with monkeypatch.context() as patch:
            try:
                os.lstat(folder / "any")
            except PermissionError:
                pass        # the mode shuts it
            except FileNotFoundError:
                refuse_looks_into(folder, patch)
            yield
    finally:
        folder.chmod(0o700)


def there(path: Path) -> bool:
    return os.path.lexists(path)


# A name that is no text, which a folder can have all the same: on Linux a byte that isn't UTF-8.
NO_TEXT = "un\udcff"


def said(caplog) -> str:
    """What the Server logged."""
    return "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("harness"))


def names_none_of(caplog, *private) -> None:
    for text in private:
        assert str(text) not in said(caplog)


def lost_link(link: Path, target: Path, circle: bool = False) -> None:
    """A link at `link` that leads to nothing, or in a circle. Windows makes one only to something that is there."""
    target.mkdir()
    _dir_link(link, target)
    target.rmdir()
    if circle:
        _dir_link(target, link)


# ---------------------------------------------------------------- the row has another place

@pytest.mark.parametrize("old", ["missing", "shut", "open", "a link that can not be followed", "none"])
def test_an_erase_removes_the_own_workspace_whatever_place_the_row_has(app, tmp_path, monkeypatch, old):
    """The data folder was moved, or was reached through a link when the row was written."""
    sid, own = app.session()
    before = tmp_path / "before"
    before.mkdir()
    place = before / sid
    if old in ("shut", "open"):
        place.mkdir()
        (place / "kept").write_text("x", encoding="utf-8")
    elif old.startswith("a link"):
        _dir_link(before / "link", own.parent)
        place = before / "link" / sid
    app.records(sid, "" if old == "none" else place)
    with shut(before, monkeypatch) if old == "shut" or old.startswith("a link") else contextlib.nullcontext():
        assert app.erase(sid) == 204
    assert not there(own)
    if old in ("shut", "open"):
        assert (place / "kept").exists()


def test_an_own_workspace_that_stays_keeps_a_session_whose_row_has_another_place(app, tmp_path, monkeypatch):
    sid, own = app.session()
    app.records(sid, tmp_path / "before" / sid)
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(path) == "stuck":
            raise PermissionError(13, "Permission denied", path)
        return real(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        assert app.erase(sid) == 503
    assert (own / "stuck").exists()
    assert app.erase(sid) == 204 and not there(own)


@pytest.mark.parametrize("to", ["a circle", "nowhere"])
def test_a_workspaces_folder_that_leads_nowhere_is_not_taken_for_an_empty_one(app, tmp_path, caplog, to):
    """For example a link to a disk that isn't there at the moment."""
    sid, own = app.session()
    root, disk = own.parent, tmp_path / "disk"
    root.rename(disk)
    lost_link(root, tmp_path / "missing", circle=to == "a circle")
    assert app.erase(sid) == 503
    assert (disk / sid / "stuck").exists()
    assert f"{root} is a link to " in caplog.text and str(tmp_path / "missing") in caplog.text
    os.unlink(root)
    _dir_link(root, disk)
    assert app.erase(sid) == 204 and not there(disk / sid)


# ---------------------------------------------------------------- the workspace is a link

@pytest.mark.parametrize("first", ["the link", "the other"])
def test_an_erase_removes_only_the_link_at_the_own_place(app, caplog, first):
    """What `harness` logs of the files, when the erase is done, names no session and no place."""
    caplog.set_level("INFO")
    (sid, own), (other, others) = app.session(), app.session()
    fileops.remove_tree(own)
    _dir_link(own, others)
    if first == "the link":
        assert app.erase(sid) == 204
        assert not there(own) and (others / "stuck").exists()
        assert "Only the link is removed" in said(caplog)
        names_none_of(caplog, sid, other, own.parent)
        assert app.erase(other) == 204
    else:
        assert app.erase(other) == 204
        assert app.erase(sid) == 204
    assert not there(own) and not there(others)


def test_an_erase_is_not_done_while_a_link_leads_to_a_folder_of_unknown_owner(app, tmp_path):
    """Whose files these are can't be told, so neither they nor the only trace of them goes."""
    sid, own = app.session()
    unknown = own.parent / "unknown"
    own.rename(unknown)
    _dir_link(own, unknown)
    for _ in range(2):
        assert app.erase(sid) == 503
        assert there(own) and (unknown / "stuck").exists()
    unknown.rename(tmp_path / "looked-at")      # what a person does who has looked at it
    assert app.erase(sid) == 204 and not there(own)
    assert (tmp_path / "looked-at" / "stuck").exists()


def test_an_erase_is_not_done_while_a_link_leads_to_a_folder_whose_name_is_no_text(app, tmp_path, caplog):
    (sid, own), (other, _) = app.session(), app.session()
    unknown = own.parent / NO_TEXT
    own.rename(unknown)
    _dir_link(own, unknown)
    app.refused(sid, other)
    assert there(own) and (unknown / "stuck").exists()
    assert "un\\udcff may be its workspace" in said(caplog)      # in a form that any log can hold
    unknown.rename(tmp_path / "looked-at")
    assert app.erase(sid) == 204 and not there(own)


class _NoText:
    """`os` for `storage` alone, where the target of the link `link` can't be read: what Windows gives for a reparse
    point that is neither a symlink nor a junction."""
    def __init__(self, link: Path):
        self.link = link

    def __getattr__(self, name: str):
        return getattr(os, name)

    def readlink(self, path, **kwargs):
        if Path(path) == self.link:
            raise ValueError("not a symbolic link")
        return os.readlink(path, **kwargs)


# Shows the own place alone: while the link there can't be removed, the erase isn't done. The recorded place is further below.
def test_an_erase_is_not_done_while_a_link_of_an_unknown_kind_stays(app, tmp_path, monkeypatch):
    (sid, own), (other, _) = app.session(), app.session()
    fileops.remove_tree(own)
    lost_link(own, tmp_path / "missing")
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if Path(path) == own:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "os", _NoText(own))
        patch.setattr(os, "unlink", unlink)
        app.refused(sid, other)
        assert there(own)
    assert app.erase(sid) == 204 and not there(own)


def test_a_workspaces_folder_that_is_a_link_of_an_unknown_kind_stops_no_later_erase(app, tmp_path, monkeypatch, caplog):
    (sid, own), (other, _) = app.session(), app.session()
    root, disk = own.parent, tmp_path / "disk"
    root.rename(disk)
    lost_link(root, tmp_path / "missing")
    with monkeypatch.context() as patch:
        patch.setattr(storage, "os", _NoText(root))
        assert app.erase(sid) == 503
        assert app.erase(other) == 503      # its files are behind the same link
    assert "a place that can't be read" in said(caplog)
    os.unlink(root)
    _dir_link(root, disk)
    assert app.erase(other) == 204 and app.erase(sid) == 204
    assert list(disk.iterdir()) == []


# ---------------------------------------------------------------- the row has a place that isn't the session's

@pytest.mark.parametrize("place", ["in the workspaces folder", "outside"])
def test_a_recorded_place_that_no_file_can_have_holds_up_no_erase(app, tmp_path, place):
    (sid, own), (other, _) = app.session(), app.session()
    app.records(sid, (own.parent if place.startswith("in") else tmp_path) / "a\0b" / "c")
    assert app.erase(sid) == 204 and not there(own)
    assert app.erase(other) == 204


def test_an_erase_is_not_done_while_the_record_leads_to_a_folder_whose_name_is_no_text(app, tmp_path):
    (sid, own), (other, _) = app.session(), app.session()
    unknown, link = own.parent / NO_TEXT, tmp_path / "link"
    own.rename(unknown)
    _dir_link(link, unknown)
    app.records(sid, link)
    app.refused(sid, other)
    assert there(link) and (unknown / "stuck").exists()
    unknown.rename(tmp_path / "looked-at")
    assert app.erase(sid) == 204


@pytest.mark.parametrize("whose", ["another session's", "nobody's"])
def test_the_log_says_that_a_recorded_place_is_a_link_and_where_it_leads(app, tmp_path, caplog, whose):
    (sid, own), (_, others) = app.session(), app.session()
    link, target = others if whose.startswith("another") else own.parent / "link", tmp_path / "target"
    target.mkdir()
    if there(link):
        fileops.remove_tree(link)
    _dir_link(link, target)
    app.records(sid, link)
    assert app.erase(sid) == 503
    assert there(link) and target.is_dir()
    (line,) = [line for line in said(caplog).splitlines() if "is incomplete" in line]
    assert f"{link} (a link to " in line and str(target) in line and "only the link is meant" in line


def test_an_erase_is_not_done_while_the_recorded_place_is_a_link_of_an_unknown_kind(app, tmp_path, monkeypatch, caplog):
    (sid, own), (other, _) = app.session(), app.session()
    link = own.parent / "link"
    lost_link(link, tmp_path / "missing")
    app.records(sid, link)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "os", _NoText(link))
        app.refused(sid, other)
    assert there(link) and f"{link} (it may be a link or a folder" in said(caplog)
    assert "a link to" not in said(caplog) and "Look at what is in it" in said(caplog)
    os.unlink(link)
    assert app.erase(sid) == 204


def test_the_log_of_an_erase_that_is_done_does_not_name_an_outside_place(app, tmp_path, caplog):
    caplog.set_level("INFO")
    sid, own = app.session()
    place = tmp_path / "before" / sid
    place.mkdir(parents=True)
    app.records(sid, place)
    assert app.erase(sid) == 204 and place.is_dir()
    assert "outside the workspaces folder" in said(caplog) and "may belong to another session" in said(caplog)
    names_none_of(caplog, sid, own.parent, place.parent)


def test_an_erase_is_not_done_while_the_recorded_place_is_there(app, caplog):
    (sid, own), (other, others) = app.session(), app.session()
    app.records(sid, others)
    for _ in range(2):
        assert app.erase(sid) == 503
        assert (others / "stuck").exists() and not there(own)
    line = [r.getMessage() for r in caplog.records if "is incomplete" in r.getMessage()][-1]
    assert f"session {sid} is incomplete" in line and f"belongs to session {other}" in line and "erase it first" in line
    assert "Leave it where it is" in line and "remove" not in line.lower() and "out of the" not in line
    assert app.erase(other) == 204 and not there(others)
    assert app.erase(sid) == 204


def test_a_session_can_be_erased_whatever_other_rows_say(app):
    (sid, own), (other, others) = app.session(), app.session()
    app.records(sid, others)
    assert app.erase(other) == 204 and not there(others)
    assert app.erase(sid) == 204 and not there(own)


@pytest.mark.parametrize("by", ["name", "a link outside"])
def test_an_erase_is_not_done_while_the_recorded_folder_is_of_unknown_owner(app, tmp_path, caplog, by):
    sid, own = app.session()
    unknown = own.parent / "unknown"
    own.rename(unknown)
    if by == "a link outside":
        _dir_link(tmp_path / "link", unknown)
    app.records(sid, unknown if by == "name" else tmp_path / "link")
    assert app.erase(sid) == 503
    assert (unknown / "stuck").exists()
    assert str(unknown) in caplog.text and "Look at what is in it" in caplog.text
    assert "no session of this App (or account) was found by exactly that name" in caplog.text and "(a link to" not in caplog.text
    unknown.rename(tmp_path / "looked-at")
    assert app.erase(sid) == 204


@pytest.mark.parametrize("place", ["the workspaces folder", "the folder above"])
def test_an_erase_leaves_the_folder_of_all_workspaces(app, caplog, place):
    caplog.set_level("INFO")
    (sid, own), (_, others) = app.session(), app.session()
    recorded = own.parent if place == "the workspaces folder" else own.parent.parent
    app.records(sid, recorded)
    assert app.erase(sid) == 204
    assert "the folder of all workspaces" in said(caplog)
    names_none_of(caplog, sid, recorded)
    assert not there(own) and (others / "stuck").exists()


@pytest.mark.parametrize("sid", ["", ".", "..", "a/b", "../checkpoints", "a.", "a "])
def test_an_id_that_names_no_folder_of_its_own_removes_nothing(app, sid):
    other, others = app.session()
    s = app.m.db.sessions.get_session(other)
    kept = where(app.m, other, "checkpoints")
    with pytest.raises(EraseIncomplete):
        app.m._erase_files({**s, "id": sid, "workspace": ""})
    assert (others / "stuck").exists() and (kept / "stuck").exists()


def test_a_link_at_the_own_place_is_the_sessions_own_and_one_elsewhere_that_leads_there_is_not(tmp_path):
    root, target = tmp_path / "workspaces", tmp_path / "target"
    root.mkdir()
    target.mkdir()
    _dir_link(root / "one", target)
    (root / "two").mkdir()
    _dir_link(tmp_path / "beside", root / "two")
    assert storage.is_own_workspace(root / "one", root, "one") and storage.is_own_workspace(root / "two", root, "two")
    assert not storage.is_own_workspace(tmp_path / "beside", root, "two")
    assert not storage.is_own_workspace(root / "two", root, "one") and not storage.is_own_workspace(root, root, "one")


@pytest.mark.parametrize("to, name", [("the workspaces folder", ""), ("a circle", ""), ("nowhere", ""), ("outside", ""),
                                      ("a folder in there", "two"), ("a folder in that", "two")])
def test_a_link_leads_to_an_entry_of_the_workspaces_folder_or_to_none(tmp_path, to, name):
    root, link = tmp_path / "workspaces", tmp_path / "workspaces" / "one"
    (root / "two" / "deep").mkdir(parents=True)
    if to in ("a circle", "nowhere"):
        lost_link(link, tmp_path / "missing", circle=to == "a circle")
    else:
        _dir_link(link, {"the workspaces folder": root, "outside": tmp_path, "a folder in there": root / "two",
                         "a folder in that": root / "two" / "deep"}[to])
    assert storage.folder_led_to(link, root) == name


# ---------------------------------------------------------------- the clean-up and the erase of a whole App

def test_the_retention_sweep_erases_the_own_workspace_whatever_place_the_row_has(app, tmp_path):
    sid, own = app.session(retention_days=1.0)
    app.records(sid, tmp_path / "before" / sid)
    report = app.client.portal.call(app.m.sweep_app_data, time.time() + 3 * 86400)
    assert report["sessions_expired"] == [sid]
    assert not there(own) and app.m.db.sessions.get_session(sid) is None


def test_the_clean_up_removes_only_a_sessions_own_workspace(tmp_path, monkeypatch):
    m = _manager(tmp_path, monkeypatch)
    try:
        others = _expired(m, "other")
        m.db.sessions.update_session("other", updated_at=time.time())       # still in use
        own = _expired(m, "wrong", workspace=others)
        _, report = _cleanup(m)
        assert (others / "out" / "result.txt").exists() and there(own)
        assert report["workspaces_removed"] == []
        assert report["kept"] == [{"session": "wrong", "reason": "its record names another folder as its workspace"}]
        assert m.db.sessions.get_session("wrong")["workspace_removed"] == 0
    finally:
        m.db.close()


@pytest.mark.parametrize("by", ["itself", "a deleted chat", "a discarded session"])
def test_remove_workspace_leaves_a_folder_that_is_not_the_sessions_own(tmp_path, monkeypatch, by):
    m = _manager(tmp_path, monkeypatch)
    try:
        others = _expired(m, "other")
        own = m.cfg.workspaces_dir / "wrong"
        own.mkdir()
        m.cfg.projects["proj"] = Project(name="proj", repo="https://example.invalid/repo.git")
        m.db.sessions.insert_session(_session(
            "wrong", workspace=str(others), kind="chat" if by == "a deleted chat" else "agent", project="proj",
            branch="agent/wrong", base_branch="main", base_commit="a" * 40))
        if by == "itself":
            assert m.maintenance.remove_workspace("wrong") is False
        elif by == "a deleted chat":
            m.delete_chat("wrong")
        else:
            async def remove():
                pass
            discarded = []
            monkeypatch.setattr(projects, "discard", lambda project, branch, **_: discarded.append(branch))
            monkeypatch.setattr(m.runner, "sandbox", lambda s: SimpleNamespace(remove=remove))
            asyncio.run(m.review("wrong", "discard"))
            assert discarded == ["agent/wrong"]
        assert (others / "out" / "result.txt").exists() and own.exists()
        row = m.db.sessions.get_session("wrong")
        assert row is None if by == "a deleted chat" else row["workspace_removed"] == 0
    finally:
        m.db.close()


def test_the_erase_of_an_app_follows_a_linked_workspaces_folder(app, tmp_path):
    """The link goes with the App's folder. What it leads to is outside, and only the App's own sessions go there."""
    sid, own = app.session()
    root, disk = own.parent, tmp_path / "disk"
    root.rename(disk)
    (disk / "beside").mkdir()
    lost_link(root, tmp_path / "missing")
    with pytest.raises(EraseIncomplete):
        app.client.portal.call(app.m.erase_app, app.id)
    assert app.m.db.app_session_ids(app.id) == [sid]
    os.unlink(root)
    _dir_link(root, disk)
    app.client.portal.call(app.m.erase_app, app.id)
    assert app.m.db.app_session_ids(app.id) == []
    assert not there(disk / sid) and (disk / "beside").exists()
    assert not there(storage.app_root(app.m.cfg, app.id))


@pytest.mark.parametrize("wrong", [0, 1])
def test_the_erase_of_an_app_ends_whatever_its_rows_say_of_each_other(app, tmp_path, wrong):
    """Whichever of the sessions comes first: both go, so nothing is left that could be somebody else's."""
    root = app.session()[1].parent
    app.session()
    disk = tmp_path / "disk"
    root.rename(disk)
    _dir_link(root, disk)
    sids = app.m.db.app_session_ids(app.id)
    app.records(sids[wrong], root / sids[1 - wrong])
    app.client.portal.call(app.m.erase_app, app.id)
    assert app.m.db.app_session_ids(app.id) == [] and list(disk.iterdir()) == []


# ---------------------------------------------------------------- a size

@pytest.mark.parametrize("fails", [1, 3])
def test_a_folder_that_can_not_be_identified_makes_the_size_unknown(tmp_path, monkeypatch, fails):
    """Never smaller. Where folders are walked by path, as on Windows, none has to be identified."""
    at = tree = tmp_path / "tree"
    for _ in range(40):
        at = at / "d"
    at.mkdir(parents=True)
    (at / "file").write_bytes(b"x" * 1000)
    asked, real = [], fileops._FdTreeOps.identity

    def identity(ops, directory):
        asked.append(directory)
        if len(asked) == fails:
            raise OSError(5, "Input/output error")
        return real(ops, directory)
    monkeypatch.setattr(fileops, "_LONG_PATH", 1)
    monkeypatch.setattr(fileops._FdTreeOps, "identity", identity)
    try:
        size = fileops.dir_size(tree)
    except fileops.SizeUnknown:
        size = None
    assert size == (None if asked else 1000)


@pytest.mark.parametrize("start, error", [("tree", fileops.SizeUnknown), ("", OSError)])
def test_a_way_whose_folder_can_not_be_identified_says_so(start, error):
    """A walk that measures has a start to come back to. One that removes has none, and gives the system's error."""
    class Ops:
        keeps = 0
        closed: list[str] = []

        def identity(self, directory):
            raise OSError(5, "Input/output error")

        def close(self, directory):
            self.closed.append(directory)
    way = fileops._Way(Ops(), start)
    way.down("tree", "the first")
    with pytest.raises(error):
        way.down("sub", "the second")
    way.close()
    assert sorted(Ops.closed) == ["the first", "the second"]
