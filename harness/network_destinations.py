"""The hosts a network shell command is expected to contact, and the hosts the sandbox egress proxy saw it reach.

`destinations(command)` reads them from the command text: every URL in it, `git` remotes (`clone`, `fetch`, `pull`,
`push`, `ls-remote`, `submodule`), the targets of `curl` and `wget`, and the package indexes of installs: `pip`
(`python -m pip`, `uv pip`) uses `pypi.org` and `files.pythonhosted.org` unless `--index-url`/`-i` names another
index, and `--extra-index-url` adds one; `npm`, `npx` and `pnpm` use `registry.npmjs.org` and `yarn`
`registry.yarnpkg.com`, unless `--registry` names another. The same overrides set as variables before the command
(`PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `npm_config_registry`) count too. It is what the command text says, not a limit: a script
or a configured remote can go elsewhere. When nothing can be determined, when a `git` remote or a download target
can't be, or when the text names a host the list can't show (a variable, a template, an authority parsers read
differently), the list holds `unknown`; it is never empty. Every entry is a lower-case host name, an IP address, or
`unknown`, so it carries no markup.

`proxy_connections(log, source)` turns the egress proxy's log lines (`harness/egress_proxy.py`) from one source
address into connection records; the sandbox reads them for one network command into the `ConnectionLog` that
`CONNECTIONS` holds while the command runs."""
from __future__ import annotations

import ipaddress
import re
import shlex
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

UNKNOWN = "unknown"
MAX_DESTINATIONS = 20
MAX_CONNECTIONS = 100
MAX_DETAIL = 200
SHELL_TOOLS = ("run_shell", "Bash", "exec_command")
PYPI_HOSTS = ("pypi.org", "files.pythonhosted.org")
NPM_HOST = "registry.npmjs.org"
YARN_HOST = "registry.yarnpkg.com"

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOSTNAME = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*$")
# A bare download target (`curl example.com/x`): a dotted name ending in a letter label, or an IPv4 address.
_BARE = re.compile(r"^(?P<host>(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*\.?|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?:/\S*)?$")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>`]+")
_SCP = re.compile(r"^(?:[A-Za-z0-9._-]+@)?(?P<host>[A-Za-z0-9.-]+):(?!//)\S")
_PUNCTUATION = "();<>|&\n"
_GIT_REMOTE = {"clone", "fetch", "pull", "push", "ls-remote", "submodule"}
_GIT_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
_CURL_VALUE = set("oHdeuAXFTxbcwmKrEYyzCQtP") | {
    "--output", "--header", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--user", "--user-agent",
    "--referer", "--request", "--form", "--upload-file", "--proxy", "--cookie", "--cookie-jar", "--write-out",
    "--max-time", "--retry", "--config", "--connect-to", "--resolve", "--cacert", "--cert", "--key", "--range",
    "--continue-at", "--output-dir", "--connect-timeout", "--interface", "--dns-servers", "--noproxy"}
_WGET_VALUE = set("OoPUeitTaBwQlADRIX") | {
    "--output-document", "--output-file", "--directory-prefix", "--user-agent", "--header", "--input-file",
    "--post-data", "--post-file", "--tries", "--timeout", "--append-output", "--base", "--wait", "--quota", "--level",
    "--domains", "--exclude-domains", "--accept", "--reject", "--user", "--password", "--referer", "--execute"}
_PIP_INSTALLS = {"install", "download", "wheel"}
_NPM_INSTALLS = {"install", "i", "ci", "add", "update", "up", "upgrade", "exec", "dlx", "create", "init"}


def _host(raw: str | None) -> str | None:
    """`raw` as a lower-case host name or IP address, or None when it is neither."""
    if not raw:
        return None
    host = raw.strip().lower().removesuffix(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass
    return host if _HOSTNAME.match(host) else None


def _url_hosts(token: str) -> list[str | None]:
    """The host of each URL inside `token`: None for one whose host is not a plain name or address (a variable, a
    template), or whose authority parsers read differently (a backslash, more than one `@`)."""
    found: list[str | None] = []
    for match in _URL.finditer(token):
        url = match.group(0)
        authority = re.split(r"[/?#]", url.split("://", 1)[1], maxsplit=1)[0]
        if "\\" in authority or authority.count("@") > 1:
            found.append(None)
            continue
        try:
            found.append(_host(urlsplit(url).hostname))
        except ValueError:
            found.append(None)
    return found


def _segments(command: str) -> list[list[str]] | None:
    """The simple commands of `command`, split at shell operators and unquoted newlines, without redirection targets,
    or None when it does not tokenize. A comment's words are kept: reading too much only adds hosts, and a quoted `#`
    looks the same as a comment's once tokenized."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    skip = False
    for token in tokens:
        operator = bool(token) and set(token) <= set(_PUNCTUATION)
        if operator:
            if "<" in token or ">" in token:
                skip = True          # the next word is a redirection's file, not an argument
            else:
                segments.append([])
        elif skip:
            skip = False
        else:
            segments[-1].append(token)
    return [s for s in segments if s]


