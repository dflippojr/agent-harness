"""Approval policy: decides allow / ask / deny for each tool call.

This is a usability gate, not the security boundary; the sandbox is. Shell classification is heuristic and
errs toward asking.

A rule's `args` patterns (the owner's and the built-in ones) are matched against arguments the model chose, with
re's meaning but through pattern_search: with a time limit, and releasing the interpreter lock, so the runner can
decide in a worker thread while the event loop keeps running.

Patterns are prepared (written out and compiled, and validated) once per rule set, when its policy is loaded
(Policy.load), under one load time limit (LOAD_SECONDS) for all of them; built-in rules' patterns go first. The
prepared rules are kept by rule set, apart from pattern_search's shared search cache, and every Policy built from the
same rules reuses them. A decision only matches: its Budget covers matching, never preparing. A rule whose pattern
was refused, or not prepared within the load limit, is a DENY when a call reaches it (Decision.undecided, with the
reason); the rules before it decide as usual. A refused pattern stays refused; one not prepared within the load limit
is prepared again by the first load after RETRY_SECONDS (a load of its own, never a decision), and its rule denies
until then. A match that runs past the decision's Budget raises SearchTimeLimit out of `decide`, which callers treat
as a denial, never as "no match".
"""

from __future__ import annotations

import hashlib
import json
import fnmatch
import os
import posixpath
import logging
import re
import shlex
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .pattern_search import Budget, Compiled, SearchTimeLimit, compile_pattern
from .policy_paths import HOSTED_PATHS, NATIVE_PATHS, NOT_FOLLOWED, PADDED, PATH_ARGUMENTS, TOO_LONG, CallPaths, folded
from .storage import is_reparse_point
from .tools import normalize_path

ALLOW, ASK, DENY = "allow", "ask", "deny"
UNDECIDED = "a policy rule could not be decided: "
LOAD_SECONDS = 2.0  # preparing every pattern of one rule set, once, when its policy is loaded
LOADED_RULE_SETS = 64  # rule sets whose prepared patterns are kept
RETRY_SECONDS = 10.0  # how long a load keeps patterns not prepared within LOAD_SECONDS before preparing them again
log = logging.getLogger(__name__)

# Paths an agent may delete without asking (matched against normalized paths; /tmp is container-local).
SCRATCH_GLOBS = ["/tmp", "/tmp/*", "scratch", "scratch/*", "*__pycache__*", "*.pyc", ".pytest_cache*",
                 "*/.pytest_cache*", "build", "build/*", "dist", "dist/*", "*.egg-info", "*.egg-info/*"]

DEFAULT_RULES: list[dict] = [
    {"tool": ["run_shell", "Bash", "exec_command"], "network": True, "action": ASK,
     "reason": "command needs network access"},
    {"tool": ["run_shell", "Bash", "exec_command"], "shell": "git_push", "action": ASK,
     "reason": "git push"},
    {"tool": ["run_shell", "Bash", "exec_command"],
     "shell": "git_discard", "action": ASK,
     "reason": "discards uncommitted work"},
    {"tool": ["run_shell", "Bash", "exec_command"], "shell": "delete", "action": ASK,
     "reason": "deletes files outside the scratch area"},
    {"tool": ["run_shell", "Bash", "exec_command"], "shell": "opaque", "action": ASK,
     "reason": "cannot determine what the shell command does"},
    # Claude Code reads stay in /workspace (#370): the shared login volume holds every Claude session's history.
    {"tool": "Read", "workspace_read": "file_path", "action": ALLOW},
    {"tool": ["Glob", "Grep", "LS"], "workspace_read": "path", "action": ALLOW},
    {"tool": ["Read", "Glob", "Grep", "LS"], "action": ASK, "reason": "reads a file outside /workspace"},
    *({"tool": tool, "workspace_path": HOSTED_PATHS[tool], "action": ALLOW}  # the argument the tool writes to
      for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit")),
    {"tool": ["Edit", "Write", "MultiEdit", "NotebookEdit"], "action": ASK,
     "reason": "changes a file outside /workspace or uses an unrecognized path"},
    {"tool": ["WebFetch", "WebSearch"], "action": ASK, "reason": "uses Claude Code web access"},
    {"tool": "Bash", "action": ASK, "reason": "runs a Claude Code shell command", "smart_eligible": True},
    {"tool": "apply_patch", "workspace_paths": "file_paths", "action": ALLOW},
    {"tool": "apply_patch", "action": ASK,
     "reason": "changes a file outside /workspace or uses an unrecognized path"},
    {"tool": "git_clone", "args": {"url": r"^(local:|https://(github\.com|gitlab\.com|codeberg\.org)/)"},
     "action": ALLOW},
    {"tool": "git_clone", "action": ASK, "reason": "clone from a host that isn't on the allowlist"},
    {"tool": "restart_service", "action": ASK, "reason": "restarts a homelab service"},
    {"tool": "rebuild_service", "action": ASK, "reason": "rebuilds and recreates a homelab service"},
]

# Added for projects with a repo: the daemon publishes the session branch, the user reviews and merges it.
REPO_RULES: list[dict] = [
    {"tool": ["run_shell", "Bash", "exec_command"], "shell": "git_push", "action": DENY,
     "reason": "the session branch is published by the harness; the user merges or pushes it from the review screen"},
]


# Always asked, whatever the project rules say (a project rule can still deny them). The memory library also refuses
# these writes without an approved approval, so the policy isn't the only gate.
ALWAYS_ASK: dict[str, str] = {
    "memory_edit": "changes your memory library",
    "memory_write": "changes your memory library",
    "open_claude_remote_control": "starts Claude Code Remote Control in a project folder on this PC",
}

# Edits under the workspace's .claude/ folder are asked even when a project rule would allow them (#531): hosted
# Claude Code ignores project settings, but a file there could still change a later Claude session on that folder.
CLAUDE_DIR_REASON = "changes Claude Code settings under .claude/"
_FILE_CHANGES = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "write_file", "edit_file"}


# Hosted Claude Code sees the daemon's own tools through the harness MCP server as mcp__harness__<tool> (#300). They are
# decided as the native tool they name, so project rules and defaults apply unchanged. Native client servers are
# separately allowlisted per session and retain their full names for rules.
MCP_SERVER = "harness"
MCP_PREFIX = f"mcp__{MCP_SERVER}__"


def canonical_args(args) -> str:
    """A call's arguments as one text form, the only way two calls' arguments are compared (#1063): key order does
    not count, JSON types do. Python's == takes true for 1, false for 0 and 1 for 1.0, nested too; this does not
    (and NaN, which never equals itself as a float, still matches its own text)."""
    return json.dumps(args, sort_keys=True)


def reusable_decision(name: str, args: dict) -> bool:
    """Whether a decision made for these arguments may answer another request with the same ones. Not for a Codex
    network request (`exec_command`, `network`) that lacks a host, protocol or port: two such requests can have equal
    arguments and different targets (#1255). The harness's own shell tools name no target and are not affected."""
    if name != "exec_command" or not args.get("network"):
        return True
    return all(args.get(key) for key in ("host", "protocol", "port"))


