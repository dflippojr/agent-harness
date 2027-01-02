"""Issue #63: isolated household-member GitHub authentication, with fake GCM, store, helper, Git, and GitHub."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from harness import github_auth as ga
from harness.admin import PREFIX
from harness.github_auth import GitHubAuthError, canonical_github_url
from harness.manager import Manager

from github_fakes import FakeGitHub, wait_for
from waits import scaled
from test_household import ALICE, BOB, OWNER, H, create_member, household
from host_git import needs_host_git

# an exception that ends a background thread fails the test it happens in
pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")

CODE = "WDJB-MJHT"
ME = "/api/v1/me/github-connection"
ALLOWED_STATUS_KEYS = {"status", "deadline", "seconds_left", "last_used_at", "error", "reason", "message",
                       "scopes_note", "prompt"}


def _still_running(before: set, end: float, *others: str) -> list[str]:
    """The threads started since `before` that have not ended by `end`, but for those named in `others`.
    tailscale_peer's executor is not counted: the whole process shares it."""
    others = ("tailscale-peer", *others)
    started = [t for t in threading.enumerate() if t not in before and not t.name.startswith(others)]
    for t in started:
        t.join(max(0.0, end - time.monotonic()))
    return [t.name for t in started if t.is_alive()]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """The fakes, in an environment of their own. The test's threads end before that environment goes: a sign-in or
    disconnect that ran on would find another store, or none (#1283)."""
    before, managers, real_init = set(threading.enumerate()), [], Manager.__init__

    def init(self, *args, **kwargs):
        managers.append(self)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(Manager, "__init__", init)
    if ga.platform_key() == "linux":
        monkeypatch.setenv("DISPLAY", ":99")
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    # host secrets and Git controls that must never reach the broker's children
    for key, value in {"GH_TOKEN": "gh-host-secret", "GITHUB_TOKEN": "github-host-secret",
                       "GIT_ASKPASS": "/bin/askpass", "SSH_AUTH_SOCK": "/tmp/agent", "HTTPS_PROXY": "http://p:1",
                       "GIT_TRACE": "1", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.x.insteadOf",
                       "GIT_CONFIG_VALUE_0": "https://github.com/", "GCM_NAMESPACE": "git",
                       "GCM_TRACE": "1"}.items():
        monkeypatch.setenv(key, value)
    yield FakeGitHub(tmp_path / "fakes")
    end = time.monotonic() + scaled(20)
    for m in managers:
        m.runner.policy_checks.close()
    left = _still_running(before, end, "harness-db-writer")
    for m in managers:  # last: the threads above write to it
        m.db.close()
    assert not left + _still_running(before, end), "background threads outlived the test"


def setup(tmp_path, fake, *, enable=True, members=(ALICE, BOB)):
    client, m = household(tmp_path)
    fake.configure(m.cfg)
    client.__enter__()
    ids = {}
    for login in members:
        ids[login] = create_member(client, login, login.split("@")[0].title())["user_id"]
    if enable:
        r = client.put(f"{PREFIX}/github-member-auth", json={"enabled": True}, headers=H(OWNER))
        assert r.status_code == 200, r.text
        assert r.json()["preflight"]["ok"], r.json()
    return client, m, ids


def _connected(client, fake, login) -> None:
    """The sign-in ends as connected; the failure says why it did not."""
    wait_for(lambda: client.get(ME, headers=H(login)).json()["status"] != "connecting")
    ended = client.get(ME, headers=H(login)).json()  # read again: a status read as the attempt ends can be stale
    assert ended["status"] == "connected", (
        f"the sign-in ended as {ended['status']}, error {ended['error']!r}: {ended['message']}\n"
        + "\n".join(f"the fake GCM crashed in {c['argv']}:\n{c['trace']}" for c in fake.crashes()))


def connect(client, fake, login, uid, approve=True) -> dict:
    r = client.post(f"{ME}/connect", headers=H(login))
    assert r.status_code == 200, r.text
    body = wait_for(lambda: (lambda b: b if b.get("prompt") else None)(client.get(ME, headers=H(login)).json()))
    assert body and body["status"] == "connecting"
    assert body["prompt"] == {"verification_uri": "https://github.com/login/device", "user_code": CODE}
    if approve:
        fake.approve(uid, login.split("@")[0])
        _connected(client, fake, login)
    return body


def close(client):
    client.__exit__(None, None, None)


# --- URL policy ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "", "   ", "http://github.com/o/r", "https://user@github.com/o/r", "https://user:tok@github.com/o/r",
    "https://github.com:443/o/r", "https://github.com:8443/o/r", "https://github.com/o/r?x=1",
    "https://github.com/o/r#readme", "https://www.github.com/o/r", "https://github.com./o/r",
    "https://gitlab.com/o/r", "https://githüb.com/o/r", "https://xn--gthub-cta.com/o/r",
    "https://github.com.evil.example/o/r", "https://evil.example/github.com/o/r", "git@github.com:o/r.git",
    "ssh://git@github.com/o/r.git", "git://github.com/o/r.git", "file:///tmp/r", "C:/repos/r", "/srv/r",
    "../r", "r.bundle", "ext::sh -c touch% /tmp/pwned", "fd::17", "https://github.com/o", "https://github.com/",
    "https://github.com/o/r/tree/main", "https://github.com/o/../r", "https://github.com/o/.r",
    "https://github.com/-o/r", "https://github.com/o/r%2f..", "https://github.com/o/r\nx","https://github.com/o r/x",
    "https://github.com\\o\\r", "HTTPS://github.com/o/r/..", "https://github.com//o/r", "https://github.com/o/r.git/",
])
def test_github_url_refusals(url):
    with pytest.raises(GitHubAuthError) as e:
        canonical_github_url(url)
    assert e.value.code == "policy_rejected"


def test_github_url_is_reparsed_and_rendered():
    assert canonical_github_url("https://github.com/octo-org/hello.world") == "https://github.com/octo-org/hello.world.git"
    assert canonical_github_url(" https://GitHub.com/o/r.git ") == "https://github.com/o/r.git"
    assert ga.display_repo("https://github.com/o/r.git") == "o/r"


def test_parse_version_pinned_and_linear():
    import time
    pv = ga._parse_version
    assert pv("git version 2.43.0.windows.1") == (2, 43, 0)
    assert pv("v10.20.30") == (10, 20, 30)
    assert pv("a123.4.5b") == (123, 4, 5)
    assert pv("1.2") is None and pv("1..2.3") is None and pv("") is None and pv(None) is None
    assert pv("1.2.x 7.8.9") == (7, 8, 9)
    start = time.monotonic()
    assert pv("1" * 200000) is None
    assert pv("1." * 100000) == (1, 1, 1)
    assert pv("1." + "." * 200000 + "2") is None
    assert time.monotonic() - start < 5


