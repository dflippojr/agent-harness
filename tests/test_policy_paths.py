"""A policy rule sees the path that the call uses, however the model spells it.

`./protected/a`, `x/../protected/a` and a link that lands on `protected/a` all name the file `protected/a`, so a rule
for `protected/**` decides all of them, for every tool that takes a path: the native ones, the same ones over MCP, and
the hosted CLIs' own. A path whose file can't be worked out is refused, never passed as if no rule covered it."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from harness import delegate_edit
from harness.fileops import FileOps, ToolError, bound_writes_supported
from harness.llm import Completion
from harness.manager import Manager
from harness.policy import ALLOW, ASK, DENY, Policy
from harness.policy_paths import path_argument, unshown_change
from harness.tools import Workspace
from owed_handoff_mac import harness_runner
from test_claude_reads import _link_dir
from test_daemon import Script, call, events, make_cfg, needs_pinned_dirs, wait_status

GLOB = "protected/**"
# Every spelling of protected/a that the tools take, relative and absolute.
SPELLINGS = ["protected/a", "./protected/a", "x/../protected/a", "protected/./a", "protected//a", "protected/x/../a",
             "x/y/../../protected/a", "/workspace/protected/a", "/workspace/./protected/a",
             "/workspace/x/../protected/a", "/workspace//protected/a", ".\\protected\\a", " ./protected/a"]
# Each tool that takes a path, with the argument that holds it.
NATIVE = {"read_file": "path", "write_file": "path", "edit_file": "path", "list_files": "path", "search": "path",
          "git_clone": "dest", "generate_image": "filename"}
OVER_MCP = {f"mcp__harness__{name}": key for name, key in NATIVE.items() if key == "path"}
HOSTED = {"Read": "file_path", "Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
          "NotebookEdit": "notebook_path", "Grep": "path", "Glob": "path", "LS": "path"}
LISTS = {"apply_patch": "file_paths", "delegate_edit": "paths"}
TOOLS = {**NATIVE, **OVER_MCP, **HOSTED, **LISTS}


def _args(tool: str, path: str) -> dict:
    clone = {"url": "https://github.com/a/b"} if tool == "git_clone" else {}
    return {TOOLS[tool]: ["src/ok.py", path] if tool in LISTS else path, **clone}


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    for folder in ("protected", "x/y", "src", "protected/x", "deep/protected", "deep/dir"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "protected" / "a").write_text("old\n", encoding="utf-8")
    return root


@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("tool", sorted(TOOLS))
@pytest.mark.parametrize("seen", [True, False], ids=["workspace", "no-workspace"])
def test_a_path_rule_decides_every_spelling(tmp_path, action, tool, seen):
    root = _workspace(tmp_path) if seen else None
    policy = Policy([{"tool": tool, "path": GLOB, "action": action, "reason": "sensitive"}], workspace_root=root)
    missed = []
    for path in SPELLINGS:
        decision = policy.decide(tool, _args(tool, path))
        refused = decision.action == DENY and decision.undecided  # no workspace to look at: `..` can't be followed
        if decision.action != action and not (not seen and ".." in path and refused):
            missed.append((path, decision.action))
        if decision.action == action and not decision.undecided:
            assert decision.reason == "sensitive"
    assert not missed


@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("tool", sorted(set(TOOLS) - set(LISTS)))
def test_a_rule_on_the_path_argument_decides_every_spelling(tmp_path, action, tool):
    """`args: {path: regex}` is the other way to write such a rule. It names the path the way the tool takes it."""
    pattern = r"^/workspace/protected/" if tool in HOSTED else r"^protected/"
    policy = Policy([{"tool": tool, "args": {TOOLS[tool]: pattern}, "action": action, "reason": "sensitive"}],
                    workspace_root=_workspace(tmp_path))
    assert [p for p in SPELLINGS if policy.decide(tool, _args(tool, p)).action != action] == []


@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_a_link_does_not_hide_the_file_it_lands_on(tmp_path, action, tool):
    root = _workspace(tmp_path)
    _link_dir(root / "alias", root / "protected")
    _link_dir(root / "src" / "far", root / "deep" / "dir")
    policy = Policy([{"tool": tool, "path": ["protected/**", "deep/protected/**"], "action": action}],
                    workspace_root=root)
    assert policy.decide(tool, _args(tool, "alias/a")).action == action
    # Behind the link `..` is deep, so this is deep/protected/a; collapsed as text it reads src/protected/a.
    assert policy.decide(tool, _args(tool, "src/far/../protected/a")).action == action
    other = policy.decide(tool, _args(tool, "/workspace/src/plain/a"))
    assert not other.undecided and other.action == (ASK if tool in ("NotebookEdit", "apply_patch") else ALLOW)


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_an_allow_rule_covers_only_the_file_the_call_uses(tmp_path, tool):
    """`docs/../protected/a` and `docs/alias/a` start with docs/, but the file is in protected/."""
    root = _workspace(tmp_path)
    (root / "docs").mkdir()
    _link_dir(root / "docs" / "alias", root / "protected")
    policy = Policy([{"tool": tool, "path": "docs/**", "action": ALLOW},
                     {"tool": "*", "action": DENY, "reason": "the rest"}], workspace_root=root)
    listed = tool in LISTS

    def decide(path: str) -> str:
        return policy.decide(tool, {TOOLS[tool]: [path]} if listed else {TOOLS[tool]: path}).action
    assert decide("docs/a") == ALLOW
    assert decide("x/../docs/a") == ALLOW
    for path in ("docs/../protected/a", "docs/alias/a", "docs/alias/../protected/a", "../docs/a"):
        assert decide(path) == DENY, path
    if listed:  # each file must be covered, not one of them
        assert policy.decide(tool, {TOOLS[tool]: ["docs/a", "protected/a"]}).action == DENY


def test_what_a_rule_asked_about_before_is_still_asked():
    policy = Policy([{"tool": "list_files", "path": GLOB, "action": ASK},
                     {"tool": "read_file", "path": "*..*", "action": DENY}])
    assert policy.decide("list_files", {"path": "protected/"}).action == ASK
    assert policy.decide("read_file", {"path": "a/../b"}).action == DENY
    assert Policy([{"tool": "search", "path": "*", "action": ASK}]).decide("search", {"pattern": "x"}).action == ASK


def test_a_call_no_path_rule_covers_is_decided_as_before(tmp_path):
    policy = Policy([{"tool": "write_file", "path": GLOB, "action": DENY}], workspace_root=_workspace(tmp_path))
    assert policy.decide("write_file", {"path": "protected/../src/a"}).action != ALLOW  # named under protected/
    for path in ("src/a", "x/../src/a", "./src/a", "/workspace/src/a", "protected-not/a"):
        assert policy.decide("write_file", {"path": path}).action == ALLOW, path
    assert policy.decide("read_file", {"path": "x/../protected/a"}).action == ALLOW  # another tool's rule
    assert Policy().decide("read_file", {"path": "x/../a"}).action == ALLOW  # no rule to decide


# Paths this host can't follow: a session on a runner, a module's own folder, a client MCP server.
@pytest.mark.parametrize("tool", ["write_file", "memory_read", "read_service_config", "mcp__docs__read"])
def test_a_path_that_cannot_be_followed_here_is_refused_when_a_rule_covers_it(tool):
    policy = Policy([{"tool": "*", "path": GLOB, "action": ASK, "reason": "sensitive"}], mcp_servers=["docs"],
                    remote=True)
    assert policy.decide(tool, {"path": "./protected/a"}).action == ASK
    decision = policy.decide(tool, {"path": "link/../b"})
    assert (decision.action, decision.undecided) == (DENY, True) and ".." in decision.reason


def test_a_runner_session_is_decided_on_the_runners_own_spellings():
    """The runner's disk may ignore case, and it takes its workspace's own absolute path, which is not known here."""
    policy = Policy([{"tool": "write_file", "path": GLOB, "action": DENY}], remote=True)
    for path in ("Protected/a", "/Users/me/ws/s-1/protected/a", "/Users/me/ws/s-1/./PROTECTED/a"):
        assert policy.decide("write_file", {"path": path}).action == DENY, path
    assert policy.decide("write_file", {"path": "/Users/me/ws/s-1/src/a"}).action == ALLOW
    local = Policy([{"tool": "write_file", "path": "docs/**", "action": ALLOW},
                    {"tool": "write_file", "action": DENY}], remote=True)
    assert local.decide("write_file", {"path": "Docs/a"}).action == DENY  # only an ask or a deny is read broadly


def test_a_runner_checks_the_links_that_only_it_can_see(tmp_path):
    """The Server tells the runner when a call was decided by its path; the runner then follows no link."""
    policy = Policy([{"tool": "write_file", "path": GLOB, "action": ASK}], remote=True)
    assert policy.needs_direct_path("write_file", {"path": "src/a"})
    assert not policy.needs_direct_path("read_file", {"path": "src/a"})
    assert policy.needs_direct_path("read_file", {"path": "x/../a"})  # `..` was collapsed without seeing links
    assert Policy(remote=True).decide("write_file", {"path": "x/../a"}).action == ALLOW
    runner = _runner(tmp_path)
    root = _workspace(tmp_path)
    runner.workspace = lambda _sid, create=False: root
    _link_dir(root / "alias", root / "protected")
    for path in ("alias/a", "alias/../protected/a"):
        for name, extra in (("read_file", {}), ("write_file", {"content": "new"})):
            with pytest.raises(ToolError, match="linked directory"):
                runner.op_file({"session": "s-1", "name": name, "args": {"path": path, **extra}, "direct": True})
        with pytest.raises(ToolError, match="linked directory"):
            runner.op_git_clone("r-1", {"session": "s-1", "url": "https://github.com/a/b", "dest": path, "direct": True})
    assert (root / "protected" / "a").read_text(encoding="utf-8") == "old\n"
    assert "old" in runner.op_file({"session": "s-1", "name": "read_file", "args": {"path": "alias/a"}})
    assert "old" in runner.op_file({"session": "s-1", "name": "read_file", "args": {"path": "./protected/a"},
                                    "direct": True})


def _runner(tmp_path):
    return harness_runner.Executor(workspaces=tmp_path / "runner", repo_roots=[tmp_path], profile=None, home=tmp_path)


@pytest.mark.parametrize("target, expected", [("tower", False), ("macbook", True)])
def test_a_session_policy_knows_whether_its_workspace_is_on_a_runner(tmp_path, target, expected):
    m = Manager(make_cfg(tmp_path))
    try:
        policy = m.runner.policy({"id": "s1", "kind": "agent", "project": "", "workspace": str(tmp_path),
                                  "target": target})
        assert isinstance(policy, Policy) and policy.remote is expected
        assert policy.workspace_root == (None if expected else tmp_path)
    finally:
        m.db.close()


def test_a_tool_with_a_folder_of_its_own_keeps_its_absolute_paths():
    policy = Policy([{"tool": "mcp__docs__read", "args": {"path": "^/srv/docs/"}, "action": ALLOW},
                     {"tool": "mcp__docs__read", "args": {"path": "^/etc/"}, "action": DENY}], mcp_servers=["docs"])
    assert policy.decide("mcp__docs__read", {"path": "/srv/docs/a"}).action == ALLOW
    assert policy.decide("mcp__docs__read", {"path": "/srv//docs/./a"}).action == ALLOW
    assert policy.decide("mcp__docs__read", {"path": "/./etc/a"}).action == DENY
    assert policy.decide("mcp__docs__read", {"path": "/srv/docs/../../etc/a"}).action == DENY


def test_a_clone_without_a_destination_is_decided_on_the_one_it_gets():
    policy = Policy([{"tool": "git_clone", "path": GLOB, "action": DENY}])
    for url in ("https://github.com/a/protected.git", "https://github.com/a/protected/", "local:protected"):
        assert policy.decide("git_clone", {"url": url}).action == DENY, url
    assert policy.decide("git_clone", {"url": "local:other"}).action == ALLOW


# The built-in rules for the hosted CLIs' own writes, and for .claude/.
def test_a_hosted_write_that_leaves_the_workspace_through_a_link_is_asked(tmp_path):
    root = _workspace(tmp_path)
    outside = tmp_path / "outside" / "sub"
    outside.mkdir(parents=True)
    _link_dir(root / "out", outside)
    policy = Policy(workspace_root=root)
    for path in ("/workspace/out/a", "/workspace/out/../a"):
        assert policy.decide("Write", {"file_path": path}).action == ASK, path
        assert policy.decide("apply_patch", {"file_paths": ["/workspace/src/a", path]}).action == ASK, path
    for path in ("/workspace/src/a", "/workspace/x/../src/a", "/workspace/new/dir/a"):
        assert policy.decide("Write", {"file_path": path}).action == ALLOW, path


@needs_pinned_dirs  # so not on Windows, where these links can't be made
def test_a_hosted_cli_follows_links_as_its_container_does(tmp_path):
    """An absolute link made in the container starts at /workspace, a folder this host does not have."""
    root = _workspace(tmp_path)
    os.symlink("/workspace/protected", root / "alias")
    os.symlink("/workspace/.claude", root / "conf")
    os.symlink("loop", root / "loop")
    policy = Policy([{"tool": "Write", "path": GLOB, "action": DENY}], workspace_root=root)
    assert policy.decide("Write", {"file_path": "/workspace/alias/a"}).action == DENY
    decision = policy.decide("Write", {"file_path": "/workspace/conf/settings.json"})
    assert decision.action == ASK and ".claude/" in decision.reason
    assert policy.decide("Write", {"file_path": "/workspace/loop/a"}).action != ALLOW


def test_dot_claude_behind_a_link_and_dots_is_asked(tmp_path):
    root = _workspace(tmp_path)
    (root / ".claude" / "commands").mkdir(parents=True)
    _link_dir(root / "innocent", root / ".claude" / "commands")
    policy = Policy(workspace_root=root)
    for tool, path in (("Write", "/workspace/innocent/../settings.json"), ("write_file", "innocent/../settings.json")):
        decision = policy.decide(tool, {TOOLS[tool]: path})
        assert decision.action == ASK and ".claude/" in decision.reason, tool


# What an approved change writes.
@needs_pinned_dirs
def test_an_approved_change_is_never_made_past_a_link_that_dots_hide(tmp_path):
    root = _workspace(tmp_path)
    (root / "a").write_text("old\n", encoding="utf-8")
    _link_dir(root / "far", root / "deep" / "dir")
    files = FileOps(root, 8000)
    for path in ("far/../a", "/workspace/far/../a", "x/../far/../a"):
        with pytest.raises(ToolError, match="linked directory"):
            files.approval_card("write_file", {"path": path, "content": "new\n"})
    with pytest.raises(ToolError, match="escapes the workspace"):
        files.approval_card("write_file", {"path": "x/../../ws/a", "content": "new\n"})


@needs_pinned_dirs
def test_a_card_names_the_file_it_writes(tmp_path):
    root = _workspace(tmp_path)
    files = FileOps(root, 8000)
    diff, binding = files.approval_card("write_file", {"path": "./x/../protected/a", "content": "new\n"})
    assert diff.split("\n")[:2] == ["--- a/protected/a", "+++ b/protected/a"]
    assert list(binding) == ["protected/a"]


CONTROL = ["protected/a\n+++ b/README.md\n@@ -1 +1 @@", "protected/\x1b[2Ja", "protected/\u202egpj.a",
           "protected/\u2066a", "protected/a\u200b", "protected/a\r", "\nprotected/a", "protected/a\u2028b"]


@needs_pinned_dirs
@pytest.mark.parametrize("path", CONTROL)
@pytest.mark.parametrize("name", ["write_file", "edit_file"])
def test_an_asked_change_with_a_control_character_in_its_path_is_refused(tmp_path, name, path):
    m = Manager(make_cfg(tmp_path))
    m._spawn = lambda *_args, **_kwargs: None
    try:
        sid = m.create("edit", project="scratch")["id"]
        s = m.db.sessions.get_session(sid)
        ws = m.runner.workspace(s)
        assert isinstance(ws, Workspace)
        args = {"path": path, **({"content": "x\n"} if name == "write_file" else {"old_text": "a", "new_text": "b"})}
        detail, _, error = asyncio.run(m.runner._ask_details(s, name, args, ws, "asks"))
        assert detail == "" and error is not None and "control character" in error
        assert not any(ord(c) < 32 or c in "\u202e\u2066\u200b\u2028" for c in error)  # and is itself plain text
    finally:
        m.db.close()


def test_every_other_file_change_is_checked_for_such_a_path_too(tmp_path):
    path = "categories/a\n+++ b/x.md"
    for name in ("memory_write", "mcp__harness__memory_edit", "generate_image", "git_clone"):
        assert "control character" in (unshown_change(name, {path_argument(name.removeprefix("mcp__harness__")): path}) or "")
    assert unshown_change("read_file", {"path": path}) is None
    assert unshown_change("write_file", {"path": "caf\u00e9/\u65e5\u672c \U0001f600.md"}) is None
    root = _workspace(tmp_path)
    (root / "a\u202eb").write_text("old", encoding="utf-8")
    _, proposal = delegate_edit.new_proposal({"a\u202eb": "old"}, [{"path": "a\u202eb", "old_text": "old",
                                                                    "new_text": "new"}], "k", "s")
    if bound_writes_supported():
        with pytest.raises(ToolError, match="control character"):
            delegate_edit.preview_bound(FileOps(root, 8000), proposal)


class _Cli:
    def __init__(self):
        self.answers: list[tuple] = []

    async def respond_permission(self, request_id, behavior, args, message=""):
        self.answers.append((behavior, message))


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"])
def test_a_hosted_change_with_a_control_character_in_its_path_is_refused(tmp_path, tool):
    m = Manager(make_cfg(tmp_path))
    try:
        m.db.sessions.insert_session({"id": "s1", "title": "t", "project": "p", "target": "tower", "model": "m",
                                      "backend": "claude", "status": "running", "workspace": str(tmp_path),
                                      "created_at": 1.0, "updated_at": 1.0, "context": [], "run": {"run_id": "r"}})
        m.runner.policy = lambda s: Policy([{"tool": tool, "action": ASK}])
        cli = _Cli()
        request = {"tool_name": tool, "tool_use_id": "t1", "input": _args(tool, "/workspace/a\u202etxt")}
        asyncio.run(asyncio.wait_for(m.runner._authorize_cli("s1", cli, "r1", request), 10))
        assert [a[0] for a in cli.answers] == ["deny"] and "control character" in cli.answers[0][1]
        assert m.db.sessions.approvals("s1") == []
    finally:
        m.db.close()


# Whole runs: nothing is written without the owner.
@needs_pinned_dirs
@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("path", ["./protected/a", "x/../protected/a", "/workspace/./protected/a", "alias/a"])
def test_a_native_write_waits_for_the_owner_however_its_path_is_spelled(tmp_path, monkeypatch, action, path):
    original = Workspace.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        (self.root / "protected").mkdir(parents=True, exist_ok=True)
        if not os.path.lexists(self.root / "alias"):
            os.symlink("protected", self.root / "alias")
    monkeypatch.setattr(Workspace, "__init__", init)
    rules = [{"tool": "write_file", "path": GLOB, "action": action, "reason": "sensitive"}]
    script = Script([Completion(tool_calls=[call("list_files", 0, path=".")]),
                     Completion(tool_calls=[call("write_file", 1, path=path, content="x")]), Completion(content="ok")])

    async def body():
        m = Manager(make_cfg(tmp_path, rules=rules), chat=script)
        await m.start()
        try:
            sid = m.create("write", project="guarded")["id"]
            s = await wait_status(m, sid, "waiting_approval", "done")
            assert not (Path(s["workspace"]) / "protected" / "a").exists()
            decided = [e["decision"] for e in events(m, sid, "tool_call") if e["name"] == "write_file"]
            assert decided == [action]
            if s["status"] == "waiting_approval":
                m.decide(sid, None, approve=True)
                await wait_status(m, sid, "done")
                assert (Path(s["workspace"]) / "protected" / "a").read_text() == "x"
        finally:
            await m.stop()
    asyncio.run(body())


def test_a_delegated_edit_is_decided_on_the_files_it_changes(tmp_path):
    """delegate_edit reads the files it is given, and the edits it proposes name them by their real path."""
    root = _workspace(tmp_path)
    _link_dir(root / "alias", root / "protected")
    texts = delegate_edit.read_inputs(FileOps(root, 8000), ["alias/a"], 1000)
    assert list(texts) == ["protected/a"]
    _, edits = delegate_edit.parse_reply('{"edits": [{"path": "x/../protected/a", "old_text": "old", '
                                         '"new_text": "new"}]}', "stop", texts)
    assert Policy([{"tool": "edit_file", "path": GLOB, "action": ASK}], workspace_root=root).decide(
        "edit_file", {"path": edits[0]["path"]}).action == ASK