def harness_tool_names(bare: str) -> tuple[str, str]:
    """The names a harness tool's call is asked and recorded under: native, and over MCP (mcp__harness__<tool>)."""
    return bare, MCP_PREFIX + bare


def mcp_harness_tool(name: str) -> str | None:
    """The harness tool behind a Claude Code MCP tool name (mcp__harness__web_search -> web_search), else None."""
    bare = name[len(MCP_PREFIX):] if name.startswith(MCP_PREFIX) else ""
    return bare or None


@dataclass
class Decision:
    action: str
    reason: str = ""
    smart_eligible: bool = False
    undecided: bool = False  # a DENY because a rule could not be decided (time limit, refused pattern, busy)


_GLOB_CHARS = re.compile(r"[*?\[{]")


def _workspace_parts(value: str) -> list[str] | None:
    """The components under /workspace of a Claude Code read path (relative paths start at its cwd, /workspace),
    or None when the path leaves /workspace or uses a form the CLI may expand differently (~, $VAR). Any `..` is
    refused: normalizing it away would hide a link before it (`link/../x` opens x beside the link's target). So is a
    backslash, which is part of a name in the CLI's container (and an escape in a Glob pattern), and white space
    around the path, which is part of it there."""
    if (value != value.strip() or value.startswith(("~", "$")) or "\0" in value or "\\" in value
            or ".." in value.split("/")):
        return None
    normalized = posixpath.normpath(value if value.startswith("/") else "/workspace/" + value)
    if normalized == "/workspace":
        return []
    if not normalized.startswith("/workspace/"):
        return None
    return normalized[len("/workspace/"):].split("/")


def _crosses_link(root: Path, parts: list[str], glob: bool = False) -> bool:
    """True when a component of `parts` under the host workspace `root` is a symlink or reparse point, so the read
    could land outside /workspace. Components past the first missing one can't be links. Every component is literal,
    except in a Glob pattern: there a wildcard may match any folder, link or not, so a literal folder after it (as in
    `**/link/x`) can't be checked and counts as crossing. A trailing name after a wildcard only lists paths."""
    cur = root
    for i, part in enumerate(parts):
        if glob and _GLOB_CHARS.search(part):
            return i < len(parts) - 2
        if os.name == "nt" and ":" in part:
            return True  # a drive or stream name would check a different host path than the container reads
        cur = cur / part
        if not os.path.lexists(cur):
            break
        if is_reparse_point(cur):
            return True
    return False


def _workspace_read_matches(rule: dict, name: str, args: dict, root: Path | None) -> bool:
    """A Claude Code read whose target stays inside /workspace. A missing `path` means the cwd, /workspace, except for
    Read, which needs its file_path. With a host workspace root, a link anywhere along the path fails the match."""
    key = rule["workspace_read"]
    value = args.get(key)
    if value is None or value == "":
        if key == "file_path":
            return False
        value = "/workspace"
    if not isinstance(value, str):
        return False
    parts = _workspace_parts(value)
    if parts is None:
        return False
    pattern = args.get("pattern") if name == "Glob" else None
    if pattern is not None:
        # Glob's pattern may be absolute or climb out of its base path.
        if not isinstance(pattern, str):
            return False
        joined = pattern if pattern.strip().startswith("/") else "/workspace/" + "/".join(parts + [pattern])
        parts = _workspace_parts(joined)
        if parts is None:
            return False
    return root is None or not _crosses_link(root, parts, glob=pattern is not None)


def _path_settles(rule: dict, paths: CallPaths) -> bool:
    """Whether an allow rule on the path says enough about the call. Where a clone comes from is another question, for
    a rule on its `url`; and a Glob pattern can leave the folder that the path names."""
    if paths.name == "git_clone":
        return "url" in (rule.get("args") or {})
    if paths.name == "Glob":
        return _workspace_read_matches({"workspace_read": "path"}, "Glob",
                                       {**paths.args, "path": paths.all[0].lands}, paths.root)
    return True


def _no_match(paths: CallPaths) -> bool:
    """An ask or deny rule on paths matched none that is known: False, unless one of the call's paths isn't known."""
    if any(path.unknown for path in paths.all):
        raise _Unusable(NOT_FOLLOWED)
    if any(path.outside for path in paths.all):
        raise _Outside
    return False


def _path_rule_matches(rule: dict, paths: CallPaths) -> bool:
    """A `path` rule on a call: an allow rule needs every path of it to land on a match, any other rule one path that
    matches in any of its forms (harness/policy_paths.py). _Unusable when such a rule can't tell. An allow rule compares
    the exact spelling on every host: a runner's disk or a container may tell Docs from docs."""
    globs = [rule["path"]] if isinstance(rule["path"], str) else rule["path"]

    def matches(texts: list[str], fold: bool = False) -> bool:
        if fold:
            return any(fnmatch.fnmatchcase(t, g) for t in folded(texts) for g in folded(globs))
        return any(fnmatch.fnmatch(t, g) for t in texts for g in globs)
    if rule["action"] == ALLOW:
        return (bool(paths.all) and all(any(fnmatch.fnmatchcase(t, g) for t in path.globbed_landing() for g in globs)
                                        for path in paths.all)
                and _path_settles(rule, paths))
    if any(matches(path.globbed()) or (path.folds and matches(path.globbed(), fold=True)) for path in paths.all):
        return True
    return _no_match(paths)


def _caseless(rule: dict, key: str, pattern: str) -> str | None:
    """The pattern that is tried after `pattern` itself, without regard to case: for an ask or deny rule on a path
    argument on a Windows host, whose disk ignores case (fnmatch does the same there for `path` rules)."""
    # A second flag group at the start is fine to re, so a pattern may bring its own.
    return "(?i)" + pattern if os.name == "nt" and rule["action"] != ALLOW and key in PATH_ARGUMENTS else None


def _path_argument_matches(rule: dict, pattern: str, paths: CallPaths,
                           searcher: Callable[[str], Callable[[str], bool]]) -> bool:
    """An `args` rule on the argument that holds the call's path (or its list of paths), compared as _path_rule_matches
    does, each path of a list by itself. An ask or deny rule still matches the argument as it was spelled, too."""
    search = searcher(pattern)
    value = paths.args.get(paths.key, "")
    if rule["action"] == ALLOW:
        if value in (None, "") and not _path_settles(rule, paths):
            return False  # the call leaves the path out: the rule names less than the call does
        landings = [path.written(path.lands, pattern) if path.lands else None for path in paths.all]
        if not landings or None in landings:
            return not paths.all and search(str(value))  # no path in the call: only the argument itself is there
        return all(search(str(landing)) for landing in landings)
    found = dict.fromkeys([str(value), *(form for path in paths.all for form in path.argument_forms(pattern))])
    if any(search(text) for text in found):
        return True
    if (caseless := _caseless(rule, paths.key, pattern)) and any(map(searcher(caseless), found)):
        return True
    return _no_match(paths)