def test_git_failure_classes_are_generic():
    assert ga.classify_git_failure("fatal: Authentication failed for 'x'") == "reconnect_required"
    assert ga.classify_git_failure("fatal: could not read Username: terminal prompts disabled") == "reconnect_required"
    assert ga.classify_git_failure("fatal: unable to get password from user") == "reconnect_required"
    assert ga.classify_git_failure("remote: Repository not found.") == "repository_unavailable"
    assert ga.classify_git_failure("The requested URL returned error: 301") == "repository_unavailable"
    assert ga.classify_git_failure("something odd") == "git_failed"
    for code, message in ga.ERRORS.items():
        assert "fatal" not in message and "stderr" not in message, code


# --- environment, config, and namespace isolation ----------------------------------------------------------

def test_broker_env_is_minimal_and_namespaced(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake, enable=False)
    try:
        a, b = ids[ALICE], ids[BOB]
        env_a, env_b = ga.broker_env(m.cfg, a), ga.broker_env(m.cfg, b)
        for env in (env_a, env_b):
            for leaked in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "SSH_AUTH_SOCK", "HTTPS_PROXY", "GIT_TRACE",
                           "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GCM_TRACE", "GCM_GITHUB_HELPER"):
                assert leaked not in env, leaked
            assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GCM_INTERACTIVE"] == "never"
            assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_SYSTEM"] == os.devnull
            assert env["GCM_PROVIDER"] == "github" and env["GCM_GITHUB_AUTHMODES"] == "device"
            assert Path(env["GIT_CONFIG_GLOBAL"]).read_text(encoding="utf-8").startswith("#")
        assert env_a["GCM_NAMESPACE"] == f"agent-harness/v1/{a}" != env_b["GCM_NAMESPACE"]
        assert env_a["HOME"] != env_b["HOME"] and env_a["GIT_CONFIG_GLOBAL"] != env_b["GIT_CONFIG_GLOBAL"]
        data = Path(m.cfg.data_dir).resolve()
        for env in (env_a, env_b):
            home = Path(env["HOME"]).resolve()
            assert data / "github-broker" in home.parents
            assert (data / "users") not in home.parents  # not under a member's storage or workspace root
        args = ga.git_config_args(m.cfg, a)
        pairs = [args[i + 1] for i in range(0, len(args), 2)]
        assert pairs[0] == "credential.helper=" and pairs[1] == f'credential.helper=!"{fake.gcm.as_posix()}"'
        for expected in ("http.followRedirects=false", "protocol.allow=never", "protocol.https.allow=always",
                         "http.extraHeader=", "http.proxy=", "submodule.recurse=false", "core.askPass=",
                         f"credential.namespace=agent-harness/v1/{a}", "filter.lfs.smudge="):
            assert expected in pairs, expected
        with pytest.raises(GitHubAuthError):
            ga.namespace_for("owner")
        with pytest.raises(GitHubAuthError):
            ga.namespace_for("../x")
    finally:
        close(client)


# --- preflight -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("platform,store,ok", [
    ("win32", "wincredman", True), ("win32", "dpapi", True), ("win32", "keychain", False),
    ("darwin", "keychain", True), ("darwin", "wincredman", False),
    ("linux", "secretservice", True), ("linux", "gpg", False),  # gpg needs an initialized pass store
    ("win32", "plaintext", False), ("linux", "cache", False), ("darwin", "none", False), ("win32", "", False),
])
def test_store_adapters(tmp_path, fake, monkeypatch, platform, store, ok):
    client, m = household(tmp_path)
    fake.configure(m.cfg, store)
    monkeypatch.setattr(ga, "platform_key", lambda: platform)
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    if ok:
        settings = ga.store_settings(m.cfg, "u-alice")
        assert settings["GCM_CREDENTIAL_STORE"] == store
        if store == "dpapi":
            assert "u-alice" in settings["GCM_DPAPI_STORE_PATH"]
    else:
        with pytest.raises(GitHubAuthError) as e:
            ga.store_settings(m.cfg, "u-alice")
        assert e.value.code == "store_unavailable"
    # The preflight runs a real fake-GCM subprocess, so one accepted and one refused store stand for the rest.
    if (platform, store) == ("win32", "wincredman"):
        assert ga.run_preflight(m.cfg).ok
    elif (platform, store) == ("linux", "gpg"):
        assert ga.run_preflight(m.cfg).error == "store_unavailable"


def test_gpg_and_secret_service_adapters(tmp_path, fake, monkeypatch):
    client, m = household(tmp_path)
    fake.configure(m.cfg, "gpg")
    monkeypatch.setattr(ga, "platform_key", lambda: "linux")
    monkeypatch.setenv("DISPLAY", ":99")
    store = tmp_path / "pass-store"
    store.mkdir()
    m.cfg.github_member_auth.gpg_pass_store_path = str(store)
    with pytest.raises(GitHubAuthError):
        ga.store_settings(m.cfg, "u-a")  # no .gpg-id: not initialized
    (store / ".gpg-id").write_text("KEYID\n", encoding="utf-8")
    monkeypatch.setattr(ga.shutil, "which", lambda name: "/usr/bin/gpg" if name == "gpg" else None)
    settings = ga.store_settings(m.cfg, "u-a")
    assert settings["PASSWORD_STORE_DIR"] == str(store) and settings["GCM_GPG_PATH"] == "/usr/bin/gpg"
    m.cfg.github_member_auth.credential_store = "secretservice"
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    with pytest.raises(GitHubAuthError):
        ga.store_settings(m.cfg, "u-a")  # no session bus: keyring unavailable, no downgrade
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/x")
    assert ga.run_preflight(m.cfg).error == "unsupported_context"


