"""A policy rule sees the path that the call uses, however the model spells it.

`./protected/a`, `x/../protected/a` and a link that lands on `protected/a` all name the file `protected/a`, so a rule
for `protected/**` decides all of them, for every tool that takes a path: the native ones, the same ones over MCP, and
the hosted CLIs' own. A path whose file can't be worked out is refused, never passed as if no rule covered it."""
from __future__ import annotations

import asyncio
import ctypes
import fnmatch
import itertools
import ntpath
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import delegate_edit, fileops, policy_paths, storage
from harness import policy as policy_module
from harness.backends.codex import FILE_APPROVAL, CodexTranslator
from harness.backends.events import PermissionRequest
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


def _dots_first(tool: str) -> bool:
    """Whether `tool` takes `..` out of a path before it follows a link: this host's file tools do on Windows
    (test_a_file_tool_uses_the_file_its_path_is_decided_on). A hosted CLI's tools run in a Linux container."""
    return os.name == "nt" and tool not in HOSTED and tool != "apply_patch"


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
    if _dots_first(tool):  # and that is the file the tool uses there
        policy = Policy([{"tool": tool, "path": ["protected/**", "src/protected/**"], "action": action}],
                        workspace_root=root)
    assert policy.decide(tool, _args(tool, "src/far/../protected/a")).action == action
    other = policy.decide(tool, _args(tool, "/workspace/src/plain/a"))
    assert not other.undecided and other.action == (ASK if tool == "apply_patch" else ALLOW)


# Claude Code's tools that write one file. `file_path` and `notebook_path` are the arguments one of them writes to.
WRITERS = ["Edit", "MultiEdit", "NotebookEdit", "Write"]
OTHER_ARGUMENT = {"file_path": "notebook_path", "notebook_path": "file_path"}


@pytest.mark.parametrize("seen", [True, False], ids=["workspace", "no-workspace"])
@pytest.mark.parametrize("tool", WRITERS)
def test_a_hosted_edit_is_decided_by_the_argument_the_tool_writes_to(tmp_path, tool, seen):
    """An edit in the workspace needs no card, a notebook's included; the other tools' argument says nothing."""
    policy = Policy(workspace_root=_workspace(tmp_path) if seen else None)
    key, inside, outside = HOSTED[tool], "/workspace/src/a.ipynb", "/tmp/a.ipynb"
    other = OTHER_ARGUMENT[key]
    assert policy.decide(tool, {key: inside}).action == ALLOW
    assert policy.decide(tool, {key: inside, other: outside}).action == ALLOW
    assert policy.decide(tool, {key: outside}).action == ASK
    assert policy.decide(tool, {key: outside, other: inside}).action == ASK
    for path in ("/workspace/.claude/a.ipynb", "/workspace/src/../.claude/a.ipynb"):
        assert policy.decide(tool, {key: path}).action == ASK
        assert policy.decide(tool, {key: path, other: inside}).action == ASK


@pytest.mark.parametrize("value", [None, "", " ", 7, True, ["/workspace/src/a.ipynb"], {"path": "/workspace/src/a"}],
                         ids=["null", "empty", "blank", "number", "boolean", "list", "object"])
@pytest.mark.parametrize("tool", WRITERS)
def test_a_hosted_edit_without_a_path_in_text_is_asked(tmp_path, tool, value):
    policy = Policy(workspace_root=_workspace(tmp_path))
    key = HOSTED[tool]
    other = {OTHER_ARGUMENT[key]: "/workspace/src/a.ipynb"}
    assert policy.decide(tool, {key: value}).action == ASK
    assert policy.decide(tool, {key: value, **other}).action == ASK
    assert policy.decide(tool, other).action == ASK


# Hosted paths that are not the same without the white space around them. The CLI takes the argument as it is.
PADDED = [" /workspace/src/a", "\n/workspace/src/a", "\u00a0/workspace/src/a", "/workspace/src/a ", "/workspace/end ",
          "\t/workspace/src/a\t", " src/a", " ", " /workspace/src/\0a"]


def _padded_workspace(tmp_path: Path) -> Path:
    """A workspace whose links are named with the white space of PADDED, where the host can have such names."""
    root = _workspace(tmp_path)
    if os.name != "nt":
        (tmp_path / "elsewhere").mkdir()
        for name in (" ", "\n", "\u00a0", "\t", "end "):
            _link_dir(root / name, tmp_path / "elsewhere")
        _link_dir(root / "kept ", root / "protected")
    return root


@pytest.mark.parametrize("allowed", [[], [{"action": ALLOW}], [{"path": "**", "action": ALLOW}]],
                         ids=["defaults", "allow-rule", "allow-path-rule"])
@pytest.mark.parametrize("seen", [True, False], ids=["workspace", "no-workspace"])
@pytest.mark.parametrize("path", PADDED, ids=ascii)
@pytest.mark.parametrize("tool", sorted([*HOSTED, "apply_patch"]))
def test_a_hosted_path_with_spaces_around_it_is_asked(tmp_path, tool, path, seen, allowed):
    root = _padded_workspace(tmp_path) if seen else None
    policy = Policy([{"tool": tool, **rule} for rule in allowed], workspace_root=root)
    assert policy.decide(tool, _args(tool, path)).action == ASK


