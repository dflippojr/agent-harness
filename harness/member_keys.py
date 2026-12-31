"""Household members' own provider API keys for hosted Claude Code and Codex (#393).

A member adds an Anthropic key (Claude Code) or an OpenAI key (Codex) in Stables and their hosted sessions
run on it, billed to their own account. The owner's login, token and keys are never used for a member's session.

- **Storage:** the key is sealed with AES-GCM under a master key in `<data_dir>/member-keys.key` (created when the
  first key is added, owner-readable only where the OS has modes). Once any member's key is stored, that file is never
  made or replaced here: while it can't be used, none can be added, and stored ones open only in a server that has
  read it before (else 503 `member_unavailable`); each try reads it again. The database holds only the ciphertext and
  the last four
  characters, bound to (member, backend) so a row can't be moved to another member. Nightly backups copy the master
  key separately (#414); restore uses it only when its fingerprint matches the database snapshot. Nothing logs, emits or
  returns a key; the API shows the last four characters.
- **Domain (decision 3, recorded):** a member is treated like an App's end user of the Web domain (#365): the session
  carries `end_user = "member:<user_id>"` with an empty App id. That gives the member their own CLI state volume
  (`cli_domains.end_user_volume`, hashed from both ids), the same read-only config and no login volume or owner
  token, and it reuses the usage tally. This module is the pluggable credential source for it (`MemberApiKey`); a
  future `subscription` source for members registers beside it without touching storage or session wiring.
- **Session:** the key reaches the container as `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` by name; the value travels in
  the docker client's environment and never on a command line.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Callable

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import cli_domains, credential_audit, credential_sources
from .credential_sources import CredentialRefused

log = logging.getLogger("harness.member_keys")

PREFIX = cli_domains.MEMBER_PREFIX
KEY_FILE = "member-keys.key"
_STATE_OWED = "member_state_owed:"    # a meta key per member: their CLI state has still to be deleted
REQUIRED = "member_api_key_required"
UNAVAILABLE = "member_unavailable"
BACKENDS = {
    "claude": {"provider": "Anthropic", "env": "ANTHROPIC_API_KEY"},
    "codex": {"provider": "OpenAI", "env": "OPENAI_API_KEY"},
}
_KEY_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{19,299}")


def end_user_id(user_id: str) -> str:
    """The `end_user` a member's hosted sessions carry."""
    return PREFIX + user_id


def member_of(end_user: str) -> str:
    """The member's user id when `end_user` names a member, else an empty string."""
    return end_user[len(PREFIX):] if (end_user or "").startswith(PREFIX) else ""


