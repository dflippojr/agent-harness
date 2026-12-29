"""An erase that could not remove everything is a failure that can be tried again: it stops no later erase."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from harness import storage
from test_fileops_checked_open import _dir_link
from test_namespace_audit import create, setup  # noqa: F401 - a fixture


def where(m, sid: str, what: str) -> Path:
    """The folder of session `sid` that something stops from being removed, with a file in it."""
    s = m.db.sessions.get_session(sid)
    folder = {"workspace": Path(s["workspace"]), "checkpoints": storage.session_dirs(m.cfg, s)["checkpoints"] / sid,
              "leftover": Path(s["workspace"]).parent / f".clone-{sid}-x1y2z3_a"}[what]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stuck").write_text("x", encoding="utf-8")
    return folder


@pytest.mark.parametrize("what", ["workspace", "checkpoints", "leftover"])
def test_an_erase_that_failed_once_can_be_repeated(setup, monkeypatch, caplog, what):  # noqa: F811
    m, client, _, apps, headers = setup
    one, two, three = (create(client, headers[0]) for _ in range(3))
    for sid in (one, two, three):
        m.db.sessions.update_session(sid, status="done")
    folder, real, there = where(m, one, what), os.unlink, [True]

    def unlink(path, *args, **kwargs):
        if there and os.path.basename(path) == "stuck":
            raise PermissionError(13, "Permission denied", path)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "unlink", unlink)

    def erase(sid: str) -> tuple[int, str]:
        answer = client.delete(f"/api/v1/sessions/{sid}", headers=headers[0])
        return answer.status_code, answer.text
    status, said = erase(one)
    assert status == 503 and "erase_incomplete" in said and str(m.cfg.data_dir) not in said
    assert str(folder) in caplog.text and m.db.sessions.get_session(one) is not None
    assert erase(two)[0] == 204       # another one meanwhile
    there.clear()
    assert erase(one)[0] == 204 and not folder.exists()
    client.portal.call(m.erase_app, apps[0][0]["id"])
    assert m.db.app_session_ids(apps[0][0]["id"]) == []


def refuse_looks_into(folder: Path, monkeypatch) -> None:
    """What a folder that is shut gives, where a mode doesn't shut it: on Windows, and for root."""
    shut = {folder, folder.resolve()}

    def refusing(real):
        def look(path=".", *args, **kwargs):
            if not isinstance(path, int) and not shut.isdisjoint(Path(os.fsdecode(path)).parents):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)
        return look
    for name in ("stat", "lstat", "scandir", "listdir"):
        monkeypatch.setattr(os, name, refusing(getattr(os, name)))


@pytest.mark.parametrize("mode", [0o600, 0o400, 0o000, None])
def test_a_workspace_that_can_not_be_looked_at_is_not_taken_for_erased(setup, monkeypatch, caplog, mode):  # noqa: F811
    m, client, _, _apps, headers = setup
    sid = create(client, headers[0])
    m.db.sessions.update_session(sid, status="done")
    folder = where(m, sid, "workspace")
    if mode is not None:
        folder.parent.chmod(mode)
    try:
        with monkeypatch.context() as patch:
            try:
                os.lstat(folder)
                refuse_looks_into(folder.parent, patch)
            except PermissionError:
                pass        # the mode shuts it
            with pytest.raises(PermissionError):
                os.lstat(folder)
            first = client.delete(f"/api/v1/sessions/{sid}", headers=headers[0])
    finally:
        folder.parent.chmod(0o700)
    assert folder.exists() and m.db.sessions.get_session(sid) is not None
    assert first.status_code == 503 and "erase_incomplete" in first.text and str(m.cfg.data_dir) not in first.text
    assert str(folder.parent) in caplog.text
    assert client.delete(f"/api/v1/sessions/{sid}", headers=headers[0]).status_code == 204 and not folder.exists()


def test_a_workspace_that_leads_out_of_the_accounts_folder_is_left_alone(setup, tmp_path):  # noqa: F811
    m, client, _, _apps, headers = setup
    sid = create(client, headers[0])
    m.db.sessions.update_session(sid, status="done")
    folder, outside = where(m, sid, "workspace"), tmp_path / "outside"
    folder.rename(outside)
    _dir_link(folder, outside)
    assert client.delete(f"/api/v1/sessions/{sid}", headers=headers[0]).status_code == 204
    assert (outside / "stuck").exists() and m.db.sessions.get_session(sid) is None


@pytest.mark.parametrize("by", ["an old path", "a link"])
def test_an_outside_workspace_that_can_not_be_looked_at_holds_up_no_erase(setup, tmp_path, monkeypatch, by):  # noqa: F811
    """The data was restored in another place, and the old one belongs to someone else now."""
    m, client, _, _apps, headers = setup
    sid = create(client, headers[0])
    m.db.sessions.update_session(sid, status="done")
    folder, outside = where(m, sid, "workspace"), tmp_path / "old" / "outside"
    outside.parent.mkdir()
    folder.rename(outside)
    if by == "a link":
        _dir_link(folder, outside)
    else:
        m.db.sessions.update_session(sid, workspace=str(outside))
    outside.parent.chmod(0)
    try:
        with monkeypatch.context() as patch:
            try:
                os.lstat(outside)
                refuse_looks_into(outside.parent, patch)
            except PermissionError:
                pass        # the mode shuts it
            answer = client.delete(f"/api/v1/sessions/{sid}", headers=headers[0])
    finally:
        outside.parent.chmod(0o700)
    assert answer.status_code == 204, answer.text
    assert (outside / "stuck").exists() and m.db.sessions.get_session(sid) is None