@pytest.mark.parametrize("tool", sorted([*HOSTED, "apply_patch"]))
def test_a_deny_rule_covers_a_hosted_path_with_spaces_around_it(tmp_path, tool):
    """By the path as it is, and by the path without the spaces."""
    root = _padded_workspace(tmp_path)
    whole = {"tool": tool, "action": DENY}
    by_path = {"tool": tool, "path": GLOB, "action": DENY}
    by_argument = {"tool": tool, "args": {TOOLS[tool]: "^/workspace/protected/"}, "action": DENY}
    allow_first = {"tool": tool, "path": "**", "action": ALLOW}
    for path in (" /workspace/protected/a", "/workspace/protected/a\n", "\u00a0/workspace/x/../protected/a "):
        for rules in ([whole], [by_path], [by_argument], [allow_first, by_path]):
            assert Policy(rules, workspace_root=root).decide(tool, _args(tool, path)).action == DENY
    named = {"tool": tool, "path": "src/b ", "action": DENY}  # the file's name ends in a space
    for path in ("/workspace/src/b ", "//workspace/src/b ", "src/b ", "/workspace/src/./b "):
        for seen in (root, None):
            assert Policy([named], workspace_root=seen).decide(tool, _args(tool, path)).action == DENY
    # The name with its space: here a link to protected/. A Windows host can't look it up, so the call is refused.
    folder = {"tool": tool, "path": ["protected", GLOB], "action": DENY}
    assert Policy([folder], workspace_root=root).decide(tool, _args(tool, "/workspace/kept ")).action == DENY


@pytest.mark.parametrize("tool", sorted(HOSTED))
def test_a_hosted_path_with_spaces_inside_it_stays_as_it_is(tmp_path, tool):
    root = _workspace(tmp_path)
    policy = Policy(workspace_root=root)
    for path in ("/workspace/src/a b", "/workspace/my docs/a b.txt"):
        assert policy.decide(tool, _args(tool, path)).action == ALLOW
        rule = {"tool": tool, "path": "src/**", "action": DENY}
        assert Policy([rule], workspace_root=root).decide(tool, _args(tool, path)).action == (
            DENY if "/src/" in path else ALLOW)


@pytest.mark.parametrize("tool", sorted(NATIVE))
def test_the_harness_s_own_tools_still_take_a_path_without_the_spaces_around_it(tmp_path, tool):
    """They drop the spaces themselves, so the file is the one that the rule sees."""
    policy = Policy([{"tool": tool, "path": GLOB, "action": DENY}], workspace_root=_workspace(tmp_path))
    assert policy.decide(tool, _args(tool, " protected/a ")).action == DENY
    assert policy.decide(tool, _args(tool, " src/a ")).action == ALLOW