def _workspace_paths_match(rule: dict, paths: CallPaths) -> bool:
    values = paths.args.get(rule["workspace_paths"])
    return isinstance(values, list) and bool(values) and all(paths.at(value).inside() for value in values)


def _tool_matches(rule: dict, name: str) -> bool:
    tools = rule.get("tool", "*")
    tools = [tools] if isinstance(tools, str) else tools
    aliases = {name, "run_shell"} if name in ("Bash", "exec_command") else {name}
    return "*" in tools or bool(aliases.intersection(tools))


# Rule conditions that read the host workspace (links along a path), not only the call's arguments.
WORKSPACE_CONDITIONS = ("workspace_read",)


class _Unusable(Exception):
    """A rule's pattern was not prepared when its policy was loaded: the rule denies (with this reason)."""


class _Outside(Exception):
    """A rule on paths can't tell for a hosted CLI's path outside the workspace: no later rule may allow the call."""


def _matches(rule: dict, name: str, paths: CallPaths,
             shell: _ShellAnalysis | None = None, budget: Budget | None = None,
             prepared: Prepared | None = None) -> bool:
    args = paths.args
    if not _tool_matches(rule, name):
        return False
    if "network" in rule and bool(args.get("network", False)) != bool(rule["network"]):
        return False
    if "shell" in rule and (shell is None or not getattr(shell, rule["shell"])):
        return False
    left = budget or Budget()

    def searcher(pattern: str) -> Callable[[str], bool]:
        left.check()  # no matching once the decision's time is spent
        compiled = prepared.patterns.get(pattern) if prepared is not None else None
        if compiled is None:  # refused, or not prepared within the load limit: this rule fails closed
            raise _Unusable(prepared.failed.get(pattern, "the pattern was not prepared") if prepared else
                            "the pattern was not prepared")
        return lambda text: left.search(compiled.line, text) is not None
    for key, pattern in (rule.get("args") or {}).items():
        if not (_path_argument_matches(rule, pattern, paths, searcher) if key == paths.key
                else searcher(pattern)(str(args.get(key, "")))):
            return False
    if "path" in rule and not _path_rule_matches(rule, paths):
        return False
    if "workspace_path" in rule and not paths.at(args.get(rule["workspace_path"], "")).inside():
        return False
    if "workspace_paths" in rule and not _workspace_paths_match(rule, paths):
        return False
    if "workspace_read" in rule and not _workspace_read_matches(rule, name, args, paths.root):
        return False
    return True


_DELETERS = {"rm", "rmdir", "unlink", "shred"}


@dataclass
class _ShellAnalysis:
    """Facts accumulate across every part; an opaque result is never cleared."""

    git_push: bool = False
    git_discard: bool = False
    delete: bool = False
    opaque: bool = False


# Only skip options whose arity we know. Guessing where a wrapper's command starts
# could turn an unrecognized invocation into an allow. Unknown options ask instead.
_WRAPPER_OPTIONS = {
    "command": ({"-p"}, set()),
    "exec": ({"-c", "-l"}, {"-a"}),
    "env": ({"-i", "--ignore-environment", "-0", "--null"}, {"-u", "--unset", "-C", "--chdir"}),
    "sudo": ({"-E", "-H", "-n", "-S", "-k", "-b", "--non-interactive", "--preserve-env"},
             {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "--close-from",
              "-D", "--chdir", "-R", "--chroot"}),
    "timeout": ({"--foreground", "--preserve-status", "-v", "--verbose"},
                {"-s", "--signal", "-k", "--kill-after"}),
    "nice": (set(), {"-n", "--adjustment"}),
    "nohup": (set(), set()),
    "time": ({"-p", "-a", "--append", "-v", "--verbose"}, {"-f", "--format", "-o", "--output"}),
    "builtin": (set(), set()),
    "stdbuf": (set(), {"-i", "--input", "-o", "--output", "-e", "--error"}),
    "xargs": ({"-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose", "-p", "--interactive", "-x"},
              {"-n", "--max-args", "-P", "--max-procs", "-s", "--max-chars", "-d", "--delimiter",
               "-I", "--replace", "-L", "--max-lines", "-E", "--eof"}),
}
_GIT_FLAGS = {"-p", "--paginate", "-P", "--no-pager", "--bare", "--no-replace-objects", "--no-lazy-fetch",
              "--no-optional-locks", "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
              "--icase-pathspecs", "--no-advice"}
_GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--exec-path",
               "--super-prefix", "--attr-source"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*=")
# This is a closed syntax grammar, not a list of dangerous-looking substrings.
# The lexer also recognizes unsupported operators so they cannot be split into
# harmless pieces. Any unsupported construct makes the entire call human-only.
_SHELL_PUNCTUATION = re.compile(r";;&|;;|;&|\|&|<<<|<<-?|<>|\(\(|\)\)|>\||&&|\|\||&>>?|[<>]&|>>|[;&|()<>\n]")
_SHELL_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "\n"}
_SHELL_REDIRECTS = {"<", ">", ">>", ">|", "<&", ">&", "&>", "&>>"}
_PYTHON_MODULES = {"pytest", "unittest", "ruff", "mypy", "black", "isort", "pylint", "pyright",
                   "py_compile", "compileall", "build"}
_PYTHON_STARTUP_VALUES = {"W": {"ignore", "default", "error", "always", "once", "module"},
                          "X": {"dev", "utf8", "utf8=0", "utf8=1", "faulthandler"}}
_MODELED_ENV_VALUES = {"LC_ALL": {"C", "C.UTF-8"}, "LANG": {"C", "C.UTF-8"}, "TZ": {"UTC"}}


@dataclass
class _ShellToken:
    value: str
    start: int
    end: int
    operator: bool = False
    plain: bool = True


def _join_shell_continuations(source: str) -> tuple[str, bool]:
    """Normalize source before lexing, preserving quotes and non-continuation escapes.

    Single-quoted text and comments retain literal line endings. Escaped
    backslashes cannot quote a following newline. The returned flag keeps any
    active continuation human-only, including after normalization resolves it.
    """
    out: list[str] = []
    quote = ""
    comment = False
    word_start = True
    continued = False
    i = 0
    while i < len(source):
        char = source[i]
        if comment:
            out.append(char)
            if char == "\n":
                comment, word_start = False, True
            i += 1
            continue
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = ""
            i += 1
            continue
        if char == "\\" and i + 1 < len(source):
            following = source[i + 1]
            if following == "\n":
                continued = True
                i += 2
                continue
            if not quote or following in '$`"\\':
                out.extend((char, following))
                word_start = False
                i += 2
                continue
        if quote == '"':
            if char == '"':
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and word_start:
            comment = True
        out.append(char)
        word_start = not quote and char in " \t\r\n;&|()<>"
        i += 1
    return "".join(out), continued