def _program(words: list[str]) -> tuple[dict[str, str], list[str]]:
    """(the leading variable assignments, `words` from the program on), wrappers dropped."""
    env: dict[str, str] = {}
    i = 0
    while i < len(words) and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[i])
                              or words[i] in ("sudo", "env", "command", "exec", "nohup", "time")):
        if "=" in words[i]:
            key, _, value = words[i].partition("=")
            env[key] = value
        i += 1
    return env, words[i:]


def _override(values: list[str]) -> tuple[list[str | None], bool]:
    """(hosts of the index or registry URLs `values`, whether one of them shows no host: a variable, say)."""
    hosts: list[str | None] = []
    unclear = False
    for value in values:
        found = _url_hosts(value)
        unclear = unclear or not found or None in found
        hosts += found
    return hosts, unclear


def _option_value(words: list[str], names: tuple[str, ...]) -> list[str]:
    """Each value of the long or short options `names` (`--name value`, `--name=value`, `-n value`)."""
    values = []
    for i, word in enumerate(words):
        for name in names:
            if word == name and i + 1 < len(words):
                values.append(words[i + 1])
            elif name.startswith("--") and word.startswith(name + "="):
                values.append(word[len(name) + 1:])
    return values


def _targets(words: list[str], takes_value: set[str]) -> list[str]:
    """The operands of a curl or wget call: words that are not options or option values."""
    out, skip = [], False
    for word in words:
        if skip:
            skip = False
            continue
        if word.startswith("--"):
            skip = "=" not in word and word in takes_value
        elif word.startswith("-") and len(word) > 1:
            skip = word[-1] in takes_value   # a short cluster such as -sSLo takes the next word for its last flag
        else:
            out.append(word)
    return out


def _segment_hosts(words: list[str]) -> tuple[list[str | None], bool]:
    """(hosts this simple command names, whether it names a destination it can't show)."""
    hosts: list[str | None] = []
    for word in words:
        hosts += _url_hosts(word)
    env, words = _program(words)
    if not words:
        return hosts, False
    name = words[0].rsplit("/", 1)[-1]
    rest = words[1:]
    if name in ("python", "python3") and rest[:2] == ["-m", "pip"]:
        name, rest = "pip", rest[2:]
    elif name == "uv" and rest[:1] == ["pip"]:
        name, rest = "pip", rest[1:]
    if name in ("pip", "pip3") and rest and rest[0] in _PIP_INSTALLS:
        index = _option_value(rest, ("--index-url", "-i")) + [env[k] for k in ("PIP_INDEX_URL",) if k in env]
        extra = _option_value(rest, ("--extra-index-url",)) + [env[k] for k in ("PIP_EXTRA_INDEX_URL",) if k in env]
        named, unclear = _override(index + extra)
        return ([] if index else list(PYPI_HOSTS)) + named + hosts, unclear
    if name in ("npm", "pnpm", "yarn", "npx"):
        sub = next((w for w in rest if not w.startswith("-")), "")
        if name == "npx" or (name == "yarn" and sub in ("", "install", "add", "upgrade", "dlx", "create")) \
                or (name != "yarn" and sub in _NPM_INSTALLS):
            registry = _option_value(rest, ("--registry",)) + [
                env[k] for k in ("npm_config_registry", "NPM_CONFIG_REGISTRY", "YARN_REGISTRY") if k in env]
            named, unclear = _override(registry)
            default = [YARN_HOST if name == "yarn" else NPM_HOST]
            return (named if registry else default) + hosts, unclear
        return hosts, False
    if name == "git":
        i = 0
        while i < len(rest) and rest[i].startswith("-"):
            i += 2 if rest[i] in _GIT_VALUE else 1
        if i < len(rest) and rest[i] in _GIT_REMOTE:
            scp = [_host(m.group("host")) for w in rest[i + 1:] if (m := _SCP.match(w)) and "/" not in w.split(":")[0]]
            hosts += scp
            return hosts, not hosts
        return hosts, False
    if name in ("curl", "wget"):
        bare = [m.group("host") for w in _targets(rest, _CURL_VALUE if name == "curl" else _WGET_VALUE)
                if "://" not in w and (m := _BARE.match(w))]
        hosts += [_host(b) for b in bare]
        return hosts, not hosts
    return hosts, False


