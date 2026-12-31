"""The master key file of the members' stored API keys: when it is made, and when it is left as it is.

Made-up keys only; no provider is contacted and no container starts."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from harness import cli_domains, member_keys
from harness.cli_backends import CliBackendError
from harness.credential_sources import CredentialRefused
from harness.db import Database
from harness.member_keys import KEY_FILE, REQUIRED, UNAVAILABLE, MemberKeyError, MemberKeys
from test_daemon import make_cfg, wait_status
from test_household import ALICE, BOB, H
from test_member_keys import KEYS, put, setup

CANARY = "sk-ant-api03-MADEUPmadeup7f3a9c1e2b4d5d6e7f"
OTHER = "sk-ant-api03-SECONDsecond0a1b2c3d4e5f6a7b8c"


@contextlib.contextmanager
def household_db(tmp_path):
    """A data folder with two members and no key file yet: (cfg, db)."""
    cfg = make_cfg(tmp_path)
    db = Database(cfg.db_path)
    try:
        for user_id in ("u-a", "u-b"):
            db.accounts.insert_account({
                "user_id": user_id, "role": "member", "login": user_id, "display_name": user_id, "enabled": 1,
                "disk_quota_bytes": 0, "max_running": 1, "max_queued": 1, "created_at": 1, "updated_at": 1,
                "last_activity_at": 0})
        yield cfg, db
    finally:
        db.close()


def failing_reads(monkeypatch, path: Path, error: OSError, times: int | None = None) -> None:
    """Reading `path` raises `error`, the first `times` times or always."""
    real, left = Path.read_bytes, [times]

    def read(self):
        if self == path and left[0] != 0:
            if left[0] is not None:
                left[0] -= 1
            raise error
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", read)


@pytest.mark.parametrize("error", [OSError(errno.EIO, "made-up disk error"),
                                   PermissionError(errno.EACCES, "made-up denial")], ids=["disk", "permission"])
def test_one_failed_read_leaves_the_key_file_and_the_next_read_works(tmp_path, monkeypatch, error):
    with household_db(tmp_path) as (cfg, db):
        MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        path = cfg.data_dir / KEY_FILE
        before = path.read_bytes()
        failing_reads(monkeypatch, path, error, times=1)
        keys = MemberKeys(cfg, db)                 # as after a start: the file has not been read yet
        assert keys.get("u-a", "claude") == ""
        assert path.read_bytes() == before
        assert keys.get("u-a", "claude") == CANARY  # the same object: no restart


def refused(call) -> MemberKeyError:
    with pytest.raises(MemberKeyError) as e:
        call()
    assert (e.value.status, e.value.code) == (503, UNAVAILABLE)
    return e.value


def files(cfg) -> list[str]:
    return sorted(p.name for p in cfg.data_dir.iterdir() if p.name.startswith(KEY_FILE))


# --- the file and what is done about it ----------------------------------------------------------------------------

def test_a_new_installation_gets_its_key_file_with_the_first_key(tmp_path):
    with household_db(tmp_path) as (cfg, db):
        keys = MemberKeys(cfg, db)
        assert keys.open("u-a", "claude") == "" and files(cfg) == []     # none stored: nothing to read, nothing made
        keys.set("u-a", "claude", CANARY)
        assert files(cfg) == [KEY_FILE]
        assert len(base64.b64decode((cfg.data_dir / KEY_FILE).read_bytes(), validate=True)) == 32
        assert os.name == "nt" or (cfg.data_dir / KEY_FILE).stat().st_mode & 0o777 == 0o600     # no modes on Windows
        assert MemberKeys(cfg, db).open("u-a", "claude") == CANARY


DAMAGE = {"missing": None, "empty": b"", "cut short": base64.b64encode(b"k" * 32)[:20], "no text": b"\xff\x00made-up"}


@pytest.mark.parametrize("damage", DAMAGE)
def test_no_key_file_is_made_while_any_members_key_is_stored(tmp_path, caplog, damage):
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        good, content = path.read_bytes(), DAMAGE[damage]
        path.unlink()
        if content is not None:
            path.write_bytes(content)
        left = files(cfg)
        keys = MemberKeys(cfg, db)
        refused(lambda: keys.open("u-a", "claude"))
        refused(lambda: keys.has("u-a", "claude"))
        refused(lambda: keys.set("u-b", "claude", OTHER))   # a member without a key, too
        refused(lambda: keys.set("u-a", "claude", OTHER))
        assert files(cfg) == left and (content is None or path.read_bytes() == content)
        assert db.accounts.member_api_keys("u-b") == []
        said = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(said) == 1                                # one cause, one line
        assert str(path) in said[0] and "the copy that the backup keeps" in said[0] and "docs/INSTALL.md" in said[0]
        path.write_bytes(good)                               # the copy is put back: no restart
        assert keys.open("u-a", "claude") == CANARY
        keys.set("u-b", "claude", OTHER)
        assert MemberKeys(cfg, db).open("u-b", "claude") == OTHER


@pytest.mark.parametrize("damage", DAMAGE)
def test_the_key_file_is_made_anew_when_no_key_is_stored(tmp_path, damage):
    with household_db(tmp_path) as (cfg, db):
        keys, path = MemberKeys(cfg, db), cfg.data_dir / KEY_FILE
        keys.set("u-a", "claude", CANARY)
        keys.delete("u-a", "claude")                         # the last stored key: nothing needs the old file
        path.unlink()
        if DAMAGE[damage] is not None:
            path.write_bytes(DAMAGE[damage])
        keys.set("u-b", "claude", OTHER)                     # the object that knows the old master key
        assert files(cfg) == [KEY_FILE]
        assert MemberKeys(cfg, db).open("u-b", "claude") == OTHER


def test_a_key_stored_by_another_server_under_a_new_file_opens(tmp_path):
    with household_db(tmp_path) as (cfg, db):
        first = MemberKeys(cfg, db)
        first.set("u-a", "claude", CANARY)
        first.delete("u-a", "claude")
        (cfg.data_dir / KEY_FILE).unlink()
        MemberKeys(cfg, db).set("u-b", "claude", OTHER)      # no key was stored: a new file
        assert first.open("u-b", "claude") == OTHER and first.has("u-b", "claude")


def test_a_master_key_that_opened_a_stored_key_at_the_second_read_stays_in_memory(tmp_path):
    with household_db(tmp_path) as (cfg, db):
        path, first = cfg.data_dir / KEY_FILE, MemberKeys(cfg, db)
        first.set("u-a", "claude", CANARY)
        first.delete("u-a", "claude")
        path.unlink()
        MemberKeys(cfg, db).set("u-b", "claude", OTHER)      # under a new file
        assert first.open("u-b", "claude") == OTHER
        path.unlink()
        assert first.open("u-b", "claude") == OTHER          # no file is needed for it any more


@pytest.mark.parametrize("added", [False, True], ids=["read", "read and used"])
def test_a_stored_key_opens_once_the_right_copy_is_back(tmp_path, added):
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        right = path.read_bytes()
        path.write_bytes(base64.b64encode(b"w" * 32))        # a full key, but not the one that sealed the stored key
        keys = MemberKeys(cfg, db)
        if added:
            keys.set("u-b", "claude", OTHER)
        assert keys.open("u-a", "claude") == ""
        path.write_bytes(right)
        assert keys.open("u-a", "claude") == CANARY          # the same object: no restart


def test_a_failed_read_when_a_stored_key_does_not_open_is_not_none_stored(tmp_path, monkeypatch):
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        right = path.read_bytes()
        path.write_bytes(base64.b64encode(b"w" * 32))
        keys = MemberKeys(cfg, db)
        assert keys.open("u-a", "claude") == ""
        path.write_bytes(right)
        failing_reads(monkeypatch, path, OSError(errno.EIO, "made-up disk error"), times=1)
        refused(lambda: keys.open("u-a", "claude"))
        assert keys.open("u-a", "claude") == CANARY


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("kind", ["denied", "folder", "link to nowhere"])
def test_what_cannot_be_read_is_left_as_it_is_whether_or_not_a_key_is_stored(tmp_path, monkeypatch, caplog, kind, stored):
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        if stored:
            MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        if kind == "denied":
            path.write_bytes(b"made-up content")
            failing_reads(monkeypatch, path, PermissionError(errno.EACCES, "made-up denial"))
        else:
            path.unlink(missing_ok=True)
            if kind == "folder":
                path.mkdir()
            else:                                            # not every test host may make links
                is_link = Path.is_symlink
                monkeypatch.setattr(Path, "is_symlink", lambda self: self == path or is_link(self))
        left = files(cfg)
        keys = MemberKeys(cfg, db)
        refused(lambda: keys.set("u-b", "claude", OTHER))
        refused(lambda: keys.set("u-b", "claude", OTHER))
        if stored:
            refused(lambda: keys.open("u-a", "claude"))
        assert files(cfg) == left and path.is_dir() == (kind == "folder")
        if kind == "denied":
            monkeypatch.undo()                               # it can be read again
            assert path.read_bytes() == b"made-up content"
        assert db.accounts.member_api_keys("u-b") == []
        assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_a_full_disk_while_the_file_is_made_leaves_nothing_behind(tmp_path, monkeypatch, caplog):
    with household_db(tmp_path) as (cfg, db):
        keys = MemberKeys(cfg, db)

        def full(_fd):
            raise OSError(errno.ENOSPC, "made-up full disk")
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", full)
            refused(lambda: keys.set("u-a", "claude", CANARY))
        assert files(cfg) == [] and db.accounts.member_api_keys("u-a") == []
        assert "made-up full disk" in caplog.text
        keys.set("u-a", "claude", CANARY)
        assert MemberKeys(cfg, db).open("u-a", "claude") == CANARY


@pytest.mark.parametrize("damage", ["missing", "cut short"])
def test_two_servers_that_make_the_file_at_once_end_with_one_key(tmp_path, damage):
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        if DAMAGE[damage] is not None:
            path.write_bytes(DAMAGE[damage])
        second = Database(cfg.db_path)                       # a connection of its own, as another process has
        both_looked, failed = threading.Barrier(2, timeout=30), []
        both_make, one_done = threading.Barrier(2, timeout=1), threading.Event()

        def add(store, user_id, key):
            keys, read, looked = MemberKeys(cfg, store), MemberKeys._read_master, []

            def look(at):
                try:
                    return read(at)
                finally:
                    looked.append(1)
                    if len(looked) == 1:
                        both_looked.wait()                   # neither goes on before both saw that there is no key
                    elif len(looked) == 2:                   # about to make the file: one at a time, so this times out
                        with contextlib.suppress(threading.BrokenBarrierError):
                            if both_make.wait() == 0:        # both at once: one makes it after the other is done
                                one_done.wait(30)
            keys._read_master = look
            try:
                keys.set(user_id, "claude", key)
            except Exception as e:  # noqa: BLE001 - shown by the assertion below
                failed.append(e)
            finally:
                one_done.set()
        threads = [threading.Thread(target=add, args=args) for args in ((db, "u-a", CANARY), (second, "u-b", OTHER))]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        finally:
            second.close()
        assert failed == [] and files(cfg) == [KEY_FILE]
        fresh = MemberKeys(cfg, db)
        assert (fresh.open("u-a", "claude"), fresh.open("u-b", "claude")) == (CANARY, OTHER)


def test_what_a_cut_off_making_left_is_removed_at_the_next_making(tmp_path, monkeypatch, caplog):
    with household_db(tmp_path) as (cfg, db):
        keys, folder = MemberKeys(cfg, db), cfg.data_dir
        left = [folder / f"{KEY_FILE}.{name}.tmp" for name in ("0123abcd", "89abcdef", "deadbeef")]
        for path in left:
            path.write_bytes(b"made-up")
        others = [f"{KEY_FILE}.{name}" for name in ("0123abc.tmp", "0123abcde.tmp", "0123abcg.tmp", "0123abcd.tmp.old",
                                                    "tmp")] + [f"my-{KEY_FILE}.0123abcd.tmp"]
        for name in others:
            (folder / name).write_bytes(b"made-up")
        (folder / f"{KEY_FILE}.00000000.tmp").mkdir()
        link, target = folder / f"{KEY_FILE}.11111111.tmp", folder / "target"
        target.write_bytes(b"made-up")
        with contextlib.suppress(OSError):                   # not every test host may make links
            link.symlink_to(target)
        linked, unlink = link.is_symlink(), os.unlink

        def one_fails(path, **kwargs):
            if path == left[0]:
                raise RuntimeError("made-up trouble")
            unlink(path, **kwargs)
        monkeypatch.setattr(os, "unlink", one_fails)
        keys.set("u-a", "claude", CANARY)
        assert [path.exists() for path in left] == [True, False, False] and left[0].name in caplog.text
        assert all((folder / name).is_file() for name in others) and (folder / f"{KEY_FILE}.00000000.tmp").is_dir()
        assert link.is_symlink() == linked and target.read_bytes() == b"made-up"
        monkeypatch.undo()
        (folder / KEY_FILE).unlink()                         # a key is stored now: nothing is made, nothing removed
        refused(lambda: keys.set("u-b", "claude", OTHER))
        assert left[0].exists()


def test_a_data_folder_that_cannot_be_listed_does_not_hold_up_the_making(tmp_path, monkeypatch):
    with household_db(tmp_path) as (cfg, db):
        listdir, asked = os.listdir, []

        def denied(path="."):
            if Path(path) == cfg.data_dir:
                asked.append(path)
                raise PermissionError(errno.EACCES, "made-up denial")
            return listdir(path)
        with monkeypatch.context() as patch:
            patch.setattr(os, "listdir", denied)
            MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        assert asked and MemberKeys(cfg, db).open("u-a", "claude") == CANARY


def test_a_wrong_copy_does_not_displace_a_key_in_memory_that_still_opens(tmp_path):
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        keys = MemberKeys(cfg, db)
        keys.set("u-a", "claude", CANARY)
        db.accounts.set_member_api_key("u-b", "claude", b"made-up bytes that no key has sealed", "xxxx")
        path.write_bytes(base64.b64encode(b"w" * 32))
        assert keys.open("u-b", "claude") == ""
        assert keys.open("u-a", "claude") == CANARY


def test_a_key_file_made_by_hand_lets_members_add_their_keys_again(tmp_path):
    """The documented way on when no copy exists: docs/INSTALL.md, "The member key file"."""
    text = (Path(__file__).parents[1] / "docs/INSTALL.md").read_text(encoding="utf-8")
    command = next(line for line in text.splitlines() if line.startswith("python -c") and "urandom" in line)
    code = command.split('"')[1]
    with household_db(tmp_path) as (cfg, db):
        path = cfg.data_dir / KEY_FILE
        MemberKeys(cfg, db).set("u-a", "claude", CANARY)
        path.unlink()
        keys = MemberKeys(cfg, db)
        refused(lambda: keys.set("u-a", "claude", OTHER))
        subprocess.run([sys.executable, "-c", code, str(path)], check=True, timeout=60)
        made = path.read_bytes()
        assert keys.open("u-a", "claude") == ""              # sealed under the lost key: to be added again
        keys.set("u-a", "claude", OTHER)
        assert keys.open("u-a", "claude") == OTHER
        again = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, timeout=60)
        assert again.returncode != 0 and path.read_bytes() == made      # it never replaces a file


# --- what a member is told -----------------------------------------------------------------------------------------

def test_a_member_is_told_that_the_key_cannot_be_read_and_not_to_add_it(tmp_path, monkeypatch, caplog):
    async def no_volumes(*_args, **_kwargs):
        return None
    monkeypatch.setattr(cli_domains, "drop_end_user_volumes", no_volumes)
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        assert put(client, ALICE, "claude", CANARY).status_code == 200
        stored = bytes(m.db.accounts.member_api_key(ids[ALICE], "claude")["ciphertext"])
        path, start = m.cfg.data_dir / KEY_FILE, {"json": {"prompt": "hi", "backend": "claude"}, "headers": H(ALICE)}
        content = path.read_text(encoding="utf-8")
        m.member_keys._aead = None                           # as after a start
        with monkeypatch.context() as patch:
            failing_reads(patch, path, OSError(errno.EIO, "made-up disk error"))
            answers = [client.post("/api/v1/sessions", **start), client.post(f"{KEYS}/claude/test", headers=H(ALICE)),
                       put(client, ALICE, "claude", OTHER), put(client, BOB, "claude", OTHER)]
            for answer in answers:
                assert (answer.status_code, answer.json()["error"]["code"]) == (503, UNAVAILABLE), answer.text
                assert "right now" in answer.json()["error"]["message"] and "add your" not in answer.text
                assert KEY_FILE not in answer.text           # where it lies is for the log
            shown = client.get(KEYS, headers=H(ALICE))
            claude = next(k for k in shown.json()["keys"] if k["backend"] == "claude")
            assert claude["configured"] and claude["last4"] == CANARY[-4:]      # stored, so no page asks for it
            assert client.delete(f"{KEYS}/claude", headers=H(BOB)).status_code == 200   # needs no master key
            said = caplog.text + "".join(a.text for a in [*answers, shown])
            assert not [secret for secret in (CANARY, OTHER, content) if secret[13:25] in said]     # nor a part of one
        assert bytes(m.db.accounts.member_api_key(ids[ALICE], "claude")["ciphertext"]) == stored
        rows = [(r["action"], r["outcome"]) for r in m.db.accounts.audit_page(500)["items"]
                if r["action"].startswith("member_key.") and r["outcome"] == "unavailable"]
        assert sorted(rows) == [("member_key.set", "unavailable")] * 2 + [("member_key.test", "unavailable")]
        assert client.post("/api/v1/sessions", **start).status_code == 201      # the same server, the next try


def test_a_run_whose_key_cannot_be_read_ends_with_that_error(tmp_path, monkeypatch):
    with setup(tmp_path, monkeypatch) as (client, m, ids):
        monkeypatch.undo()                                   # this session is run
        m.runner.cli_factory = lambda **_kwargs: pytest.fail("no CLI may start")
        m.runner._backend_slots = {"claude": asyncio.Semaphore(3)}
        assert put(client, ALICE, "claude", CANARY).status_code == 200

        async def run():
            sid = m.create("hi", backend="claude", owner_id=ids[ALICE])["id"]   # its run starts at the next await
            m.member_keys._aead = None
            failing_reads(monkeypatch, m.cfg.data_dir / KEY_FILE, OSError(errno.EIO, "made-up disk error"))
            await wait_status(m, sid, "done", "failed", "cancelled")
            return m.db.sessions.get_session(sid)
        session = asyncio.run(run())
        assert session["status"] == "failed" and UNAVAILABLE in session["stop_reason"], session["stop_reason"]
        with pytest.raises(CliBackendError) as e:
            m.runner._cli_credentials(session["id"], session, "claude")
        assert e.value.code == UNAVAILABLE != REQUIRED
        with pytest.raises(CredentialRefused) as no:
            asyncio.run(member_keys.SOURCE.ready("claude", m.cfg.backends["claude"], "", session["end_user"]))
        assert no.value.code == UNAVAILABLE