class _ShellLexer:
    """Literal words and source operators, with shell quote/escape provenance.

    Expansion is never performed. Only modeled literal-word and operator syntax
    is resolved; single-quoted and escaped text remains ordinary data.
    """

    def __init__(self, command: str, result: _ShellAnalysis):
        self.command, self.result = command, result
        self.i = 0
        self.quote = ""
        self.start: int | None = None
        self.plain = True
        self.active_brace = False
        self.word: list[str] = []
        self.tokens: list[_ShellToken] = []

    def _begin(self) -> None:
        if self.start is None:
            self.start = self.i

    def _emit(self) -> None:
        if self.start is not None:
            value = "".join(self.word)
            if self.active_brace and (not self.plain or value not in {"{", "}", "{}"}):
                self.result.opaque = True
            self.tokens.append(_ShellToken(value, self.start, self.i, plain=self.plain))
        self.start, self.plain, self.word = None, True, []
        self.active_brace = False

    def _escape(self) -> None:
        if self.i + 1 == len(self.command):
            raise ValueError("unfinished shell escape")
        following = self.command[self.i + 1]
        # Joining belongs exclusively to the pre-lex pass. An unresolved escape
        # here stays opaque; never recognize an operator on partially joined input.
        self.result.opaque |= following == "\n"
        self._begin()
        self.plain = False
        if self.quote == '"' and following not in '$`"\\':
            self.word.append("\\")  # double quotes preserve other backslashes
            self.i += 1
        else:
            self.word.append(following)
            self.i += 2

    def _append(self, char: str) -> None:
        before = self.word[-1] if self.word else ""
        self._begin()
        if self.quote == '"':
            following = self.command[self.i + 1:self.i + 2]
            if char == "`" or char == "$" and following and (
                    following.isalnum() or following in "_({[@*#?$!-"):
                self.result.opaque = True
        if not self.quote:
            literal = char.isalnum() or char in "_./,:=+@%!-~#{}^"
            if not literal or char == "~" and (not before or before.endswith(("=", ":"))):
                self.result.opaque = True
            self.active_brace |= char in "{}"
        if char == "\0":
            self.result.opaque = True
        self.word.append(char)
        self.i += 1

    def _quoted(self, char: str) -> None:
        if char == self.quote:
            self.quote = ""
            self.i += 1
        elif char == "\\" and self.quote == '"':
            self._escape()
        else:
            self._append(char)

    def scan(self) -> list[_ShellToken]:
        while self.i < len(self.command):
            char = self.command[self.i]
            if self.quote:
                self._quoted(char)
            elif char == "\\":
                self._escape()
            elif char in "'\"":
                self._begin()
                self.plain, self.quote = False, char
                self.i += 1
            elif char in " \t\r":
                self._emit()
                self.i += 1
            elif char == "#" and self.start is None:
                end = self.command.find("\n", self.i)
                self.i = len(self.command) if end == -1 else end
            else:
                self._unquoted(char)
        if self.quote:
            raise ValueError("unfinished shell quote")
        self._emit()
        return self.tokens

    def _unquoted(self, char: str) -> None:
        operator = _SHELL_PUNCTUATION.match(self.command, self.i)
        if operator:
            self._emit()
            if operator[0] not in _SHELL_SEPARATORS | _SHELL_REDIRECTS:
                self.result.opaque = True
            self.tokens.append(_ShellToken(operator[0], self.i, operator.end(), operator=True))
            self.i = operator.end()
        else:
            self._append(char)


def _shell_words(tokens: list[_ShellToken], result: _ShellAnalysis) -> list[str]:
    """Strip only source redirects; a quoted/escaped `>` is a file argument."""
    words: list[_ShellToken] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.operator and token.value in _SHELL_REDIRECTS:
            if words and words[-1].plain and words[-1].value.isdigit() and words[-1].end == token.start:
                words.pop()  # fd designators must be unquoted and adjacent to the redirect
            if i + 1 == len(tokens) or tokens[i + 1].operator:
                result.opaque = True
                break
            i += 2
            continue
        if token.operator:
            result.opaque = True
        words.append(token)
        i += 1
    return [word.value for word in words]


def _after_options(argv: list[str], flags: set[str], values: set[str]) -> int | None:
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        word = argv[i]
        if word == "--":
            return i + 1
        if word in flags:
            i += 1
        elif word in values:
            if i + 1 == len(argv):
                return None
            i += 2
        elif (word.startswith("--") and "=" in word and word.split("=", 1)[0] in values
              or not word.startswith("--") and word[:2] in values and len(word) > 2):
            i += 1
        else:
            return None
    return i


def _interpreter_opaque(name: str, argv: list[str]) -> bool:
    """Recognize Python option arities/bundles; never read module/script arguments as flags.

    Other interpreters retain their script boundary, but unknown startup options
    require approval rather than guessing the position of inline code.
    """
    i = 1
    while i < len(argv):
        word = argv[i]
        if word == "--":
            return i + 1 == len(argv) or argv[i + 1] == "-"
        if not word.startswith("-"):
            return False
        if word in {"--help", "--version"}:
            return False
        if not name.startswith("python") or word == "-":
            return True
        if word == "--check-hash-based-pycs":
            if i + 1 == len(argv) or argv[i + 1] not in {"always", "default", "never"}:
                return True
            i += 2
            continue
        if word.startswith("--"):
            return True
        for j, flag in enumerate(word[1:], start=1):
            if flag == "c":
                return True
            if flag == "m":
                module = word[j + 1:] or (argv[i + 1] if i + 1 < len(argv) else "")
                return module not in _PYTHON_MODULES
            if flag in "WX":
                value = word[j + 1:]
                if j + 1 == len(word):
                    if i + 1 == len(argv):
                        return True
                    i += 1
                    value = argv[i]
                if value not in _PYTHON_STARTUP_VALUES[flag]:
                    return True
                break  # the remainder of the bundle is this option's value
            if flag in "hV?":
                return False
            if flag not in "bBdEiIOPqRsSuvx":
                return True
        i += 1
    return True  # interactive/stdin execution or an unresolved option argument