def test_a_notebook_edit_through_a_link_out_of_the_workspace_is_asked(tmp_path):
    root = _workspace(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    _link_dir(root / "out", tmp_path / "elsewhere")
    decision = Policy(workspace_root=root).decide("NotebookEdit", {"notebook_path": "/workspace/out/a.ipynb"})
    assert decision.action == ASK


@pytest.mark.parametrize("action", [ASK, DENY])
def test_a_projects_own_rule_still_comes_before_the_one_for_edits_in_the_workspace(action):
    policy = Policy([{"tool": "NotebookEdit", "action": action, "reason": "notebooks"}])
    decision = policy.decide("NotebookEdit", {"notebook_path": "/workspace/src/a.ipynb"})
    assert (decision.action, decision.reason) == (action, "notebooks")


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_an_allow_rule_covers_only_the_file_the_call_uses(tmp_path, tool):
    """`docs/../protected/a` and `docs/alias/a` start with docs/, but the file is in protected/."""
    root = _workspace(tmp_path)
    (root / "docs").mkdir()
    _link_dir(root / "docs" / "alias", root / "protected")
    source = {"args": {"url": "^https://github.com/a/b$"}} if tool == "git_clone" else {}  # a clone needs this too
    policy = Policy([{"tool": tool, "path": "docs/**", **source, "action": ALLOW},
                     {"tool": "*", "action": DENY, "reason": "the rest"}], workspace_root=root)
    listed = tool in LISTS

    def decide(path: str) -> str:
        return policy.decide(tool, {TOOLS[tool]: [path]} if listed else _args(tool, path)).action
    assert decide("docs/a") == ALLOW
    assert decide("x/../docs/a") == ALLOW
    for path in ("docs/../protected/a", "docs/alias/a", "../docs/a"):
        assert decide(path) == DENY, path
    # Behind the link this is protected/a; with `..` taken out of the text first it is docs/protected/a.
    assert decide("docs/alias/../protected/a") == (ALLOW if _dots_first(tool) else DENY)
    if listed:  # each file must be covered, not one of them
        assert policy.decide(tool, {TOOLS[tool]: ["docs/a", "protected/a"]}).action == DENY


class _Sandbox:
    def __init__(self):
        self.commands: list[str] = []

    async def exec(self, command, **_kwargs):
        self.commands.append(command)
        return 0, ""


@pytest.mark.parametrize("resolve", ["host", "windows"])
def test_a_file_tool_uses_the_file_its_path_is_decided_on(tmp_path, monkeypatch, resolve):
    """With `..` behind a link too: Linux and macOS follow the link first, Windows takes `..` out of the text first."""
    if resolve == "windows":  # a stand-in: Windows' own Path.resolve does this
        monkeypatch.setattr(fileops, "resolve_path", lambda p: Path(os.path.normpath(p)).resolve())
    root = _workspace(tmp_path)
    (root / "src" / "protected").mkdir()
    for folder in ("src", "deep"):
        (root / folder / "protected" / "a").write_text(f"in {folder}\n", encoding="utf-8")
    _link_dir(root / "src" / "far", root / "deep" / "dir")
    used, other = ("src", "deep") if os.name == "nt" or resolve == "windows" else ("deep", "src")
    path = "src/far/../protected/a"
    for tool in (*NATIVE, *OVER_MCP, "delegate_edit"):
        args = _args(tool, path)
        source = {"args": {"url": "^https://github.com/a/b$"}} if tool == "git_clone" else {}
        for folder, expected in ((used, ALLOW), (other, DENY)):
            rules = [{"tool": tool, "path": [f"{folder}/protected/**", "src/ok.py"], **source, "action": ALLOW},
                     {"tool": tool, "action": DENY}]
            assert Policy(rules, workspace_root=root).decide(tool, args).action == expected, (tool, folder)
        rules = [{"tool": tool, "path": f"{used}/protected/**", "action": ASK}]
        assert Policy(rules, workspace_root=root).decide(tool, args).action == ASK, tool

    sandbox = _Sandbox()
    ws = Workspace(root, sandbox, tmp_path / "repos", 8000)
    files = ws.files
    assert f"in {used}" in files.read_file(path)
    assert files.search("in", path).startswith(f"{used}/protected/a:")
    assert files.list_files("src/far/../protected") == f"{used}/protected/a"
    assert delegate_edit.read_inputs(files, [path], 1000) == {f"{used}/protected/a": f"in {used}\n"}
    files.edit_file(path, "in", "edited in")
    assert (root / used / "protected" / "a").read_text(encoding="utf-8") == f"edited in {used}\n"
    files.write_file(path, "written")
    assert (root / used / "protected" / "a").read_text(encoding="utf-8") == "written"
    assert (root / other / "protected" / "a").read_text(encoding="utf-8") == f"in {other}\n"
    asyncio.run(ws.git_clone("https://github.com/a/b", "src/far/../protected/r"))
    assert sandbox.commands[-1].split()[-1] == f"{used}/protected/r"


def _case_ignoring_fnmatch(monkeypatch) -> None:
    """A stand-in for fnmatch on a Windows host, which ignores case."""
    def match(name: str, pattern: str) -> bool:
        return fnmatch.fnmatchcase(ntpath.normcase(name), ntpath.normcase(pattern))
    monkeypatch.setattr(policy_module, "fnmatch", SimpleNamespace(fnmatch=match, fnmatchcase=fnmatch.fnmatchcase))


def test_an_allow_rule_compares_the_exact_spelling_on_every_host(tmp_path, monkeypatch):
    """A runner's disk and a hosted CLI's container may hold both Docs and docs, whatever this host's disk does."""
    _case_ignoring_fnmatch(monkeypatch)
    root = _workspace(tmp_path)
    for tool, policy_args in (("write_file", {"remote": True}), ("mcp__docs__read", {"mcp_servers": ["docs"]}),
                              *((tool, {"workspace_root": root}) for tool in (*HOSTED, "apply_patch"))):
        key = TOOLS.get(tool, "path")
        policy = Policy([{"tool": tool, "path": "docs/**", "action": ALLOW}, {"tool": tool, "action": DENY}],
                        **policy_args)
        for path, expected in (("docs/a", ALLOW), ("Docs/a", DENY)):
            value = [path] if tool in LISTS else path
            assert policy.decide(tool, {key: value}).action == expected, (tool, path)
    for action in (ASK, DENY):  # an ask or a deny is still read broadly
        policy = Policy([{"tool": "Write", "path": GLOB, "action": action}], workspace_root=root)
        assert policy.decide("Write", {"file_path": "/workspace/Protected/new"}).action == action


@pytest.mark.parametrize("command", ["rm -rf Build", "rm -rf DIST/x", "rm Scratch/a", "rm a.PYC"])
def test_deleting_outside_the_scratch_folders_is_asked_on_every_host(monkeypatch, command):
    """The command runs on Linux or on a runner, where Build need not be build."""
    _case_ignoring_fnmatch(monkeypatch)
    assert Policy().decide("run_shell", {"command": command}).action == ASK
    assert Policy().decide("run_shell", {"command": "rm -rf build dist/x scratch/a a.pyc"}).action == ALLOW


# Links on a Windows host. The Windows calls are stand-ins, so that these run everywhere; the tests above that make
# links or name new files run against the real ones in the Windows jobs.
FILE_NOT_FOUND, PATH_NOT_FOUND, ACCESS_DENIED = 2, 3, 5


def _windows_host(monkeypatch, errors: dict[str, int] | None = None, reparse: tuple[str, ...] = ()) -> None:
    """GetFileAttributesW as ctypes calls it: a signed int unless the function's restype says otherwise, all bits set
    when it fails. `errors` and `reparse` name the entries that fail otherwise, or are reparse points."""
    last = [0]

    class Attributes:
        argtypes, restype = None, ctypes.c_int

        def __call__(self, path: str) -> int:
            name = Path(path).name
            last[0] = (errors or {}).get(name, 0 if os.path.lexists(path) else FILE_NOT_FOUND)
            raw = 0xFFFFFFFF if last[0] else 0x410 if name in reparse else 0x10
            return self.restype(raw).value
    kernel32 = SimpleNamespace(GetFileAttributesW=Attributes())
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last[0], raising=False)
    monkeypatch.setattr(storage, "_get_file_attributes", storage._get_file_attributes.__wrapped__)
    windows = SimpleNamespace(**{**vars(os), "name": "nt"})
    monkeypatch.setattr(storage, "os", windows)
    monkeypatch.setattr(policy_paths, "os", windows)
    monkeypatch.setattr(policy_module, "os", windows)


