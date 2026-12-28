"""An erase that could not remove everything is a failure that can be tried again: it stops no later erase."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from harness import storage
from test_namespace_audit import create, setup  # noqa: F401 - a fixture


posix_only = pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs folder modes that count")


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


@posix_only
@pytest.mark.parametrize("mode", [0o600, 0o400, 0o000])
def test_a_workspace_that_can_not_be_looked_at_is_not_taken_for_erased(setup, caplog, mode):  # noqa: F811
    m, client, _, _apps, headers = setup
    sid = create(client, headers[0])
    m.db.sessions.update_session(sid, status="done")
    folder = where(m, sid, "workspace")
    folder.parent.chmod(mode)
    try:
        first = client.delete(f"/api/v1/sessions/{sid}", headers=headers[0])
    finally:
        folder.parent.chmod(0o700)
    assert folder.exists() and m.db.sessions.get_session(sid) is not None
    assert first.status_code == 503 and "erase_incomplete" in first.text and str(m.cfg.data_dir) not in first.text
    assert str(folder.parent) in caplog.text
    assert client.delete(f"/api/v1/sessions/{sid}", headers=headers[0]).status_code == 204 and not folder.exists()


@posix_only
def test_a_workspace_that_leads_out_of_the_accounts_folder_is_left_alone(setup, tmp_path):  # noqa: F811
    m, client, _, _apps, headers = setup
    sid = create(client, headers[0])
    m.db.sessions.update_session(sid, status="done")
    folder, outside = where(m, sid, "workspace"), tmp_path / "outside"
    folder.rename(outside)
    folder.symlink_to(outside, target_is_directory=True)
    assert client.delete(f"/api/v1/sessions/{sid}", headers=headers[0]).status_code == 204
    assert (outside / "stuck").exists() and m.db.sessions.get_session(sid) is None