# Fully modeled Git commands and their option arities. Everything else may be
# an external git-<name> helper or an execution-bearing option and is opaque.
_GIT_COMMAND_OPTIONS = {
    "status": ({"-s", "--short", "-b", "--branch", "--porcelain", "--long", "-z", "--ignored"}, set()),
    "log": ({"--oneline", "--all", "--graph", "--stat", "--name-only", "--name-status", "--decorate",
             "--no-decorate", "--no-color"}, {"-n", "--max-count", "--format", "--pretty"}),
    "show": ({"--stat", "--name-only", "--name-status", "--oneline", "--no-color"}, {"--format", "--pretty"}),
    "diff": ({"--stat", "--numstat", "--name-only", "--name-status", "--cached", "--staged", "--check",
              "--quiet", "--exit-code", "--no-ext-diff", "--no-textconv", "--no-color"}, set()),
    "commit": ({"-a", "--all", "-q", "--quiet", "-v", "--verbose", "--amend", "--no-edit"},
               {"-m", "--message", "-F", "--file"}),
    "add": ({"-A", "--all", "-u", "--update", "-n", "--dry-run", "-v", "--verbose"}, set()),
    "branch": ({"-a", "--all", "-r", "--remotes", "-v", "-vv", "--list", "--show-current"}, set()),
    "describe": ({"--tags", "--always", "--dirty", "--long"}, {"--match", "--exclude"}),
    "ls-files": ({"-z", "--cached", "--modified", "--deleted", "--others", "--exclude-standard"}, set()),
    "ls-tree": ({"-r", "-t", "-z", "--name-only", "--name-status"}, set()),
    "rev-parse": ({"--show-toplevel", "--git-dir", "--show-prefix", "--abbrev-ref", "--verify"}, set()),
    "reset": ({"--soft", "--mixed", "--merge", "--keep", "--hard", "-q", "--quiet", "-p", "--patch"}, set()),
    "clean": ({"-f", "--force", "-d", "-x", "-X", "-n", "--dry-run", "-q", "--quiet", "-i", "--interactive"},
              {"-e", "--exclude"}),
    "push": ({"-f", "--force", "-u", "--set-upstream", "--all", "--tags", "--dry-run", "-n", "--delete"},
             {"--repo", "--receive-pack", "--exec"}),
}


def _git_arguments_modeled(command: str, args: list[str]) -> bool:
    grammar = _GIT_COMMAND_OPTIONS.get(command)
    if grammar is None:
        return False
    flags, values = grammar
    i = 0
    while i < len(args):
        word = args[i]
        if word == "--":
            return True
        if not word.startswith("-") or word == "-" or command == "log" and re.fullmatch(r"-\d+", word):
            i += 1
            continue
        if word in flags:
            i += 1
            continue
        if word.startswith("--"):
            key, equals, _value = word.partition("=")
            if key not in values:
                # Git accepts destructive long-option prefixes.
                destructive = "--hard" if command == "reset" else "--force" if command == "clean" else ""
                if not destructive or equals or len(word) <= 2 or not destructive.startswith(word):
                    return False
                i += 1
                continue
            if not equals:
                i += 1
                if i == len(args):
                    return False
        else:
            for j, char in enumerate(word[1:], start=1):
                option = "-" + char
                if option in values:
                    if j + 1 == len(word):
                        i += 1
                        if i == len(args):
                            return False
                    break
                if option not in flags:
                    return False
        i += 1
    return True


def _git_configuration(value: str, aliases: dict[str, str], result: _ShellAnalysis) -> None:
    key, equals, setting = value.partition("=")
    # This is the benign config allowlist. Unknown settings do not become safe
    # merely because the parser knows that -c consumes one argument.
    if key.lower() == "color.ui" and equals and setting in {"false", "true", "never", "always", "auto"}:
        return
    result.opaque = True
    if key.lower().startswith("alias.") and equals:
        aliases[key[len("alias."):]] = setting


def _git_command(argv: list[str], result: _ShellAnalysis, changed_cwd: bool, depth: int,
                 aliases: dict[str, str] | None = None) -> None:
    if depth > 20:
        result.opaque = True
        return
    aliases = dict(aliases or {})
    start = _after_options(argv, _GIT_FLAGS, _GIT_VALUES)
    if start is None:
        result.opaque = True
        return
    i = 1
    while i < start:
        word = argv[i]
        if word in _GIT_VALUES:
            key, value = word, argv[i + 1]
            i += 2
        else:
            key, _equals, value = word.partition("=")
            if word[:2] in {"-c", "-C"} and len(word) > 2:
                key, value = word[:2], word[2:]
            i += 1
        if key == "-c":
            _git_configuration(value, aliases, result)
        elif key in {"--config-env", "--exec-path"}:
            result.opaque = True
        elif key in {"-p", "--paginate"}:
            result.opaque = True  # the pager is an execution-bearing helper
    args = argv[start:]
    if not args:
        return
    command = args[0]
    result.git_push |= command == "push"
    if command in aliases and command not in _GIT_COMMAND_OPTIONS:
        value = aliases[command]
        if value.startswith("!"):
            _analyze_shell(value[1:] + " " + shlex.join(args[1:]), result, changed_cwd, depth + 1)
        else:
            try:
                expanded = shlex.split(value)
            except ValueError:
                return  # configuration already marked the entire call opaque
            _git_command(["git", *expanded, *args[1:]], result, changed_cwd, depth + 1, aliases)
        return
    options = args[1:args.index("--")] if "--" in args else args[1:]
    result.git_discard |= (command == "reset" and any(
        t.startswith("--") and len(t) > 2 and "--hard".startswith(t) for t in options)
        or command == "clean" and any(
            t.startswith("--") and len(t) > 2 and "--force".startswith(t)
            or t.startswith("-") and not t.startswith("--") and "f" in t for t in options))
    result.opaque |= not _git_arguments_modeled(command, args[1:])


def _analyze_shell(command: str, result: _ShellAnalysis, changed_cwd: bool = False, depth: int = 0) -> None:
    """Inspect literal shell commands without executing or expanding any input.

    Groups and command lists share this path with nested shells and wrappers. This is
    deliberately a bounded heuristic, not a shell interpreter; unsupported execution
    syntax asks. Keep collecting known hazards even when another part is opaque.
    """
    if depth > 20:
        result.opaque = True
        return
    command, continued = _join_shell_continuations(command)
    result.opaque |= continued
    try:
        tokens = _ShellLexer(command, result).scan()
    except ValueError:
        result.opaque = True
        return
    changed_cwd = changed_cwd or any(posixpath.basename(t.value) in {"cd", "pushd", "popd"} for t in tokens)
    part: list[_ShellToken] = []
    groups: list[str] = []
    needs_command = False
    for token in tokens + [_ShellToken(";", len(command), len(command), operator=True)]:
        # Unsupported operators are opaque boundaries too: keep collecting a
        # resolvable push in another part instead of allowing or dropping it.
        separator = token.operator and token.value not in _SHELL_REDIRECTS
        # Braces are reserved words only at a command boundary, not metacharacters
        # in arguments such as `rm scratch { src`.
        group_word = not part and token.plain and token.value in {"{", "}"}
        if separator or group_word:
            if needs_command and not part:
                result.opaque = True
            if token.value in {"(", "{"}:
                groups.append(token.value)
            elif token.value in {")", "}"}:
                opening = "(" if token.value == ")" else "{"
                if not groups or groups.pop() != opening:
                    result.opaque = True
            if token.value == "(" and part:
                result.opaque = True  # functions, arrays and process substitution are not modeled
            if part:
                _analyze_argv(_shell_words(part, result), result, changed_cwd, depth)
                part = []
            needs_command = token.value in {"&&", "||", "|"}
        else:
            part.append(token)
            needs_command = False
    result.opaque |= bool(groups)