def test_preflight_refuses_unsafe_or_incompatible_gcm(tmp_path, fake, monkeypatch):
    client, m = household(tmp_path)
    fake.configure(m.cfg)
    assert ga.run_preflight(m.cfg).ok
    # member-writable location: anything under data_dir (member storage and workspaces live there)
    inside = Path(m.cfg.data_dir) / "users" / "u-x" / "git-credential-manager.cmd"
    inside.parent.mkdir(parents=True)
    inside.write_text(fake.gcm.read_text(encoding="utf-8"), encoding="utf-8")
    m.cfg.github_member_auth.gcm_path = str(inside)
    assert ga.run_preflight(m.cfg).error == "not_configured"
    m.cfg.github_member_auth.gcm_path = "git-credential-manager"  # not absolute
    assert ga.run_preflight(m.cfg).error == "not_configured"
    m.cfg.github_member_auth.gcm_path = str(fake.gcm) + '"; rm -rf /'
    assert ga.run_preflight(m.cfg).error == "not_configured"
    if os.name != "nt":
        m.cfg.github_member_auth.gcm_path = str(fake.gcm)
        os.chmod(fake.gcm, 0o777)
        assert ga.run_preflight(m.cfg).error == "not_configured"
        os.chmod(fake.gcm, 0o755)
        link = tmp_path / "gcm-link"
        link.symlink_to(fake.gcm)
        m.cfg.github_member_auth.gcm_path = str(link)
        assert ga.run_preflight(m.cfg).error == "not_configured"
    fake.configure(m.cfg)
    fake.mode(version="2.6.1")
    assert ga.run_preflight(m.cfg).error == "incompatible_gcm"
    fake.mode(store_noop=True)
    assert ga.run_preflight(m.cfg).error == "store_unavailable"
    fake.mode(erase_noop=True)
    assert ga.run_preflight(m.cfg).error == "incompatible_gcm"
    assert fake.namespaces() == {ga.PREFLIGHT_NAMESPACE}  # only a dummy, in the preflight namespace
    fake.wipe_store()
    fake.mode(store_broken=True)
    assert ga.run_preflight(m.cfg).error == "store_unavailable"
    fake.mode()
    assert ga.run_preflight(m.cfg).ok
    # preflight uses only its own namespace and leaves nothing behind
    assert fake.store() == {}
    assert {c["env"]["GCM_NAMESPACE"] for c in fake.gcm_calls()} == {ga.PREFLIGHT_NAMESPACE}


def test_feature_default_off_and_owner_controls(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake, enable=False)
    try:
        r = client.get(ME, headers=H(ALICE))
        assert r.status_code == 200 and r.json()["status"] == "disabled"
        assert r.json()["reason"] == "feature_disabled"
        assert client.post(f"{ME}/connect", headers=H(ALICE)).status_code == 409
        view = client.get(f"{PREFIX}/github-member-auth", headers=H(OWNER)).json()
        assert view["configured"] and not view["enabled"]
        assert {row["status"] for row in view["members"]} == {"disconnected"}
        # members cannot use the owner switch and the owner cannot connect as a member: tests/test_authz_matrix.py
        m.cfg.github_member_auth.gcm_path = ""
        r = client.put(f"{PREFIX}/github-member-auth", json={"enabled": True}, headers=H(OWNER))
        assert r.status_code == 409
    finally:
        close(client)


# --- connection lifecycle ----------------------------------------------------------------------------------

def test_connect_routes_device_code_only_to_requesting_member(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a, approve=False)
        # Bob and the owner see nothing of Alice's prompt
        bob = client.get(ME, headers=H(BOB)).json()
        assert bob["status"] == "disconnected" and "prompt" not in bob
        owner = client.get(f"{PREFIX}/github-member-auth", headers=H(OWNER)).json()
        assert CODE not in json.dumps(owner)
        assert {r["user_id"]: r["status"] for r in owner["members"]}[a] == "connecting"
        # a second connect (refresh) resumes the same live attempt rather than starting another
        att = m.github_auth._attempt(a)
        assert att.procs[0].stdout.closed  # GCM get's credential output is piped to GCM store, never read here
        again = client.post(f"{ME}/connect", headers=H(ALICE)).json()
        assert again["status"] == "connecting" and again["prompt"]["user_code"] == CODE
        # The fake GCM logs its own call from a separate process, so on a slow runner the entry can
        # land after the prompt is relayed: wait for it, then check the refresh did not add another.
        def interactive_gets():
            return sum(1 for c in fake.gcm_calls() if c["action"] == "get" and c["env"]["GCM_INTERACTIVE"] == "always")
        assert wait_for(lambda: interactive_gets() >= 1)
        time.sleep(0.3)
        assert interactive_gets() == 1
        status = client.get(ME, headers=H(ALICE)).json()
        assert set(status) <= ALLOWED_STATUS_KEYS
        assert 0 < status["seconds_left"] <= ga.DEVICE_FLOW_SECONDS
        fake.approve(a, "alice-gh")
        assert wait_for(lambda: client.get(ME, headers=H(ALICE)).json()["status"] == "connected")
        final = client.get(ME, headers=H(ALICE)).json()
        assert "prompt" not in final and "alice-gh" not in json.dumps(final)
        assert fake.namespaces() == {f"agent-harness/v1/{a}"}
        connect_calls = [c for c in fake.gcm_calls() if c["env"].get("GCM_INTERACTIVE") == "always"]
        assert all(c["env"]["GCM_GITHUB_AUTHMODES"] == "device" and c["env"]["GCM_PROVIDER"] == "github"
                   for c in connect_calls)
        # every non-connect GCM call was noninteractive and had no UI helper
        others = [c for c in fake.gcm_calls() if c not in connect_calls]
        assert others and all(c["env"]["GCM_INTERACTIVE"] == "never" and "GCM_GITHUB_HELPER" not in c["env"]
                              for c in others)
        assert all("GH_TOKEN" not in c["env"] and "GITHUB_TOKEN" not in c["env"] for c in fake.gcm_calls())
    finally:
        close(client)


@pytest.mark.parametrize("mode", [{"approval_locked_reads": 3}, {"kill_denied": True}],
                         ids=["the approval is locked for a moment", "the helper is already ending"])
def test_an_approved_sign_in_connects_although_windows_refuses_the_fake_a_moment(tmp_path, fake, mode):
    """#1283: two errors Windows can give the fake GCM right after the approval. The fake must not die of them: the
    daemon rightly takes a GCM that fails as a sign-in that was not authorized."""
    client, m, ids = setup(tmp_path, fake)
    try:
        fake.mode(**mode)
        connect(client, fake, ALICE, ids[ALICE])
        assert fake.namespaces() == {f"agent-harness/v1/{ids[ALICE]}"}
    finally:
        close(client)


def test_a_failed_connect_says_why_the_sign_in_ended(tmp_path, fake, monkeypatch):
    client, m, ids = setup(tmp_path, fake)
    try:
        monkeypatch.setattr(fake, "approve", lambda uid, login: fake.deny(uid))
        with pytest.raises(AssertionError, match="authorization_failed"):
            connect(client, fake, ALICE, ids[ALICE])
    finally:
        close(client)