class MemberKeyError(Exception):
    """A member key step the member can be told about: `status` and `code` become the API error."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


def _unavailable() -> MemberKeyError:
    return MemberKeyError(503, UNAVAILABLE, "the server can't open stored API keys right now; try again later, or ask "
                                            "the owner to look at the server's log")


def _probe(backend: str, key: str) -> tuple[bool | None, str]:
    """One cheap authenticated call (list models): (True, "") valid, (False, why) rejected, (None, why) unknown."""
    if backend == "claude":
        url, headers = "https://api.anthropic.com/v1/models?limit=1", {"x-api-key": key,
                                                                         "anthropic-version": "2023-06-01"}
    else:
        url, headers = "https://api.openai.com/v1/models", {"Authorization": f"Bearer {key}"}
    try:
        status = httpx.get(url, headers=headers, timeout=15, follow_redirects=False).status_code
    except httpx.HTTPError:
        return None, "could not reach the provider to check the key"
    if status == 200:
        return True, ""
    if status in (401, 403):
        return False, "the provider rejected this key"
    return None, f"the provider answered {status}; the key could not be checked"


class MemberKeys:
    """Encrypted per-member provider keys. `probe` exists for tests: a stub in place of the provider's API."""

    def __init__(self, cfg, db, *, probe: Callable[[str, str], tuple[bool | None, str]] = _probe):
        self.cfg = cfg
        self.db = db
        self._probe = probe
        self._aead: AESGCM | None = None
        self._logged = ""       # why the master key could not be used at the last try, so that each cause is logged once

    # --- sealing -----------------------------------------------------------------------------------------------
    def _cipher(self) -> AESGCM:
        """The cipher that opens stored keys. Raises the 503 while the master key can't be used; the next call reads
        the file again."""
        if self._aead is None:
            self._aead = AESGCM(self._master_key(make=False))
        return self._aead

    def _master_key(self, make: bool) -> bytes:
        """The master key in the file. With `make`, a missing or damaged file is made anew if no key is stored."""
        path = Path(self.cfg.data_dir) / KEY_FILE
        try:
            key, wrong = self._read_master(path)
            if key is None and make:
                # The database's write lock: of two processes one makes the file and the other finds it, and no key is
                # stored between the look and the making.
                key, wrong = self._write(lambda: self._make_master(path))
        except OSError as e:
            key, wrong = None, f"can't be read or made ({e.strerror or type(e).__name__})"
        if key is None:
            if wrong != self._logged:
                log.error("the member key file %s %s. While members' API keys are stored, the server makes no new file: "
                          "until this one can be used, stored keys may not open, and none can be added. No restart is needed "
                          "then. If the file is lost or damaged, put the copy that the backup keeps in its place: see "
                          "\"The member key file\" in docs/INSTALL.md", path, wrong)
                self._logged = wrong
            raise _unavailable()
        self._logged = ""
        return key

    @staticmethod
    def _read_master(path: Path) -> tuple[bytes | None, str]:
        """(the key, ""), or (None, what is wrong) for a missing file and for one that holds no full key. Raises
        OSError when that can't be told: the file can't be read, or it is a link that leads nowhere."""
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            if path.is_symlink():
                raise
            return None, "is missing"
        with contextlib.suppress(ValueError):
            key = base64.b64decode(content.strip(), validate=True)
            if len(key) == 32:
                return key, ""
        return None, "is damaged: it holds no full key"

    def _make_master(self, path: Path) -> tuple[bytes | None, str]:
        """`_read_master`, after making the file if it is missing or damaged and no key is stored that the old one may
        have sealed. It is made whole or not at all: written to a temp file and linked into place."""
        key, wrong = self._read_master(path)
        if key is not None or self.db.accounts.any_member_api_key():
            return key, wrong
        path.parent.mkdir(parents=True, exist_ok=True)
        self._remove_left_over(path)
        tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(base64.b64encode(secrets.token_bytes(32)))
                f.flush()
                os.fsync(f.fileno())
            path.unlink(missing_ok=True)
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        if os.name != "nt":     # a directory can't be opened for syncing on Windows
            with contextlib.suppress(OSError):  # some file systems can't
                folder = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(folder)    # the file's name is on disk before a key sealed under it is stored
                finally:
                    os.close(folder)
        return self._read_master(path)

    @staticmethod
    def _remove_left_over(path: Path) -> None:
        """Remove the temp files of makings that were cut off. Only under the write lock, where no other making is under
        way, and only plain files by exactly that name: a link or a folder stays."""
        left_over = re.compile(re.escape(path.name) + r"\.[0-9a-f]{8}\.tmp")
        names: list[str] = []
        with contextlib.suppress(OSError):      # a folder that can't be listed doesn't hold up the making
            names = os.listdir(path.parent)
        for name in names:
            if not left_over.fullmatch(name):
                continue
            try:
                if stat.S_ISREG(os.lstat(path.parent / name).st_mode):
                    os.unlink(path.parent / name)
            except Exception as e:  # noqa: BLE001 - one that can't be removed holds up neither the others nor the making
                log.warning("could not remove %s, left over from an earlier making of the member key file: %s",
                            path.parent / name, e)

    @staticmethod
    def _aad(user_id: str, backend: str) -> bytes:
        return f"member-api-key\0{user_id}\0{backend}".encode()

    def _seal(self, user_id: str, backend: str, key: str) -> bytes:
        aead = self._aead = AESGCM(self._master_key(make=True))     # read again: what is sealed must open after a restart
        nonce = secrets.token_bytes(12)
        return nonce + aead.encrypt(nonce, key.encode(), self._aad(user_id, backend))

    # --- reads -------------------------------------------------------------------------------------------------
    def open(self, user_id: str, backend: str) -> str:
        """The member's key for `backend`, or "" (none stored, or sealed under another master key than the file holds
        now). Raises the 503 while the master key can't be used: whether the stored key opens is not known then."""
        row = self.db.accounts.member_api_key(user_id, backend) if backend in BACKENDS else None
        if not row:
            return ""
        blob = bytes(row["ciphertext"])
        # If it doesn't open, the file may hold another key by now. That one is kept only if it opens this stored key:
        # the one in memory may still open others.
        for cipher in (self._cipher, lambda: AESGCM(self._master_key(make=False))):
            aead = cipher()
            with contextlib.suppress(InvalidTag, ValueError):
                key = aead.decrypt(blob[:12], blob[12:], self._aad(user_id, backend)).decode()
                self._aead = aead
                return key
        log.warning("a member's %s key could not be decrypted; it must be added again", BACKENDS[backend]["provider"])
        return ""

    def get(self, user_id: str, backend: str) -> str:
        """The member's key if it can be used now, else "", whatever the reason. `open` tells the reasons apart."""
        try:
            return self.open(user_id, backend)
        except MemberKeyError:
            return ""

    def has(self, user_id: str, backend: str) -> bool:
        """Whether the member has a key that opens. Raises as `open` does."""
        return bool(self.open(user_id, backend))

    def status(self, user_id: str) -> dict:
        rows = {r["backend"]: r for r in self.db.accounts.member_api_keys(user_id)}
        return {"keys": [{"backend": b, "provider": meta["provider"], "env": meta["env"],
                          "configured": b in rows, "last4": rows[b]["last4"] if b in rows else "",
                          "updated_at": rows[b]["updated_at"] if b in rows else None}
                         for b, meta in BACKENDS.items()]}

    # --- writes ------------------------------------------------------------------------------------------------
    @staticmethod
    def _backend(backend: str) -> None:
        if backend not in BACKENDS:
            raise MemberKeyError(400, "unsupported_backend", "API keys are for claude (Anthropic) and codex (OpenAI)")

    def _audit(self, ctx, user_id: str, action: str, outcome: str, metadata: dict) -> None:
        """One audit row (#468): ids, the backend and booleans only; never the key, its ciphertext or last four."""
        credential_audit.record(self.db, ctx or credential_audit.member_context(user_id), action, user_id, outcome,
                                "member", metadata)

    def _main(self):
        return getattr(self.db, "main", self.db)

    def _write(self, fn):
        return self._main().write(fn)

    def set(self, user_id: str, backend: str, key: str, ctx=None) -> dict:
        """Store or replace the member's key. Nothing about the key is echoed back but its last four characters."""
        from .runner import access_ended    # it imports this module's users
        try:
            self._backend(backend)
        except MemberKeyError:
            self._audit(ctx, user_id, "member_key.set", "denied", {"reason": "unsupported_backend"})
            raise
        key = (key or "").strip()
        if not _KEY_SHAPE.fullmatch(key):
            self._audit(ctx, user_id, "member_key.set", "denied", {"backend": backend, "reason": "invalid_key"})
            raise MemberKeyError(400, "invalid_key",
                                 f"that does not look like an {BACKENDS[backend]['provider']} API key")
        try:
            sealed = self._seal(user_id, backend, key)  # encrypted first; the stored change and its audit commit together
        except MemberKeyError:
            self._audit(ctx, user_id, "member_key.set", "unavailable", {"backend": backend, "result": "unavailable"})
            raise

        def commit() -> bool:
            if access_ended(self.db, {"owner_id": user_id}):    # switched off since the request was let in
                self._audit(ctx, user_id, "member_key.set", "denied", {"backend": backend})
                return False
            replaced = self.db.accounts.member_api_key(user_id, backend) is not None
            self.db.accounts.set_member_api_key(user_id, backend, sealed, key[-4:])
            self._audit(ctx, user_id, "member_key.set", "ok",
                        {"backend": backend, "configured": True, "replaced": replaced})
            return True
        if not self._write(commit):
            raise MemberKeyError(403, "forbidden", "this household account is disabled")
        return self.status(user_id)

    def delete(self, user_id: str, backend: str, ctx=None) -> dict:
        try:
            self._backend(backend)
        except MemberKeyError:
            self._audit(ctx, user_id, "member_key.delete", "denied", {"reason": "unsupported_backend"})
            raise

        def commit() -> None:
            removed = self.db.accounts.delete_member_api_keys(user_id, backend)
            self._audit(ctx, user_id, "member_key.delete", "ok" if removed else "noop",
                        {"backend": backend, "configured": False})
        self._write(commit)
        return self.status(user_id)

    def purge(self, user_id: str) -> int:
        """Delete every key of the member (the account is removed or cut off). The same write records that their CLI
        state has to go as well (`owes_state`), since a second purge finds no key any more."""
        def commit() -> int:
            removed = self.db.accounts.delete_member_api_keys(user_id)
            if removed:
                self._main().set_meta(_STATE_OWED + user_id, "1")
            return removed
        return self._write(commit)

    def owes_state(self, user_id: str) -> bool:
        """Whether the CLI state of a member whose keys were purged is still to be deleted."""
        return bool(self._main().get_meta(_STATE_OWED + user_id))

    def state_removed(self, user_id: str) -> None:
        if self.owes_state(user_id):
            self._main().set_meta(_STATE_OWED + user_id, "")

    def test(self, user_id: str, backend: str, ctx=None) -> dict:
        """One cheap validation call with the stored key."""
        try:
            self._backend(backend)
        except MemberKeyError:
            self._audit(ctx, user_id, "member_key.test", "denied", {"reason": "unsupported_backend"})
            raise
        try:
            key = self.open(user_id, backend)
        except MemberKeyError:
            self._audit(ctx, user_id, "member_key.test", "unavailable",
                        {"backend": backend, "configured": True, "result": "unavailable"})
            raise
        if not key:
            self._audit(ctx, user_id, "member_key.test", "noop",
                        {"backend": backend, "configured": False, "result": "noop"})
            raise MemberKeyError(409, REQUIRED, f"add your {BACKENDS[backend]['provider']} API key first")
        ok, why = self._probe(backend, key)
        result = "ok" if ok is True else "rejected" if ok is False else "unavailable"
        self._audit(ctx, user_id, "member_key.test", result,
                    {"backend": backend, "configured": True, "result": result})
        return {"backend": backend, "ok": ok is True, "checked": ok is not None,
                "message": "The key works." if ok else why}