def _environment_modeled(assignment: str) -> bool:
    key, _equals, value = assignment.partition("=")
    return value in _MODELED_ENV_VALUES.get(key, set())


def _analyze_argv(argv: list[str], result: _ShellAnalysis, changed_cwd: bool, depth: int) -> None:
    for _ in range(21 - depth):
        while argv and (_ASSIGNMENT.match(argv[0]) or argv[0] in {"!", "if", "then", "elif", "else", "do",
                                                                 "while", "until"}):
            if _ASSIGNMENT.match(argv[0]):
                result.opaque |= not _environment_modeled(argv[0])
            elif argv[0] != "!":
                result.opaque = True  # control-flow grammar is not modeled
            argv = argv[1:]
        if not argv:
            return
        name = posixpath.basename(argv[0])
        if any(c in argv[0] for c in "$`*?[{}"):
            result.opaque = True
            return
        if name in {"sh", "bash", "dash", "zsh", "ksh", "ash"}:
            _analyze_shell_script(argv, result, changed_cwd, depth)
            return
        if name == "eval":
            result.opaque = True
            _analyze_shell(" ".join(argv[1:]), result, changed_cwd, depth + 1)
            return
        if name in {"source", "."}:
            result.opaque = True
            return
        if name in {"for", "case", "esac", "select", "function", "fi", "done", "[[", "]]"}:
            result.opaque = True
        if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", name) or name in {"perl", "ruby", "node"}:
            result.opaque |= _interpreter_opaque(name, argv)
        if name not in _WRAPPER_OPTIONS:
            break
        if name == "command" and len(argv) > 1 and argv[1] in {"-v", "-V"}:
            return  # describes the command, does not execute it
        if name == "env" and len(argv) > 2 and argv[1] in {"-S", "--split-string"}:
            result.opaque = True
            _analyze_shell(argv[2] + " " + shlex.join(argv[3:]), result, changed_cwd, depth + 1)
            return
        if name == "xargs":
            result.opaque = True  # stdin can supply commands, extra targets or replacement text
        flags, values = _WRAPPER_OPTIONS[name]
        start = _after_options(argv, flags, values)
        if start is None:
            result.opaque = True
            return
        changed_cwd = changed_cwd or name == "sudo" or name == "env" and any(
            t == "-C" or t.startswith(("-C", "--chdir")) for t in argv[1:start])
        if name == "timeout":
            start += 1  # duration precedes the command
        argv = argv[start:]
        if name == "env":
            # env accepts assignment names outside shell identifier grammar too.
            # Only the explicit benign locale/timezone entries are resolved.
            while argv and "=" in argv[0] and not argv[0].startswith("="):
                result.opaque |= not _environment_modeled(argv[0])
                argv = argv[1:]
        if not argv:
            result.opaque = True
            return
    else:
        result.opaque = True
        return
    if name == "git":
        _git_command(argv, result, changed_cwd, depth)
    elif name in _DELETERS:
        end = argv.index("--") if "--" in argv else len(argv)
        targets = [t for t in argv[1:end] if not t.startswith("-")] + argv[end + 1:]
        result.delete |= (changed_cwd or not targets or any(
            _target_outside_scratch(t) or any(c in t.replace("*.pyc", "") for c in "$`*?[") for t in targets))
    elif name == "find":
        result.delete |= "-delete" in argv
        for i, word in enumerate(argv):
            if word in {"-exec", "-execdir", "-ok", "-okdir"}:
                child = argv[i + 1:]
                end = next((j for j, t in enumerate(child) if t in {";", "+"}), len(child))
                if child[:end] and "{}" not in child[0]:
                    _analyze_argv(child[:end], result, changed_cwd or word.endswith("dir"), depth + 1)
                else:
                    result.opaque = True


def _analyze_shell_script(argv: list[str], result: _ShellAnalysis, changed_cwd: bool, depth: int) -> None:
    i = 1
    while i < len(argv):
        word = argv[i]
        if word in {"-o", "-O", "--rcfile", "--init-file"}:
            # Startup files can execute additional commands.
            result.opaque = True
            i += 2
            continue
        if word in {"--noprofile", "--norc", "--posix"}:
            i += 1
            continue
        if word.startswith("-") and not word.startswith("--") and "c" in word:
            result.opaque |= any(flag not in "cefnuvx" for flag in word[1:])
            if i + 1 < len(argv):
                _analyze_shell(argv[i + 1], result, changed_cwd, depth + 1)
                return
            break
        if not word.startswith("-") or word == "--":
            break
        result.opaque |= word.startswith("--") or any(flag not in "efnuvx" for flag in word[1:])
        i += 1
    result.opaque = True  # stdin, a script file or an unrecognized shell invocation


def _delete_outside_scratch(command: str) -> bool:
    """The shared conservative deletion check used by smart approval eligibility."""
    result = _ShellAnalysis()
    _analyze_shell(command, result)
    return result.delete


def _target_outside_scratch(target: str) -> bool:
    path = target if target.startswith("/tmp") else normalize_path(target)
    if path in (".", "..") or path.startswith("../") or "/../" in path:
        return True
    return not any(fnmatch.fnmatchcase(path, g) for g in SCRATCH_GLOBS)  # the command runs on Linux or a runner


class Prepared:
    """The argument patterns of one rule set, prepared at load: `patterns` maps each prepared one to its Compiled
    form, `failed` each one that was refused or not prepared within LOAD_SECONDS to the reason. `retry` holds those
    not prepared within LOAD_SECONDS: a load prepares them again once RETRY_SECONDS have passed since this set was
    made (see due). A refused pattern is never prepared again."""

    __slots__ = ("patterns", "failed", "retry", "made")

    def __init__(self, patterns: dict[str, Compiled], failed: dict[str, str], retry: frozenset[str] = frozenset()):
        self.patterns, self.failed, self.retry = patterns, failed, retry
        self.made = time.monotonic()

    def due(self) -> bool:
        """True when some patterns were not prepared within LOAD_SECONDS and RETRY_SECONDS have passed since."""
        return bool(self.retry) and time.monotonic() - self.made >= RETRY_SECONDS

    def updated(self, fresh: Prepared, order: list[str]) -> Prepared:
        """A new set: this one's prepared patterns and refusals, with `fresh` (the retried patterns) in place of
        the ones it could not prepare in time. `failed` stays in load order."""
        failed = {p: fresh.failed.get(p) or self.failed[p] for p in order
                  if p in fresh.failed or (p in self.failed and p not in self.retry)}
        return Prepared({**self.patterns, **fresh.patterns}, failed, fresh.retry)


_LOADED: OrderedDict[str, Prepared] = OrderedDict()  # rule-set key -> its prepared patterns
_LOADED_LOCK = threading.Lock()
_LOADING: dict[str, threading.Lock] = {}  # one load at a time per rule set; later callers wait for it