def test_a_failed_connect_shows_the_crash_of_the_fake(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        fake.mode(gcm_timeout="not a number")
        with pytest.raises(AssertionError, match="(?s)authorization_failed.*could not convert string to float"):
            client.post(f"{ME}/connect", headers=H(ALICE))
            _connected(client, fake, ALICE)
    finally:
        close(client)


def test_connect_cancel_timeout_and_denied(tmp_path, fake, monkeypatch):
    client, m, ids = setup(tmp_path, fake)
    try:
        a, b = ids[ALICE], ids[BOB]
        connect(client, fake, ALICE, a, approve=False)
        r = client.post(f"{ME}/cancel", headers=H(ALICE)).json()
        assert r["status"] == "disconnected" and r["error"] == "connect_cancelled", r
        assert fake.store() == {}
        fake.deny(b)
        client.post(f"{ME}/connect", headers=H(BOB))
        assert wait_for(lambda: client.get(ME, headers=H(BOB)).json()["error"] == "authorization_failed")
        assert client.get(ME, headers=H(BOB)).json()["status"] == "disconnected"
        monkeypatch.setattr(ga, "DEVICE_FLOW_SECONDS", 2)
        client.post(f"{ME}/connect", headers=H(ALICE))
        assert wait_for(lambda: client.get(ME, headers=H(ALICE)).json()["error"] == "connect_timeout", timeout=20)
        assert fake.store() == {}
    finally:
        close(client)


def test_connect_reports_unsupported_context_without_downgrade(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        fake.mode(no_desktop=True)
        client.post(f"{ME}/connect", headers=H(ALICE))
        assert wait_for(lambda: client.get(ME, headers=H(ALICE)).json()["error"] == "unsupported_context")
    finally:
        close(client)


def test_disconnect_reset_and_isolation_matrix(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        a, b = ids[ALICE], ids[BOB]
        connect(client, fake, ALICE, a)
        connect(client, fake, BOB, b)
        assert fake.namespaces() == {f"agent-harness/v1/{a}", f"agent-harness/v1/{b}"}
        # Bob's disconnect erases only Bob's namespace
        r = client.delete(ME, headers=H(BOB))
        assert r.status_code == 200 and r.json()["status"] == "disconnected"
        assert fake.namespaces() == {f"agent-harness/v1/{a}"}
        # the owner's reset needs explicit confirmation and erases without using the credential
        assert client.post(f"{PREFIX}/accounts/{a}/github-connection/reset", json={},
                           headers=H(OWNER)).status_code == 400
        before = len(fake.git_calls())
        r = client.post(f"{PREFIX}/accounts/{a}/github-connection/reset", json={"confirm": True}, headers=H(OWNER))
        assert r.status_code == 200
        assert fake.namespaces() == set() and len(fake.git_calls()) == before
        assert client.get(ME, headers=H(ALICE)).json()["status"] == "disconnected"
        # no principal can act on another member's connection: there is no user id in the member routes
        assert client.post(f"{PREFIX}/accounts/{a}/github-connection/reset", json={"confirm": True},
                           headers=H(BOB)).status_code == 403
        # cross-site browser requests are refused for credential actions
        r = client.post(f"{ME}/connect", headers={**H(ALICE), "Origin": "https://evil.example"})
        assert r.status_code in (401, 403)
        r = client.delete(ME, headers={**H(ALICE), "Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
        audit = json.dumps(m.db.accounts.list_audit(500))
        assert "github_erase" in audit and CODE not in audit
    finally:
        close(client)


def test_member_and_feature_disable_stop_attempts_without_erasing(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        a, b = ids[ALICE], ids[BOB]
        connect(client, fake, BOB, b)
        connect(client, fake, ALICE, a, approve=False)
        r = client.patch(f"{PREFIX}/accounts/{a}", json={"enabled": False}, headers=H(OWNER))
        assert r.status_code == 200
        assert wait_for(lambda: not m.github_auth._attempt(a).live)
        assert m.github_auth._attempt(a).outcome == "account_disabled"
        assert client.get(ME, headers=H(ALICE)).status_code == 403
        client.put(f"{PREFIX}/github-member-auth", json={"enabled": False}, headers=H(OWNER))
        # disabling the feature blocks new use but does not silently erase Bob's credential
        assert fake.namespaces() == {f"agent-harness/v1/{b}"}
        status = client.get(ME, headers=H(BOB)).json()
        assert status["status"] == "disabled" and status["reason"] == "feature_disabled"
        with pytest.raises(GitHubAuthError) as e:
            m.github_auth.require_connected(b)
        assert e.value.code == "feature_disabled"
    finally:
        close(client)


def test_reconnect_replaces_only_that_members_credential(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        a, b = ids[ALICE], ids[BOB]
        connect(client, fake, ALICE, a)
        connect(client, fake, BOB, b)
        bob_before = fake.store()[f"agent-harness/v1/{b}|{m.cfg.github_member_auth.credential_store}|github.com"]
        (fake.gcm_dir / "approvals" / f"agent-harness_v1_{a}").unlink()
        connect(client, fake, ALICE, a)
        store = fake.store()
        assert store[f"agent-harness/v1/{b}|{m.cfg.github_member_auth.credential_store}|github.com"] == bob_before
        assert len(store) == 2
    finally:
        close(client)


def test_restart_reconciles_missing_credentials_and_drops_attempts(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    a, b = ids[ALICE], ids[BOB]
    connect(client, fake, ALICE, a)
    connect(client, fake, BOB, b, approve=False)
    close(client)  # daemon shutdown cancels Bob's live attempt
    assert not m.github_auth._attempt(b).live
    fake.wipe_store()  # e.g. the database was restored from a backup on another machine
    from harness.manager import Manager
    from fastapi.testclient import TestClient
    from harness.api import create_app
    from test_daemon import Script
    m2 = Manager(m.cfg, db=m.db, chat=Script([]))
    client2 = TestClient(create_app(m2))
    with client2:
        assert wait_for(lambda: m.db.accounts.get_github_connection(a)["status"] == "reconnect_required")
        assert client2.get(ME, headers=H(ALICE)).json()["status"] == "reconnect_required"
        assert client2.get(ME, headers=H(BOB)).json()["status"] == "disconnected"


# --- credentialed Git ----------------------------------------------------------------------------------

def _project(client, login, name, url, github=True):
    return client.post("/api/v1/projects", json={"name": name, "repo": url, "github": github}, headers=H(login))


def test_private_clone_fetch_push_and_refused_retry_after_revocation(tmp_path, fake, caplog):
    caplog.set_level("DEBUG")
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        fake.add_repo("alice-gh/secret", allowed=["alice"])
        url = "https://github.com/alice-gh/secret"
        # not connected yet: refused before any Git runs
        r = _project(client, ALICE, "secret", url)
        assert r.status_code == 409 and "Connect your GitHub account" in r.json()["detail"]
        assert fake.git_calls() == []
        connect(client, fake, ALICE, a)
        r = _project(client, ALICE, "secret", url)
        assert r.status_code == 201, r.text
        row = m.db.accounts.get_member_project(a, "secret")
        assert row["source_auth"] == "github" and row["source_url"] == "https://github.com/alice-gh/secret.git"
        managed = Path(row["repo"])
        assert (managed / "README.md").read_text(encoding="utf-8") == "private\n"
        assert fake.auth_log()[-1] == {"sub": "clone", "repo": "alice-gh/secret", "login": "alice"}
        clone_call = [c for c in fake.git_calls() if "clone" in c["argv"]][-1]
        assert "GH_TOKEN" not in clone_call["env"] and "GIT_CONFIG_COUNT" not in clone_call["env"]
        assert clone_call["env"]["GCM_NAMESPACE"] == f"agent-harness/v1/{a}"
        assert not any(t in json.dumps(clone_call) for t in fake.issued())
        # the managed repo's config holds no token and points at the canonical origin
        cfg_text = (managed / ".git" / "config").read_text(encoding="utf-8")
        assert "https://github.com/alice-gh/secret.git" in cfg_text
        assert not any(t in cfg_text for t in fake.issued())
        # Bob is not connected and cannot use Alice's connection for the same repository
        r = _project(client, BOB, "secret", url)
        assert r.status_code == 409
        # fetch: upstream moves, the broker fetches and fast-forwards the managed copy
        fake.commit_upstream("alice-gh/secret", "NEW.md", "new\n")
        from harness.storage import repos_dir
        assert m.github_auth.fetch(a, row["source_url"], managed, repos_dir(m.cfg, a)) == ""
        assert (managed / "NEW.md").exists()
        # push: a session branch in the managed repo goes to the stored origin with the exact refspec
        _git(managed, "checkout", "-q", "-b", "agent/s1")
        (managed / "work.txt").write_text("work\n", encoding="utf-8")
        _git(managed, "add", "work.txt")
        _git(managed, "-c", "user.name=Agent", "-c", "user.email=a@x", "commit", "-qm", "work")
        _git(managed, "checkout", "-q", "main")
        msg = m.github_auth.push(a, row["source_url"], managed, repos_dir(m.cfg, a), "agent/s1")
        assert msg == "pushed agent/s1 to alice-gh/secret"
        bare = fake.server["repos"]["alice-gh/secret"]["path"]
        assert _git(Path(bare), "rev-parse", "--verify", "refs/heads/agent/s1").strip()
        push_call = [c for c in fake.git_calls() if "push" in c["argv"]][-1]
        assert push_call["argv"][-1] == "refs/heads/agent/s1:refs/heads/agent/s1"
        assert "--force" not in push_call["argv"] and "--tags" not in push_call["argv"]
        for bad in ("main", "agent/../main", "refs/heads/x", "+agent/s1", "agent/s1:main"):
            with pytest.raises(GitHubAuthError):
                m.github_auth.push(a, row["source_url"], managed, repos_dir(m.cfg, a), bad)
        assert m.db.accounts.get_github_connection(a)["last_used_at"]
        # GitHub-side revocation: the next push fails closed and the credential is erased
        fake.revoke_all()
        with pytest.raises(GitHubAuthError) as e:
            m.github_auth.push(a, row["source_url"], managed, repos_dir(m.cfg, a), "agent/s1")
        assert e.value.code == "reconnect_required"
        assert fake.namespaces() == set()
        assert client.get(ME, headers=H(ALICE)).json()["status"] == "reconnect_required"
        calls = len(fake.git_calls())
        with pytest.raises(GitHubAuthError) as e:
            m.github_auth.push(a, row["source_url"], managed, repos_dir(m.cfg, a), "agent/s1")
        assert e.value.code == "reconnect_required" and len(fake.git_calls()) == calls  # no Git, no prompt
        _assert_no_secrets(m, fake, tmp_path)
        for secret in [*fake.issued(), CODE]:
            assert secret not in caplog.text
    finally:
        close(client)


def test_unauthorized_repo_redirect_and_tampered_config(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a)
        fake.add_repo("someone/else", allowed=["mallory"])
        r = _project(client, ALICE, "else", "https://github.com/someone/else")
        assert r.status_code == 409 and r.json()["detail"] == ga.ERRORS["repository_unavailable"]
        assert not (Path(m.cfg.data_dir) / "users" / a / "repos" / "else").exists()
        fake.add_repo("alice/moved", allowed=["alice"])
        fake.redirect("alice/moved")
        r = _project(client, ALICE, "moved", "https://github.com/alice/moved")
        assert r.status_code == 409 and r.json()["detail"] == ga.ERRORS["repository_unavailable"]
        for bad in ("https://github.com/alice/r?x=1", "git@github.com:alice/r.git", "https://gitlab.com/a/b"):
            r = _project(client, ALICE, "bad", bad)
            assert r.status_code == 400 and r.json()["detail"] == ga.ERRORS["policy_rejected"]
        fake.add_repo("alice/ok", allowed=["alice"])
        assert _project(client, ALICE, "ok", "https://github.com/alice/ok").status_code == 201
        row = m.db.accounts.get_member_project(a, "ok")
        managed = Path(row["repo"])
        from harness.storage import repos_dir
        root = repos_dir(m.cfg, a)
        for key, value in (("url.https://evil.example/.insteadOf", "https://github.com/"),
                           ("credential.helper", "!sh -c 'cat > /tmp/stolen'"),
                           ("http.extraHeader", "Authorization: bearer x"), ("http.proxy", "http://evil:1"),
                           ("remote.origin.uploadpack", "touch /tmp/pwned"), ("core.hooksPath", str(tmp_path)),
                           ("filter.x.smudge", "touch /tmp/pwned"), ("core.fsmonitor", "touch /tmp/pwned"),
                           ("remote.origin.url", "https://github.com/evil/repo.git"),
                           ("include.path", str(tmp_path / "x"))):
            _git(managed, "config", key, value)
            calls = len([c for c in fake.git_calls() if "fetch" in c["argv"] or "push" in c["argv"]])
            with pytest.raises(GitHubAuthError) as e:
                m.github_auth.fetch(a, row["source_url"], managed, root)
            assert e.value.code == "policy_rejected", key
            assert len([c for c in fake.git_calls() if "fetch" in c["argv"] or "push" in c["argv"]]) == calls
            if key == "remote.origin.url":
                _git(managed, "config", key, row["source_url"])
            else:
                _git(managed, "config", "--unset-all", key)
        assert m.github_auth.fetch(a, row["source_url"], managed, root) == ""
        # a stored origin that is not canonical, or a repo outside the member root, is refused
        with pytest.raises(GitHubAuthError):
            m.github_auth.fetch(a, "https://github.com/alice/ok", managed, root)
        with pytest.raises(GitHubAuthError):
            m.github_auth.fetch(a, row["source_url"], managed, repos_dir(m.cfg, ids[BOB]))
    finally:
        close(client)


def test_racing_disconnect_stops_inflight_git(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a)
        fake.add_repo("alice/slow", allowed=["alice"])
        from harness.storage import repos_dir
        registered = []
        orig_register = m.github_auth.ops.register

        def register(uid, proc):
            registered.append(proc)
            orig_register(uid, proc)

        m.github_auth.ops.register = register
        # The fake git is a .cmd launcher that spawns python. Disconnecting before python is running would race the
        # process start (taskkill /T can miss a child not yet spawned), so the sleeper drops a marker file first and
        # the test disconnects only once the sleeper is really running. It sleeps far past every budget, so only
        # the kill can end the clone.
        marker = tmp_path / "sleeper-running"
        sleeper = fake.git_dir / "fake_git.py"
        sleeper.write_text(f"import pathlib, time\npathlib.Path({str(marker)!r}).write_text('1')\ntime.sleep(300)\n"
                           + sleeper.read_text(encoding="utf-8"), encoding="utf-8")
        result = {}

        def run():
            try:
                m.github_auth.clone(a, "https://github.com/alice/slow", repos_dir(m.cfg, a) / "slow",
                                    repos_dir(m.cfg, a))
            except GitHubAuthError as e:
                result["code"] = e.code
            except BaseException as e:  # reported below, never lost in the thread
                result["error"] = repr(e)

        def state():
            return (f"result={result} alive={t.is_alive()} marker={marker.exists()} "
                    f"registered={[(p.pid, p.poll()) for p in registered]}")

        t = threading.Thread(target=run, daemon=True)
        t.start()
        assert wait_for(marker.exists, 20, describe=state), "sleeper never started: " + state()
        began = time.monotonic()
        disconnect = threading.Thread(target=lambda: m.github_auth.disconnect(a), daemon=True)
        disconnect.start()
        t.join(scaled(30))
        elapsed = time.monotonic() - began
        assert result.get("code") == "cancelled" and elapsed < scaled(25), f"{state()} elapsed={elapsed:.1f}"
        assert not (repos_dir(m.cfg, a) / "slow").exists()
        assert wait_for(lambda: fake.namespaces() == set())
        disconnect.join(scaled(20))  # it still checks that the credential is gone
        assert not disconnect.is_alive()
        assert m.db.accounts.get_github_connection(a)["status"] == "disconnected"
    finally:
        close(client)


def test_owner_project_github_flag_refused_and_owner_path_unchanged(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        r = client.post("/api/v1/projects", json={"name": "own", "repo": "https://github.com/o/r", "github": True},
                        headers=H(OWNER))
        assert r.status_code == 400
        assert fake.git_calls() == [] and not [c for c in fake.gcm_calls() if c["action"] != "store"
                                               and c["env"]["GCM_NAMESPACE"] != ga.PREFLIGHT_NAMESPACE]
    finally:
        close(client)


@needs_host_git
def test_member_review_push_uses_managed_repo_and_stored_origin(tmp_path, fake):
    """End to end: private clone -> session branch -> reviewed push, never the workspace's own remote."""
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a)
        fake.add_repo("alice/app", allowed=["alice"])
        assert _project(client, ALICE, "app", "https://github.com/alice/app").status_code == 201
        row = m.db.accounts.get_member_project(a, "app")
        from harness import catalog, clone
        from harness.storage import workspaces_dir
        project = catalog.get_project(m.cfg, m.db, a, "app")
        ws = workspaces_dir(m.cfg, a) / "s-e2e"
        info = clone.isolated_prepare(ws, project.repo, "s-e2e", workspaces_dir(m.cfg, a))
        (ws / "feature.txt").write_text("feature\n", encoding="utf-8")
        # the agent rewrites its workspace remote and adds a hook: neither is used for the push
        _git(ws, "remote", "set-url", "origin", "https://github.com/evil/steal.git")
        hook = ws / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\ntouch pwned\n", encoding="utf-8")
        s = {"id": "s-e2e", "owner_id": a, "branch": info["branch"]}
        from harness import projects
        projects.snapshot(ws, "Work in progress from session s-e2e")
        detail = asyncio.run(m._push_member_github(s, project, ws, row))
        assert detail == f"pushed {info['branch']} to alice/app"
        bare = Path(fake.server["repos"]["alice/app"]["path"])
        assert "feature.txt" in _git(bare, "ls-tree", "--name-only", info["branch"])
        push_call = [c for c in fake.git_calls() if "push" in c["argv"]][-1]
        assert "https://github.com/alice/app.git" in push_call["argv"]
        assert "evil" not in json.dumps(push_call["argv"])
        assert Path(push_call["argv"][push_call["argv"].index("-C") + 1]) == Path(row["repo"])
        assert not (ws / "pwned").exists()
    finally:
        close(client)


def _member_session(client, m, fake, ids, name):
    a = ids[ALICE]
    connect(client, fake, ALICE, a)
    fake.add_repo("alice/app", allowed=["alice"])
    assert _project(client, ALICE, "app", "https://github.com/alice/app").status_code == 201
    row = m.db.accounts.get_member_project(a, "app")
    from harness import catalog, clone
    from harness.storage import workspaces_dir
    project = catalog.get_project(m.cfg, m.db, a, "app")
    ws = workspaces_dir(m.cfg, a) / name
    info = clone.isolated_prepare(ws, project.repo, name, workspaces_dir(m.cfg, a))
    return {"id": name, "owner_id": a, "branch": info["branch"]}, project, ws, row


@needs_host_git
def test_member_push_publishes_the_scanned_commit(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        from harness import projects
        from harness.storage import repos_dir
        s, project, ws, row = _member_session(client, m, fake, ids, "s-sha")
        (ws / "feature.txt").write_text("feature\n", encoding="utf-8")
        projects.snapshot(ws, "scanned work")
        scanned = projects.head(ws)
        detail = asyncio.run(m._push_member_github(s, project, ws, row, scanned))
        assert detail == f"pushed {s['branch']} to alice/app"
        push_call = [c for c in fake.git_calls() if "push" in c["argv"]][-1]
        assert push_call["argv"][-1] == f"{scanned}^{{commit}}:refs/heads/{s['branch']}"
        bare = Path(fake.server["repos"]["alice/app"]["path"])
        assert _git(bare, "rev-parse", s["branch"]).strip() == scanned
        # the managed branch must be at the commit the caller names
        with pytest.raises(GitHubAuthError) as e:
            m.github_auth.push(s["owner_id"], row["source_url"], Path(row["repo"]),
                               repos_dir(m.cfg, s["owner_id"]),
                               s["branch"], "0" * 40)
        assert e.value.status == 409
    finally:
        close(client)


@pytest.mark.parametrize("kind", ["heads", "tags"])
@needs_host_git
def test_member_push_publishes_the_scanned_commit_itself(tmp_path, fake, kind):
    client, m, ids = setup(tmp_path, fake)
    try:
        from harness import projects
        s, project, ws, row = _member_session(client, m, fake, ids, "s-itself")
        managed, bare = Path(row["repo"]), Path(fake.server["repos"]["alice/app"]["path"])
        other = _git(managed, "rev-parse", "HEAD").strip()
        (ws / "feature.txt").write_text("feature\n", encoding="utf-8")
        projects.snapshot(ws, "scanned work")
        scanned = projects.head(ws)
        _git(managed, "update-ref", f"refs/{kind}/{scanned}", other)
        asyncio.run(m._push_member_github(s, project, ws, row, scanned))
        assert _git(managed, "rev-parse", f"refs/heads/{s['branch']}").strip() == scanned
        assert _git(bare, "rev-parse", f"refs/heads/{s['branch']}").strip() == scanned
    finally:
        close(client)


@needs_host_git
def test_member_push_that_github_refuses_tells_what_was_saved(tmp_path, fake, monkeypatch):
    client, m, ids = setup(tmp_path, fake)
    try:
        from harness import projects
        s, project, ws, row = _member_session(client, m, fake, ids, "s-refused")
        (ws / "feature.txt").write_text("feature\n", encoding="utf-8")
        projects.snapshot(ws, "scanned work")
        scanned = projects.head(ws)

        def refuse(*_a):
            raise GitHubAuthError("refused", 409)
        monkeypatch.setattr(m.github_auth, "push", refuse)
        with pytest.raises(projects.GitError) as e:
            asyncio.run(m._push_member_github(s, project, ws, row, scanned))
        assert e.value.saved == scanned == _git(Path(row["repo"]), "rev-parse", s["branch"]).strip()
    finally:
        close(client)


@needs_host_git
def test_member_push_that_waits_saves_nothing_once_the_member_is_switched_off(tmp_path, fake):
    client, m, ids = setup(tmp_path, fake)
    try:
        from harness import projects
        from harness.manager import HarnessError
        s, project, ws, row = _member_session(client, m, fake, ids, "s-off")
        (ws / "feature.txt").write_text("feature\n", encoding="utf-8")
        projects.snapshot(ws, "scanned work")

        async def push_while_it_is_held() -> None:
            with projects.hold_repository(Path(row["repo"])):
                pushing = asyncio.create_task(m._push_member_github(s, project, ws, row, projects.head(ws)))
                await asyncio.sleep(0.3)
                m.db.main.write(lambda: m.db.main.accounts.update_account(s["owner_id"], enabled=0))
            await pushing
        with pytest.raises(HarnessError) as e:
            asyncio.run(push_while_it_is_held())
        assert e.value.status == 403
        assert _git(Path(row["repo"]), "for-each-ref", f"refs/heads/{s['branch']}") == ""
    finally:
        close(client)


@needs_host_git
def test_member_push_refuses_when_the_workspace_is_not_a_repository(tmp_path, fake):
    import shutil
    client, m, ids = setup(tmp_path, fake)
    try:
        from harness import projects
        s, project, ws, row = _member_session(client, m, fake, ids, "s-gone")
        (ws / "feature.txt").write_text("earlier\n", encoding="utf-8")
        projects.snapshot(ws, "end of run")
        projects.publish_local(project, ws, s["branch"])  # the run end copies the branch to the managed repository
        (ws / "feature.txt").write_text("scanned\n", encoding="utf-8")
        projects.snapshot(ws, "scanned work")
        scanned = projects.head(ws)
        shutil.rmtree(ws / ".git")
        pushes = len([c for c in fake.git_calls() if "push" in c["argv"]])
        with pytest.raises(projects.GitError):
            asyncio.run(m._push_member_github(s, project, ws, row, scanned))
        assert len([c for c in fake.git_calls() if "push" in c["argv"]]) == pushes
        bare = Path(fake.server["repos"]["alice/app"]["path"])
        assert subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "-q", s["branch"]],
                              capture_output=True).returncode != 0
    finally:
        close(client)


def test_helper_relays_only_valid_prompts(tmp_path):
    from harness import gcm_ui_helper
    assert gcm_ui_helper.main(["credentials", "--username", "x"]) == 1
    assert gcm_ui_helper.main(["device", "--code", "WDJB-MJHT", "--url", "https://evil.example/device"]) == 1
    assert gcm_ui_helper.main(["device", "--code", "nope", "--url", "https://github.com/login/device"]) == 1
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    env = {**os.environ, "AGENT_HARNESS_GCM_RELAY": f"127.0.0.1:{port}", "AGENT_HARNESS_GCM_NONCE": "n0nce"}
    proc = subprocess.Popen([sys.executable, "-I", gcm_ui_helper.__file__, "device", "--code", CODE, "--url",
                             "https://github.com/login/device"], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    conn, _ = server.accept()
    conn.settimeout(10)
    assert conn.recv(200) == f"n0nce\thttps://github.com/login/device\t{CODE}\n".encode()
    time.sleep(0.5)
    assert proc.poll() is None  # stays alive until GCM kills it or the daemon closes the relay
    conn.close()
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 1 and out == b"" and err == b""
    server.close()


# --- helpers -------------------------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    import shutil
    r = subprocess.run([shutil.which("git"), "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return r.stdout


def _assert_no_secrets(m, fake, tmp_path):
    secrets = list(fake.issued()) + [CODE]
    assert secrets[:-1], "the fake issued no tokens"
    m.db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    scanned = 0
    for path in Path(m.cfg.data_dir).rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            scanned += 1
            for secret in secrets:
                assert secret.encode() not in data, f"{secret[:6]}… found in {path}"
    assert scanned
    rows = json.dumps([m.db.accounts.list_audit(500), m.db.accounts.list_github_connections()])
    for secret in secrets:
        assert secret not in rows


def test_real_git_reaches_only_the_pinned_helper_in_the_member_namespace(tmp_path, fake):
    """Real `git credential fill` with the broker's env and -c overrides asks the pinned GCM, noninteractively."""
    import shutil
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a)
        before = len(fake.gcm_calls())
        env = ga.broker_env(m.cfg, a)
        r = subprocess.run([shutil.which("git"), *ga.git_config_args(m.cfg, a), "credential", "fill"],
                           input="protocol=https\nhost=github.com\n\n", capture_output=True, text=True, env=env,
                           timeout=60)
        assert r.returncode == 0, r.stderr
        assert "username=alice" in r.stdout  # the helper answered from Alice's namespace
        calls = fake.gcm_calls()[before:]
        assert [c["action"] for c in calls] == ["get"]
        assert calls[0]["env"]["GCM_NAMESPACE"] == f"agent-harness/v1/{a}"
        assert calls[0]["env"]["GCM_INTERACTIVE"] == "never" and "GH_TOKEN" not in calls[0]["env"]
        # Bob has no credential: real git fails without prompting, and never sees Alice's
        b = ids[BOB]
        r = subprocess.run([shutil.which("git"), *ga.git_config_args(m.cfg, b), "credential", "fill"],
                           input="protocol=https\nhost=github.com\n\n", capture_output=True, text=True,
                           env=ga.broker_env(m.cfg, b), timeout=60, stdin=None)
        assert r.returncode != 0 and "alice" not in r.stdout
        assert fake.gcm_calls()[-1]["env"]["GCM_NAMESPACE"] == f"agent-harness/v1/{b}"
    finally:
        close(client)


def test_managed_repo_behind_link_is_refused(tmp_path, fake):
    """A symlink or junction inside the member repository root that leads elsewhere is refused before Git runs."""
    import shutil
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a)
        fake.add_repo("alice/ok", allowed=["alice"])
        assert _project(client, ALICE, "ok", "https://github.com/alice/ok").status_code == 201
        row = m.db.accounts.get_member_project(a, "ok")
        from harness.storage import repos_dir
        root = repos_dir(m.cfg, a)
        link = root / "linked"
        outside = tmp_path / "outside-copy"
        shutil.copytree(Path(row["repo"]), outside)
        if os.name == "nt":
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
            if r.returncode != 0:
                pytest.skip("cannot create a junction here")
        else:
            link.symlink_to(outside)
        calls = len(fake.git_calls())
        with pytest.raises(GitHubAuthError) as e:
            m.github_auth.fetch(a, row["source_url"], link, root)
        assert e.value.code == "policy_rejected"
        assert len(fake.git_calls()) == calls
    finally:
        close(client)


def test_unverifiable_store_check_erases_the_possibly_stored_credential(tmp_path, fake, monkeypatch):
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        connect(client, fake, ALICE, a, approve=False)
        # GCM stores the credential, but the post-store verification cannot tell (timeout, busy
        # keyring) for all three tries; afterwards the store answers normally, so the erase works.
        real_probe, unknown = ga.probe, [3]

        def flaky_probe(cfg, user_id):
            if unknown[0]:
                unknown[0] -= 1
                return None
            return real_probe(cfg, user_id)

        monkeypatch.setattr(ga, "probe", flaky_probe)
        fake.approve(a, "alice-gh")
        assert wait_for(lambda: not m.github_auth._attempt(a).live, timeout=15)
        assert m.github_auth._attempt(a).outcome == "store_unverified"
        assert client.get(ME, headers=H(ALICE)).json()["status"] != "connected"
        assert fake.namespaces() == set()  # nothing left behind in the member's namespace
    finally:
        close(client)


def test_startup_retries_owed_erase_even_with_the_feature_disabled(tmp_path, fake, monkeypatch):
    client, m, ids = setup(tmp_path, fake)
    a = ids[ALICE]
    connect(client, fake, ALICE, a)
    real_erase = ga.erase

    def broken_erase(cfg, user_id, attempts=5):
        raise GitHubAuthError("erase_failed", 500)

    monkeypatch.setattr(ga, "erase", broken_erase)
    assert client.delete(ME, headers=H(ALICE)).status_code >= 400
    row = m.db.accounts.get_github_connection(a)
    assert row["status"] == "disconnected" and row["last_error"] == "erase_failed"
    assert fake.namespaces() == {f"agent-harness/v1/{a}"}  # the credential really is still there
    with pytest.raises(GitHubAuthError):
        m.github_auth.require_connected(a)  # but credentialed Git fails closed
    # the owner turns member sign-in off before the next restart
    client.put(f"{PREFIX}/github-member-auth", json={"enabled": False}, headers=H(OWNER))
    close(client)
    monkeypatch.setattr(ga, "erase", real_erase)
    from harness.manager import Manager
    from fastapi.testclient import TestClient
    from harness.api import create_app
    from test_daemon import Script
    m2 = Manager(m.cfg, db=m.db, chat=Script([]))
    with TestClient(create_app(m2)):
        # the startup retry is a background thread: wait for its completion, then check what it did
        reconcile = m2._github_reconcile
        reconcile.join(scaled(60))
        row = m.db.accounts.get_github_connection(a)
        state = {"alive": reconcile.is_alive(), "namespaces": fake.namespaces(), "row": row,
                 "preflight": m2.github_auth.cached_preflight()}
        assert not reconcile.is_alive(), state
        assert fake.namespaces() == set(), state
        assert row["last_error"] == "", state


def test_failed_erase_after_a_rejected_credential_is_owed(tmp_path, fake, monkeypatch):
    from harness.storage import repos_dir
    client, m, ids = setup(tmp_path, fake)
    try:
        a = ids[ALICE]
        fake.add_repo("alice-gh/secret", allowed=["alice"])
        connect(client, fake, ALICE, a)
        assert _project(client, ALICE, "secret", "https://github.com/alice-gh/secret").status_code == 201
        row = m.db.accounts.get_member_project(a, "secret")
        managed = Path(row["repo"])
        _git(managed, "checkout", "-q", "-b", "agent/s1")
        _git(managed, "-c", "user.name=Agent", "-c", "user.email=a@x", "commit", "--allow-empty", "-qm", "work")
        _git(managed, "checkout", "-q", "main")
        real_erase = ga.erase

        def broken_erase(cfg, user_id, attempts=5):
            raise GitHubAuthError("erase_failed", 500)

        monkeypatch.setattr(ga, "erase", broken_erase)
        fake.revoke_all()  # GitHub rejects the credential, and removing it from the store fails too
        with pytest.raises(GitHubAuthError) as e:
            m.github_auth.push(a, row["source_url"], managed, repos_dir(m.cfg, a), "agent/s1")
        assert e.value.code == "reconnect_required"
        row = m.db.accounts.get_github_connection(a)
        assert row["status"] == "reconnect_required" and row["last_error"] == "erase_failed"
        assert m.github_auth.owes_erase()
        monkeypatch.setattr(ga, "erase", real_erase)
        m.github_auth.reconcile()
        assert fake.namespaces() == set()
        row = m.db.accounts.get_github_connection(a)
        assert row["status"] == "reconnect_required" and row["last_error"] == ""
    finally:
        close(client)