class MemberApiKey(credential_sources.CredentialSource):
    """The credential source for a member's hosted session: their own API key and their own volume, never another
    credential. A member without a key is refused (`member_api_key_required`)."""
    name = "member_api_key"
    label = "member_api_key"
    store: MemberKeys | None = None   # set by the Manager

    def selects(self, app_id: str, end_user: str) -> bool:
        return not app_id and bool(member_of(end_user))

    def docker_args(self, backend: str, cfg, app_id: str, end_user: str) -> list[str]:
        return cli_domains.docker_args(backend, cfg, "", end_user=end_user)

    async def ready(self, backend: str, cfg, app_id: str, end_user: str) -> None:
        if backend not in BACKENDS:
            raise CredentialRefused("member_backend_unsupported", f"{backend} can't run on a member's API key")
        store = self.store
        try:
            has = store is not None and await asyncio.to_thread(store.has, member_of(end_user), backend)
        except MemberKeyError as e:
            raise CredentialRefused(e.code, str(e)) from e
        if not has:
            raise CredentialRefused(REQUIRED, f"add your {BACKENDS[backend]['provider']} API key in your settings "
                                              f"to use {backend.title()}")
        try:
            await cli_domains.prepare(backend, cfg, "", end_user)
        except RuntimeError as e:
            raise CredentialRefused(UNAVAILABLE, str(e)) from e


SOURCE = credential_sources.register(MemberApiKey())