def destinations(command: str) -> list[str]:
    """The hosts `command` is expected to contact, in the order it names them, with `unknown` when some or all of
    them can't be determined (see the module docstring). Never empty."""
    segments = _segments(command or "")
    if segments is None:
        segments = [[w] for w in (command or "").split()]   # unbalanced quotes: still find any plain URL
    found: list[str] = []
    unknown = False
    for words in segments:
        hosts, unclear = _segment_hosts(words)
        unknown = unknown or unclear
        for host in hosts:
            if host is None:
                unknown = True       # the text names a host this list can't show
            elif host not in found:
                found.append(host)
    if len(found) > MAX_DESTINATIONS:
        found, unknown = found[:MAX_DESTINATIONS], True
    if unknown or not found:
        found.append(UNKNOWN)
    return found


def for_call(name: str, args: dict) -> list[str] | None:
    """The destinations of a shell call with network access, or None for any other call. `network` is read as the
    policy's network rule reads it (`harness.policy`), so every call that rule asks about has them."""
    bare = name.removeprefix("mcp__harness__")
    if bare not in SHELL_TOOLS or not bool((args or {}).get("network", False)):
        return None
    return destinations(str(args.get("command") or ""))


# -- what the egress proxy saw ----------------------------------------------------------------------------------------

_OUTCOMES = {"allow": "allowed", "deny": "refused", "fail": "failed"}


def _detail(text: str) -> str:
    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    return "".join(c for c in text if " " <= c <= "~" and c not in "`<>")[:MAX_DETAIL]


_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def unattributed(log: str) -> bool:
    """True when `log` holds request lines without a source address (a proxy older than the source field), whose
    requests can't be told apart by session."""
    for line in log.splitlines():
        parts = line.strip().split(" ", 4)
        if len(parts) == 5 and _STAMP.match(parts[0]) and parts[1] != "-":
            try:
                ipaddress.ip_address(parts[1])
            except ValueError:
                return True
    return False


def proxy_connections(log: str, source: str) -> list[dict]:
    """The proxy's requests from `source`, one record per distinct (host, port, outcome, detail) with a `count`, in
    the order first seen. A line is `<time> <source> <host> <port> <allow address|deny (why)|fail (why)>`; any other
    line, and every line from another source, is skipped. A host that is not a plain name or address shows as `-`."""
    records: dict[tuple, dict] = {}
    for line in log.splitlines():
        parts = line.strip().split(" ", 4)
        if len(parts) != 5 or parts[1] != source:
            continue
        verb, _, rest = parts[4].partition(" ")
        if verb not in _OUTCOMES:
            continue
        host = _host(parts[2]) or "-"
        port = int(parts[3]) if parts[3].isdigit() and len(parts[3]) <= 5 else None
        key = (host, port, _OUTCOMES[verb], _detail(rest))
        if key in records:
            records[key]["count"] += 1
        else:
            records[key] = {"host": host, "port": port, "outcome": key[2], "detail": key[3], "count": 1}
    return list(records.values())


@dataclass
class ConnectionLog:
    """What one network command reached through the proxy. `recorded` once the proxy's log was read; `error` says
    why it could not be."""
    connections: list[dict] = field(default_factory=list)
    recorded: bool = False
    error: str = ""
    truncated: bool = False

    def add(self, records: list[dict]) -> None:
        for record in records:
            same = next((c for c in self.connections
                         if all(c[k] == record[k] for k in ("host", "port", "outcome", "detail"))), None)
            if same is not None:
                same["count"] += record["count"]
            elif len(self.connections) < MAX_CONNECTIONS:
                self.connections.append(dict(record))
            else:
                self.truncated = True

    def event(self, tool_call_id: str, destinations_: list[str]) -> dict:
        data = {"tool_call_id": tool_call_id, "destinations": destinations_, "recorded": self.recorded,
                "connections": self.connections, "truncated": self.truncated}
        if not self.recorded:
            data["error"] = self.error or "the sandbox did not report its connections"
        return data


# The ConnectionLog of the network command running in this task, if its caller wants one (`Runner._execute`).
CONNECTIONS: ContextVar[ConnectionLog | None] = ContextVar("network_connections", default=None)