def test_a_missing_file_is_no_link(tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    (tmp_path / "folder").mkdir()
    _link_dir(tmp_path / "link", tmp_path / "folder")
    for name in ("missing", "missing/below", "file", "file/below"):
        assert not storage.is_reparse_point(tmp_path / name), name
    assert storage.is_reparse_point(tmp_path / "link")


def test_only_a_missing_file_is_no_link_when_windows_cannot_tell(tmp_path, monkeypatch):
    (tmp_path / "junction").mkdir()
    (tmp_path / "folder").mkdir()
    _windows_host(monkeypatch, {"gone": PATH_NOT_FOUND, "locked": ACCESS_DENIED, "odd": 123}, ("junction",))
    assert not storage.is_reparse_point(tmp_path / "missing")
    assert not storage.is_reparse_point(tmp_path / "gone")
    assert not storage.is_reparse_point(tmp_path / "folder")
    assert storage.is_reparse_point(tmp_path / "junction")
    for name in ("locked", "odd"):
        assert storage.is_reparse_point(tmp_path / name), name
    # Windows may report a file as missing only because its path is longer than it takes.
    assert storage.is_reparse_point(tmp_path / "/".join(["long" * 10] * 7))


def test_a_new_file_is_followed_on_a_windows_host(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    _windows_host(monkeypatch)
    assert Policy(workspace_root=root).decide("Write", {"file_path": "/workspace/new/dir/a"}).action == ALLOW
    policy = Policy([{"tool": "Write", "path": GLOB, "action": ASK, "reason": "sensitive"}], workspace_root=root)
    assert policy.decide("Write", {"file_path": "/workspace/src/new"}).action == ALLOW
    assert policy.decide("Write", {"file_path": "/workspace/x/../protected/new"}).reason == "sensitive"


@pytest.mark.parametrize("name", ["C:/a", "b:c", "alias./a", "alias /a", "aux", "NUL.txt", "com1/a", "a?b", "PROTEC~1/a"])
def test_a_name_that_windows_reads_as_another_cannot_be_followed_there(tmp_path, monkeypatch, name):
    """The container may have a link of that very name; the host would look at something else."""
    root = _workspace(tmp_path)
    _windows_host(monkeypatch)
    path = f"/workspace/{name}"
    assert Policy(workspace_root=root).decide("Write", {"file_path": path}).action == ASK
    decision = Policy([{"tool": "Write", "path": GLOB, "action": ASK}], workspace_root=root).decide(
        "Write", {"file_path": path})
    assert (decision.action, decision.undecided) == (DENY, True)
    for other in ("auxiliary.py", "console/a", ".env", "a.b.c", "x y"):
        assert Policy(workspace_root=root).decide("Write", {"file_path": f"/workspace/{other}"}).action == ALLOW, other


def test_a_link_kept_as_a_plain_file_cannot_be_followed(tmp_path, monkeypatch):
    """Some shared disks show a Windows host the container's link as a file that starts with XSym and a newline. The
    container follows it, and it follows no path through any other file."""
    root = _workspace(tmp_path)
    (root / "alias").write_bytes(b"XSym\n0009\n0123456789abcdef0123456789abcdef\nprotected\n")
    (root / "plain").write_bytes(b"XSymbols are listed here\n")
    (root / "empty").write_bytes(b"")
    (root / "locked").write_bytes(b"x")
    _windows_host(monkeypatch)
    opened = Path.open

    def open_file(self, *args, **kwargs):
        if self.name == "locked":
            raise PermissionError(13, "in use")
        return opened(self, *args, **kwargs)
    monkeypatch.setattr(Path, "open", open_file)
    ruled = Policy([{"tool": "Write", "path": GLOB, "action": ASK}], workspace_root=root)
    for path in ("alias", "alias/a", "alias/", "x/../alias/a", "plain/a", "locked"):
        args = {"file_path": f"/workspace/{path}"}
        assert Policy(workspace_root=root).decide("Write", args).action == ASK, path
        decision = ruled.decide("Write", args)
        assert (decision.action, decision.undecided) == (DENY, True), path
    for path in ("plain", "empty", "src", "src/new", "new/dir/a"):
        assert ruled.decide("Write", {"file_path": f"/workspace/{path}"}).action == ALLOW, path


CASELESS = {"Write": "file_path", "NotebookEdit": "notebook_path", "write_file": "path", "mcp__harness__write_file": "path",
            "git_clone": "dest", "generate_image": "filename", "mcp__docs__read": "path", **LISTS}


@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("tool", sorted(CASELESS))
def test_an_ask_or_deny_pattern_on_a_path_ignores_case_on_a_windows_host(tmp_path, monkeypatch, tool, action):
    """The disk ignores it, so PROTECTED/new is in the folder protected, as it is for a rule on `path`."""
    _windows_host(monkeypatch)
    key = CASELESS[tool]
    clone = {"url": "https://github.com/a/b"} if tool == "git_clone" else {}
    for pattern in ("^(/workspace/)?protected/", "^(/workspace/)?Protected/", "(?s)^(/workspace/)?protected/.*"):
        policy = Policy([{"tool": tool, "args": {key: pattern}, "action": action, "reason": "sensitive"}],
                        workspace_root=_workspace(tmp_path), mcp_servers=["docs"])
        for path in ("PROTECTED/new", "protected/new"):
            assert policy.decide(tool, {key: ["src/a", path] if tool in LISTS else path, **clone}).reason == "sensitive"
        assert policy.decide(tool, {key: ["src/a"] if tool in LISTS else "src/a", **clone}).reason != "sensitive"


def test_other_patterns_keep_their_case_on_a_windows_host(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    if os.name != "nt":  # where the disk tells the two apart
        policy = Policy([{"tool": "Write", "args": {"file_path": "/protected/"}, "action": DENY}], workspace_root=root)
        assert policy.decide("Write", {"file_path": "/workspace/PROTECTED/new"}).action == ALLOW
    _windows_host(monkeypatch)
    allow = Policy([{"tool": "Write", "args": {"file_path": "^/workspace/docs/"}, "action": ALLOW},
                    {"tool": "Write", "action": DENY}], workspace_root=root)
    assert allow.decide("Write", {"file_path": "/workspace/docs/a"}).action == ALLOW
    assert allow.decide("Write", {"file_path": "/workspace/Docs/a"}).action == DENY
    command = Policy([{"tool": "run_shell", "args": {"command": "^make deploy"}, "action": DENY}])
    assert command.decide("run_shell", {"command": "make deploy"}).action == DENY
    assert command.decide("run_shell", {"command": "make DEPLOY"}).action == ALLOW


def test_a_path_pattern_that_cannot_ignore_case_is_not_passed_over(tmp_path, monkeypatch):
    """A back-reference has no form that ignores case, so on a Windows host such a rule settles what it matches as it is
    written, and refuses the rest."""
    _windows_host(monkeypatch)
    policy = Policy([{"tool": "Write", "args": {"file_path": r"/(x+)-\1/"}, "action": ASK, "reason": "sensitive"}],
                    workspace_root=_workspace(tmp_path))
    assert policy.decide("Write", {"file_path": "/workspace/xx-xx/a"}).reason == "sensitive"
    decision = policy.decide("Write", {"file_path": "/workspace/src/a"})
    assert (decision.action, decision.undecided) == (DENY, True)


def test_a_link_to_a_drive_leaves_the_workspace(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    if os.name == "nt":
        (tmp_path / "outside").mkdir()
        _link_dir(root / "out", tmp_path / "outside")
    else:
        os.symlink("C:\\outside", root / "out")
        _windows_host(monkeypatch)
    for path in ("/workspace/out/a", "/workspace/out/../a"):
        assert Policy(workspace_root=root).decide("Write", {"file_path": path}).action == ASK, path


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
        if _dots_first(tool):  # the file is settings.json at the workspace root there
            assert decision.action == ALLOW, tool
        else:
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


def _hosted_session(m: Manager, workspace: Path, backend: str) -> None:
    m.db.sessions.insert_session({"id": "s1", "title": "t", "project": "p", "target": "tower", "model": "m",
                                  "backend": backend, "status": "running", "workspace": str(workspace),
                                  "created_at": 1.0, "updated_at": 1.0, "context": [], "run": {"run_id": "r"}})


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"])
def test_a_hosted_change_with_a_control_character_in_its_path_is_refused(tmp_path, tool):
    m = Manager(make_cfg(tmp_path))
    try:
        _hosted_session(m, tmp_path, "claude")
        m.runner.policy = lambda s: Policy([{"tool": tool, "action": ASK}])
        cli = _Cli()
        request = {"tool_name": tool, "tool_use_id": "t1", "input": _args(tool, "/workspace/a\u202etxt")}
        asyncio.run(asyncio.wait_for(m.runner._authorize_cli("s1", cli, "r1", request), 10))
        assert [a[0] for a in cli.answers] == ["deny"] and "control character" in cli.answers[0][1]
        assert m.db.sessions.approvals("s1") == []
    finally:
        m.db.close()


def test_a_hosted_notebook_edit_waits_for_the_owner_unless_the_notebook_is_in_the_workspace(tmp_path):
    m = Manager(make_cfg(tmp_path))

    async def answer(call_id: str, args: dict, approve: bool | None) -> str:
        """What the CLI is told; `approve` is the owner's answer to the card, None where there must be none."""
        cli = _Cli()
        request = {"tool_name": "NotebookEdit", "tool_use_id": call_id, "input": {**args, "new_source": "x"}}
        asked = asyncio.create_task(m.runner._authorize_cli("s1", cli, call_id, request))
        while approve is not None and not (cards := m.db.sessions.pending_approvals("s1")):
            assert not asked.done(), cli.answers
            await asyncio.sleep(0.01)
        if approve is not None:
            assert cards[0]["args"]["notebook_path"] == args["notebook_path"]
            m.decide("s1", cards[0]["id"], approve=approve)
        await asked
        return cli.answers[0][0]

    async def body():
        inside, outside = "/workspace/a.ipynb", "/tmp/a.ipynb"
        assert await answer("t1", {"notebook_path": inside}, None) == "allow"
        assert m.db.sessions.approvals("s1") == []
        assert await answer("t2", {"notebook_path": outside, "file_path": inside}, False) == "deny"
        assert await answer("t3", {"notebook_path": outside}, True) == "allow"
    try:
        _hosted_session(m, tmp_path, "claude")
        asyncio.run(asyncio.wait_for(body(), 20))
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


# A moved file: Codex names the new path beside the old one, in the change's kind.
def _codex_change(path: str, move_path: str | None = None):
    translator = CodexTranslator()
    kind = {"type": "update", "move_path": move_path}
    translator.translate({"method": "item/started", "params": {"item": {
        "id": "i1", "type": "fileChange", "changes": [{"path": path, "kind": kind, "diff": "@@ -1 +1 @@\n-a\n+b\n"}]}}})
    [event] = translator.translate({"id": 1, "method": FILE_APPROVAL, "params": {"itemId": "i1"}})
    assert isinstance(event, PermissionRequest)
    return event


@pytest.mark.parametrize("moved", ["/workspace/protected/a", "protected/a", "/workspace/x/../protected/a"])
@pytest.mark.parametrize("action", [ASK, DENY])
def test_a_moved_file_is_decided_on_its_new_path_too(tmp_path, action, moved):
    policy = Policy([{"tool": "apply_patch", "path": GLOB, "action": action}], workspace_root=_workspace(tmp_path))
    event = _codex_change("/workspace/src/a", moved)
    assert policy.decide(event.tool, event.args).action == action
    plain = _codex_change("/workspace/src/a")
    assert policy.decide(plain.tool, plain.args).action == ALLOW


@pytest.mark.parametrize("moved", ["/workspace/.claude/settings.json", "/etc/x"])
def test_a_move_out_of_the_workspace_or_into_dot_claude_is_asked_and_the_card_names_it(tmp_path, moved):
    m = Manager(make_cfg(tmp_path))
    try:
        root = _workspace(tmp_path)
        _hosted_session(m, root, "codex")
        m.runner.policy = lambda s: Policy(workspace_root=root)
        event, cli = _codex_change("/workspace/src/a", moved), _Cli()
        request = {"tool_name": event.tool, "tool_use_id": "t1", "input": event.args}

        async def body():
            task = asyncio.create_task(m.runner._authorize_cli("s1", cli, "r1", request))
            for _ in range(500):
                if task.done() or m.db.sessions.pending_approvals("s1"):
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(body())
        assert cli.answers == [], "the move was allowed without a card"
        [card] = m.db.sessions.pending_approvals("s1")
        assert card["args"]["file_paths"] == ["/workspace/src/a", moved]
    finally:
        m.db.close()


def test_a_clone_on_a_runner_goes_where_it_was_decided(tmp_path):
    """Only a repository's name loses its `.git`; a destination that was given is used as it is."""
    runner, root = _runner(tmp_path), _workspace(tmp_path)
    runner.workspace = lambda _sid, create=False: root
    ran = []
    runner.run_sandboxed = lambda _rid, _sid, _ws, command, *_a, **_k: ran.append(command) or {"code": 0, "output": ""}
    policy = Policy([{"tool": "git_clone", "path": "new/**", "action": DENY}], remote=True)
    url = "https://github.com/a/new.git"
    assert policy.decide("git_clone", {"url": url}).action == DENY
    assert policy.decide("git_clone", {"url": url, "dest": "new.git"}).action == ALLOW
    assert runner.op_git_clone("r-1", {"session": "s-1", "url": url, "dest": "new.git"}).endswith("into new.git")
    assert runner.op_git_clone("r-2", {"session": "s-1", "url": url}).endswith("into new")
    assert [command.split()[-1].strip("'") for command in ran] == ["new.git", "new"]


@needs_pinned_dirs  # so not on Windows, where a name can't hold a backslash
def test_a_backslash_in_a_hosted_path_is_part_of_a_name(tmp_path):
    """The CLIs run on Linux, where `b\\c` is one name, here of a link."""
    root = _workspace(tmp_path)
    os.symlink("protected", root / "b\\c")
    os.symlink("/etc", root / "e\\f")
    os.symlink("b\\c", root / "alias")
    policy = Policy([{"tool": ["Write", "Read", "apply_patch"], "path": GLOB, "action": DENY}], workspace_root=root)
    for path in ("/workspace/b\\c/a", "b\\c/a", "/workspace/alias/a"):
        assert policy.decide("Write", {"file_path": path}).action == DENY, path
        assert policy.decide("Read", {"file_path": path}).action == DENY, path
        event = _codex_change(path)
        assert policy.decide(event.tool, event.args).action == DENY, path
    for tool, key in HOSTED.items():
        assert Policy(workspace_root=root).decide(tool, {key: "/workspace/e\\f/passwd"}).action == ASK, tool
    assert Policy(workspace_root=root).decide("Glob", {"pattern": "e\\f/*"}).action == ASK
    event = _codex_change("e\\f/passwd")
    assert event.args["file_paths"] == ["/workspace/e\\f/passwd"]
    assert Policy(workspace_root=root).decide(event.tool, event.args).action == ASK


def test_an_allow_rule_on_a_path_does_not_settle_where_a_clone_comes_from(tmp_path):
    root = _workspace(tmp_path)
    policy = Policy([{"tool": "*", "path": "docs/**", "action": ALLOW}], workspace_root=root)
    assert policy.decide("git_clone", {"url": "https://example.invalid/a/r", "dest": "docs/r"}).action == ASK
    assert policy.decide("git_clone", {"url": "https://github.com/a/r", "dest": "docs/r"}).action == ALLOW
    assert policy.decide("write_file", {"path": "docs/r"}).action == ALLOW
    named = Policy([{"tool": "git_clone", "path": "docs/**", "args": {"url": r"^https://example\.invalid/"},
                     "action": ALLOW}], workspace_root=root)
    assert named.decide("git_clone", {"url": "https://example.invalid/a/r", "dest": "docs/r"}).action == ALLOW
    assert named.decide("git_clone", {"url": "https://example.invalid/a/r", "dest": "src/r"}).action == ASK


def test_an_allow_rule_on_a_path_does_not_cover_a_glob_pattern_that_leaves_the_workspace(tmp_path):
    root = _workspace(tmp_path)
    (tmp_path / "outside").mkdir()
    _link_dir(root / "x" / "out", tmp_path / "outside")
    policy = Policy([{"tool": "*", "path": "**", "action": ALLOW}], workspace_root=root)
    for args in ({"pattern": "/etc/*"}, {"pattern": "../../etc/*"}, {"path": "x", "pattern": "../../etc/*"},
                 {"path": "/workspace/x", "pattern": "/etc/*"}, {"path": "x", "pattern": "out/*"}):
        assert policy.decide("Glob", args).action == ASK, args
    for args in ({"pattern": "**/*.py"}, {"path": "x", "pattern": "*.md"}, {"pattern": "/workspace/x/*"}):
        assert policy.decide("Glob", args).action == ALLOW, args


OUTSIDE = ("/tmp/a", "/proc/self/cwd/protected/a")


@pytest.mark.parametrize("seen", [True, False], ids=["workspace", "no-workspace"])
@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("condition", [{"path": GLOB}, {"args": {"file_path": "^protected/"}}], ids=["path", "args"])
def test_a_hosted_path_outside_the_workspace_is_asked_whatever_a_later_rule_allows(tmp_path, condition, action, seen):
    """It may lead back into the workspace, as /proc/self/cwd does, and only the container knows. The owner decides."""
    root = _workspace(tmp_path) if seen else None
    rule = {"tool": ["Read", "Write"], **condition, "action": action, "reason": "sensitive"}
    named = {"tool": "*", "args": {"file_path": "^/(tmp|proc)/"}, "action": ALLOW}
    for later in ([], [{"tool": "*", "action": ALLOW}], [named],
                  [{"tool": "*", "action": ASK, "smart_eligible": True}]):
        policy = Policy([rule, *later], workspace_root=root)
        for tool, path in itertools.product(("Read", "Write"), OUTSIDE):
            decision = policy.decide(tool, {"file_path": path})
            assert (decision.action, decision.undecided, decision.smart_eligible) == (ASK, False, False), (tool, path)
    stricter = Policy([rule, {"tool": "*", "action": DENY, "reason": "the rest"}], workspace_root=root)
    assert stricter.decide("Read", {"file_path": "/tmp/a"}).reason == "the rest"
    for path in ("~/a", "/workspace/b\\c/a", *(["/workspace/x/../a"] if root is None else [])):  # not known at all
        assert Policy([rule], workspace_root=root).decide("Write", {"file_path": path}).action == DENY, path


@needs_pinned_dirs  # so not on Windows, where this link can't be made
def test_a_link_out_of_the_workspace_is_asked_under_a_rule_on_paths(tmp_path):
    root = _workspace(tmp_path)
    os.symlink("/usr/bin/env", root / "env")
    policy = Policy([{"tool": "*", "path": GLOB, "action": DENY}], workspace_root=root)
    for tool in ("Read", "Write"):
        assert policy.decide(tool, {"file_path": "/workspace/env"}).action == ASK, tool
    paths = ["/workspace/env", "/workspace/protected/a"]
    assert policy.decide("apply_patch", {"file_paths": paths}).action == DENY
    assert policy.decide("apply_patch", {"file_paths": ["/workspace/env", "~/a"]}).action == DENY


@pytest.mark.parametrize("tool", ["Read", "Write", "apply_patch"])
def test_an_allow_rule_that_names_a_place_outside_the_workspace_and_comes_first_holds(tmp_path, tool):
    key = "file_paths" if tool in LISTS else "file_path"
    allow = {"tool": tool, "args": {key: "^/tmp/"}, "action": ALLOW}

    def decide(rules: list, *paths: str) -> str:
        return Policy(rules, workspace_root=_workspace(tmp_path)).decide(
            tool, {key: list(paths) if tool in LISTS else paths[0]}).action
    for rules in ([allow], [allow, {"tool": "*", "path": GLOB, "action": DENY}]):
        assert decide(rules, "/tmp/a") == ALLOW
        assert decide(rules, "/opt/a") == ASK
    if tool in LISTS:
        assert decide([allow], "/tmp/a", "/opt/a") == ASK
    if tool != "Read":  # a rule that doesn't name the place says nothing about a change there
        assert decide([{"tool": tool, "action": ALLOW}], "/proc/self/cwd/.claude/settings.json") == ASK


@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize(("tool", "key"), [("Write", "file_path"), ("write_file", "path")])
def test_a_rule_for_everything_but_one_folder_leaves_that_folder_alone(tmp_path, tool, key, action):
    root = _workspace(tmp_path)
    policy = Policy([{"tool": tool, "args": {key: "^(?!/workspace/docs/)"}, "action": action}], workspace_root=root)
    assert policy.decide(tool, {key: "/workspace/docs/a"}).action == ALLOW
    for path in ("/workspace/src/a", "/workspace/docs/../src/a"):
        assert policy.decide(tool, {key: path}).action == action, path
    short = Policy([{"tool": tool, "args": {key: "^protected/"}, "action": action}], workspace_root=root)
    assert short.decide(tool, {key: "/workspace/protected/a"}).action == action
    assert short.decide(tool, {key: "/workspace/docs/a"}).action == ALLOW


def test_an_allow_rule_on_a_path_argument_that_the_call_leaves_out_settles_no_more_than_the_path(tmp_path):
    root = _workspace(tmp_path)
    search = Policy([{"tool": "Glob", "args": {"path": "^/workspace"}, "action": ALLOW}], workspace_root=root)
    for args in ({"pattern": "/home/agent/.claude/**"}, {"pattern": "../../etc/*"}, {"path": "", "pattern": "/etc/*"}):
        assert search.decide("Glob", args).action == ASK, args
    assert search.decide("Glob", {"pattern": "*.py"}).action == ALLOW
    url = {"url": "https://example.invalid/x/r"}
    clone = Policy([{"tool": "git_clone", "args": {"dest": "^r"}, "action": ALLOW}], workspace_root=root)
    assert clone.decide("git_clone", url).action == ASK
    assert clone.decide("git_clone", {**url, "dest": "r"}).action == ALLOW  # the call gives what the rule names
    both = Policy([{"tool": "git_clone", "args": {"dest": "^r", "url": r"^https://example\.invalid/"}, "action": ALLOW}],
                  workspace_root=root)
    assert both.decide("git_clone", url).action == ALLOW


@pytest.mark.parametrize("action", [ASK, DENY])
@pytest.mark.parametrize("pattern", [r"^protected/", r"^/workspace/protected/", r"^protected/a$"])
@pytest.mark.parametrize("tool", sorted({**HOSTED, **LISTS}))
def test_a_rule_on_a_path_argument_is_tried_on_each_path_and_in_both_forms(tmp_path, tool, pattern, action):
    args = {**HOSTED, **LISTS}
    policy = Policy([{"tool": tool, "args": {args[tool]: pattern}, "action": action, "reason": "sensitive"}],
                    workspace_root=_workspace(tmp_path))
    for path in ("/workspace/protected/a", "protected/a", "/workspace/x/../protected/a"):
        value = ["/workspace/src/ok.py", path] if tool in LISTS else path
        assert policy.decide(tool, {args[tool]: value}).reason == "sensitive", path
    value = ["/workspace/src/protected/a"] if tool in LISTS else "/workspace/src/protected/a"
    assert policy.decide(tool, {args[tool]: value}).reason != "sensitive"


def test_an_allow_rule_on_a_list_of_paths_needs_each_of_them(tmp_path):
    policy = Policy([{"tool": "apply_patch", "args": {"file_paths": "^/workspace/docs/"}, "action": ALLOW},
                     {"tool": "apply_patch", "action": DENY}], workspace_root=_workspace(tmp_path))
    assert policy.decide("apply_patch", {"file_paths": ["/workspace/docs/a", "/workspace/docs/b"]}).action == ALLOW
    assert policy.decide("apply_patch", {"file_paths": ["/workspace/docs/a", "/workspace/src/b"]}).action == DENY
    loose = Policy([{"tool": "apply_patch", "args": {"file_paths": "/docs/"}, "action": ALLOW},
                    {"tool": "apply_patch", "action": DENY}], workspace_root=_workspace(tmp_path))
    assert loose.decide("apply_patch", {"file_paths": ["/workspace/docs/a", "/workspace/src/b"]}).action == DENY


@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_a_path_longer_than_a_path_can_be_is_refused(tmp_path, tool, remote):
    policy = Policy([{"tool": tool, "path": GLOB, "action": ASK}], workspace_root=None if remote else tmp_path,
                    remote=remote)
    for path in ("/a" * 2100, "a/" * 2100):
        decision = policy.decide(tool, _args(tool, path))
        assert decision.action == DENY and "4096" in decision.reason
    assert "4096" not in policy.decide(tool, _args(tool, "a" * 4096)).reason