def _patterns_in_load_order(rules: list[dict]) -> list[str]:
    """Each distinct argument pattern once: the built-in rules' first, then the rest in rule order, then the forms
    that ignore case (_caseless)."""
    builtin = [r for r in rules if any(r is b for b in DEFAULT_RULES + REPO_RULES)]
    ordered = builtin + [r for r in rules if not any(r is b for b in builtin)]
    patterns = [(rule, key, pattern) for rule in ordered for key, pattern in (rule.get("args") or {}).items()]
    caseless = [found for each in patterns if (found := _caseless(*each))]
    return list(dict.fromkeys([*(pattern for _, _, pattern in patterns), *caseless]))


def _rule_set_key(patterns: list[str]) -> str:
    return hashlib.sha256(json.dumps(patterns).encode()).hexdigest()


def _prepare_all(patterns: list[str]) -> Prepared:
    budget = Budget(LOAD_SECONDS)
    ready: dict[str, Compiled] = {}
    failed: dict[str, str] = {}
    retry: set[str] = set()
    for pattern in patterns:
        try:
            budget.check()
            ready[pattern] = compile_pattern(pattern, budget=budget)
        except SearchTimeLimit:
            failed[pattern] = f"the pattern was not prepared within the policy's {LOAD_SECONDS:g}-second load limit"
            retry.add(pattern)
        except re.error as e:
            failed[pattern] = str(e)
    return Prepared(ready, failed, frozenset(retry))


class Policy:
    def __init__(self, project_rules: list[dict] | None = None, repo: bool = False,
                 workspace_root: Path | None = None, mcp_servers=(), remote: bool = False):
        """`workspace_root` is the host folder bind-mounted at /workspace; with it, a path is decided on the file it
        lands on, and Claude Code reads that pass through a symlink or junction there are asked, not allowed. Without
        it only the lexical check applies. `remote`: the workspace is on a runner, so it can't be looked at here."""
        self.workspace_root = Path(workspace_root) if workspace_root and not remote else None
        self.remote = remote
        self.mcp_servers = frozenset(mcp_servers)
        self.repo = repo
        cleaned = []
        for rule in project_rules or []:
            if rule.get("action") not in (ALLOW, ASK, DENY):
                raise ValueError(f"policy rule needs action allow|ask|deny: {rule}")
            # Project rules cannot opt into smart review or widen eligibility.
            cleaned.append({k: v for k, v in rule.items() if k != "smart_eligible"})
        self.rules = cleaned + (REPO_RULES if repo else []) + DEFAULT_RULES
        self._prepared: Prepared | None = None

    def loaded(self) -> Prepared | None:
        """The prepared patterns if a load of these rules has finished (kept by rule set) and none of them is due to
        be prepared again (Prepared.due), else None. Prepares nothing: cheap enough for the event loop."""
        if self._prepared is None or self._prepared.due():
            key = _rule_set_key(_patterns_in_load_order(self.rules))
            with _LOADED_LOCK:
                self._prepared = _LOADED.get(key)
        return None if self._prepared is None or self._prepared.due() else self._prepared

    def load(self, wait: float | None = None) -> Prepared:
        """The prepared patterns of this policy's rules: kept from an earlier load of the same rules, or prepared
        now under LOAD_SECONDS (one load at a time per rule set; a pattern refused or past the limit is recorded in
        `failed`). Without `wait`, kept patterns that were not prepared within the limit are prepared again, alone,
        once they are due (Prepared.due). With `wait` (a decision's), the kept patterns as they are, due or not;
        SearchTimeLimit if another thread's load of these rules does not finish within it, or at once if `wait` is
        not positive and the rules have a pattern no load has prepared yet."""
        if self._prepared is not None and not self._prepared.due():
            return self._prepared
        patterns = _patterns_in_load_order(self.rules)
        key = _rule_set_key(patterns)
        with _LOADED_LOCK:
            found = _LOADED.get(key)
            if found is not None:
                _LOADED.move_to_end(key)
            loading = _LOADING.setdefault(key, threading.Lock())
        if found is None or (found.due() and wait is None):
            if patterns and wait is not None and wait <= 0:
                raise SearchTimeLimit("the policy's patterns are not prepared yet")
            if not loading.acquire(timeout=-1 if wait is None else wait):
                raise SearchTimeLimit("the policy's patterns are still being prepared")
            try:
                with _LOADED_LOCK:
                    found = _LOADED.get(key)
                if found is None or (found.due() and wait is None):
                    fresh = _prepare_all(patterns if found is None else [p for p in patterns if p in found.retry])
                    if fresh.failed:
                        log.warning("policy load: %d rule pattern(s) not prepared; their rules deny: %s",
                                    len(fresh.failed), "; ".join(fresh.failed.values()))
                    found = fresh if found is None else found.updated(fresh, patterns)
                    with _LOADED_LOCK:
                        _LOADED[key] = found
                        while len(_LOADED) > LOADED_RULE_SETS:
                            _LOADED.popitem(last=False)
            finally:
                loading.release()
                with _LOADED_LOCK:
                    if _LOADING.get(key) is loading and key in _LOADED:
                        del _LOADING[key]
        self._prepared = found
        return found

    def fingerprint(self) -> str:
        """Stable id of the ordered rule set the deterministic gate used."""
        rules = [self.rules, sorted(self.mcp_servers)] if self.mcp_servers else self.rules
        payload = json.dumps(rules, sort_keys=True, default=str).encode()
        return hashlib.sha256(payload).hexdigest()[:16]

    def decide(self, name: str, args: dict, budget: Budget | None = None) -> Decision:
        """The decision for one call, from the prepared rules. The daemon loads them before deciding, as a pool job
        of its own (PolicyChecks.decide with the policy), so its decisions only match; a direct caller that has not
        loaded them gets them loaded first (patterns due to be prepared again are left to a load of its own: see
        load). Matching is charged to `budget` (a new one if None): SearchTimeLimit when a match runs past it, or
        when the rules still need a load that does not finish within what it has left."""
        budget = budget or Budget()
        # Configured client names may themselves contain __, including harness__docs. Their complete prefix takes
        # precedence over the hosted harness relay alias; the literal server name harness remains reserved.
        bare = None if self.is_mcp_client_tool(name) else mcp_harness_tool(name)
        client = name.startswith("mcp__") and bare is None
        if client and not self.is_mcp_client_tool(name):
            reason = ("MCP server is not configured for this session" if self.mcp_servers
                      else "only the harness MCP server is available to hosted sessions")
            return Decision(DENY, reason)
        alias = name if bare else ""
        name = bare or name
        prepared = self.loaded() or self.load(wait=budget.remaining())
        shell = None
        if name in ("run_shell", "Bash", "exec_command"):
            shell = _ShellAnalysis()
            _analyze_shell(str(args.get("command", "")), shell)
        paths = CallPaths(name, args, self.workspace_root, self.remote)
        if paths.too_long():
            return Decision(DENY, TOO_LONG)
        decision = self._rule_decision(name, args, alias, shell, budget=budget, prepared=prepared, paths=paths)
        if shell is not None and (decision is None or decision.action != DENY):
            # Decision 1: syntax outside the closed grammar cannot inherit a
            # project allow or the smart-eligible Bash catchall. Known push
            # prohibition is stronger, including when another part is opaque.
            if self.repo and shell.git_push:
                return Decision(DENY, REPO_RULES[0]["reason"])
            if shell.opaque:
                # Opacity requires a human, but must not erase a known hazard's
                # explanation. Reuse default rule priority, including network,
                # publication and deletion, even if a project rule allowed it.
                hazard = self._rule_decision(name, args, alias, shell, rules=DEFAULT_RULES, budget=budget,
                                             prepared=prepared, paths=paths)
                return Decision(ASK, hazard.reason if hazard else "cannot determine what the shell command does")
        if (decision is None or decision.action != DENY) and name in _FILE_CHANGES:
            if paths.into(".claude"):
                return Decision(ASK, CLAUDE_DIR_REASON)
            if (name in HOSTED_PATHS and (decision is None or decision.action == ALLOW)
                    and any(path.unknown for path in paths.all)):
                return Decision(ASK, NOT_FOLLOWED)  # it may land in .claude/, or outside the workspace
            if decision is None and any(path.outside for path in paths.all):
                return Decision(ASK, paths.why_asked)
        if (decision is None or decision.action == ALLOW) and paths.padded:
            return Decision(ASK, PADDED)
        if decision is not None:
            return decision
        if name in ALWAYS_ASK:
            return Decision(ASK, ALWAYS_ASK[name])
        return Decision(ASK, "owner-configured MCP tool requires approval") if client else Decision(ALLOW)

    def _rule_decision(self, name: str, args: dict, alias: str, shell: _ShellAnalysis | None = None, *,
                       rules: list[dict] | None = None, budget: Budget | None = None,
                       prepared: Prepared | None = None, paths: CallPaths | None = None) -> Decision | None:
        budget = budget or Budget()
        paths = paths or CallPaths(name, args, self.workspace_root, self.remote)
        prepared = prepared if prepared is not None else self.load()
        outside = False  # an ask or deny rule on paths couldn't tell, so the owner decides, or a later deny does
        for rule in self.rules if rules is None else rules:
            try:
                matched = (_matches(rule, name, paths, shell, budget, prepared)
                           or bool(alias and _matches(rule, alias, paths, shell, budget, prepared)))
            except _Unusable as e:
                return Decision(DENY, UNDECIDED + str(e), undecided=True)
            except _Outside:
                outside = True
                continue
            if matched:
                if name in ALWAYS_ASK and rule["action"] != DENY:
                    break
                if outside and rule["action"] != DENY:
                    return Decision(ASK, rule.get("reason", "") if rule["action"] == ASK else paths.why_asked)
                if (rule["action"] == ALLOW and name in _FILE_CHANGES and paths.key not in (rule.get("args") or {})
                        and any(path.outside for path in paths.all)):
                    return Decision(ASK, paths.why_asked)  # a rule that doesn't name the place; it may be .claude/
                return Decision(rule["action"], rule.get("reason", ""),
                                smart_eligible=bool(rule.get("smart_eligible")))
        return Decision(ASK, paths.why_asked) if outside else None

    def needs_direct_path(self, name: str, args: dict) -> bool:
        """Whether a runner must refuse a link on this call's path: a rule decides calls of `name` by the path they
        name, or `..` in it was collapsed, and only the runner can see its links."""
        paths = CallPaths(name, args, remote=True)
        key = paths.key
        return any(path.unknown for path in paths.all) or any(_tool_matches(rule, name) and ("path" in rule or key in (rule.get("args") or {}))
                   for rule in self.rules)

    def depends_on_workspace(self, name: str) -> bool:
        """Whether deciding `name` may look at the host workspace (WORKSPACE_CONDITIONS, or where the paths of a tool
        that names one land): such an answer holds for this workspace at this moment only, never for the rules alone."""
        if name in NATIVE_PATHS or name in HOSTED_PATHS:
            return True
        names = [name] + ([bare] if (bare := mcp_harness_tool(name)) else [])
        return any(_tool_matches(rule, n) and any(k in rule for k in WORKSPACE_CONDITIONS)
                   for rule in self.rules for n in names)

    def is_mcp_client_tool(self, name: str) -> bool:
        return any(name.startswith(f"mcp__{server}__") and len(name) > len(f"mcp__{server}__")
                   for server in self.mcp_servers)


CHAT_ALLOWED_TOOLS = frozenset({"web_search", "web_fetch", "WebSearch", "WebFetch"})


class ChatPolicy:
    """Chat conversations may only search and fetch. Everything else is denied outright, never turned into an approval."""

    rules: list[dict] = [{"tool": "*", "action": DENY, "reason": "not available in Chat; use Agents for that"}]

    def fingerprint(self) -> str:
        return "chat-allowlist"

    def depends_on_workspace(self, _name: str) -> bool:
        return False  # decided from the tool name alone

    def decide(self, name: str, _args: dict | None = None, _budget: Budget | None = None) -> Decision:
        if name in CHAT_ALLOWED_TOOLS:
            return Decision(ALLOW)
        return Decision(DENY, "not available in Chat; use Agents for that")


# The session kind of an App-tools-only session (#329) and the backends that can run one: the local loop sends only the
# App's schemas, Claude Code runs with --tools "" and Codex with no environment and its other built-in tools switched
# off (#373), each plus the harness MCP server. Cursor has no way to drop its built-in tools, so it refuses.
TOOLS_ONLY = "tools_only"
TOOLS_ONLY_BACKENDS = ("local", "claude", "codex")
TOOLS_ONLY_UNSUPPORTED = "app_tools_only_unsupported"
APP_TOOLS_ONLY_DENY = "not available in an App-tools-only session; only the App's own tools are"


class AppToolsPolicy:
    """App-tools-only sessions (#329) may call exactly the App's registered tools, natively or as
    mcp__harness__<tool> from hosted Claude Code or Codex. Everything else is denied outright: no owner is present to approve."""

    def __init__(self, names) -> None:
        self.names = frozenset(names)
        self.rules: list[dict] = [{"tool": sorted(self.names), "action": ALLOW},
                                  {"tool": "*", "action": DENY, "reason": APP_TOOLS_ONLY_DENY}]

    def fingerprint(self) -> str:
        return "app-tools-only:" + hashlib.sha256(",".join(sorted(self.names)).encode()).hexdigest()[:16]

    def depends_on_workspace(self, _name: str) -> bool:
        return False  # decided from the tool name alone

    def decide(self, name: str, _args: dict | None = None, _budget: Budget | None = None) -> Decision:
        if (mcp_harness_tool(name) or name) in self.names:
            return Decision(ALLOW)
        return Decision(DENY, APP_TOOLS_ONLY_DENY)
